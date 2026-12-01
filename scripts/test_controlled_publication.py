#!/usr/bin/env python3
"""Tests for M2 controlled publication (scripts/controlled_publication.py, SCN-003..SCN-008)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controlled_publication as cp  # noqa: E402
import graph_publish as gp  # noqa: E402
import run_slice  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
T0 = "2030-01-01T08:02:00+00:00"
T1 = "2030-01-02T08:02:00+00:00"
T2 = "2030-01-03T08:02:00+00:00"
T3 = "2030-01-04T08:02:00+00:00"
T4 = "2030-01-05T08:02:00+00:00"
T5 = "2030-01-06T08:02:00+00:00"


def without_neo4j():
    """Run with LIONG_NEO4J unset so slice helpers never publish stray snapshots to CI Neo4j."""
    saved = os.environ.pop("LIONG_NEO4J", None)
    return lambda: saved is not None and os.environ.__setitem__("LIONG_NEO4J", saved)


class ControlledPublicationM2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="edi-m2-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.addCleanup(without_neo4j())
        self.ledger_path = self.tmp / "ledger.json"

    def _slice_graph(self, revision: str) -> dict:
        out = self.tmp / f"slice-{revision}"
        res = run_slice.run(revision, out, now=T0)
        self.assertEqual(res["outcome"], "accepted", res)
        return res["graph"]

    def test_scn003_stable_id_diff_and_separate_source_vs_publication_sequences(self):
        r0 = self._slice_graph("R0")
        r1 = self._slice_graph("R1")
        r2 = self._slice_graph("R2")

        # Opening a non-existent ledger does not create a file on disk until the first mutation.
        ledger = cp.PublicationLedger(self.ledger_path)
        self.assertFalse(self.ledger_path.exists())

        # SCN-003: R0 -> R1 renames E2 tag while keeping stable node ID; R1 -> R2 removes bypass.
        d01 = cp.diff_snapshots(r0, r1)
        self.assertEqual(d01["added_node_ids"], [])
        self.assertEqual(d01["removed_node_ids"], [])
        self.assertEqual(len(d01["renamed_nodes"]), 1)
        self.assertEqual(d01["renamed_nodes"][0]["old_tag"], "TK-102")
        self.assertEqual(d01["renamed_nodes"][0]["new_tag"], "TK-202")

        d12 = cp.diff_snapshots(r1, r2)
        self.assertEqual(len(d12["removed_node_ids"]), 2)
        self.assertEqual(len(d12["removed_edges"]), 5)

        a0 = ledger.activate_revision(
            r0,
            event_id="evt-r0",
            sequence=1,
            expected_base_publication_id=None,
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-R0",
            now=T0,
        )
        # Propose, approve, and promote R1; verify publication_sequence advances independently of last_source_sequence.
        prop = ledger.stage_proposal(
            r1,
            proposal_id="PROP-SEQ-1",
            expected_base_publication_id=a0["publication_id"],
            proposer_role=cp.REVIEWER_ROLE,
            moc_ref="MOC-1",
            now=T1,
        )
        ledger.approve_proposal(
            prop["proposal_id"],
            expected_base_publication_id=a0["publication_id"],
            approver_role=cp.APPROVER_ROLE,
            approval_ref="APP-PROP-1",
            now=T1,
        )
        promoted = ledger.publish_approved_proposal(
            prop["proposal_id"],
            expected_base_publication_id=a0["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            now=T1,
        )
        self.assertEqual(ledger.publication_sequence, 2)
        self.assertEqual(ledger.last_source_sequence, 1)

        # Next source revision at sequence=2 must still succeed after proposal promotion and rollback!
        rb = ledger.rollback_to(
            a0["publication_id"],
            expected_base_publication_id=promoted["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            rollback_authorization_ref="AUTH-RB-1",
            moc_ref="MOC-RB-1",
            reason="Defer R1 tie-in",
            now=T2,
        )
        self.assertEqual(ledger.publication_sequence, 3)
        self.assertEqual(ledger.last_source_sequence, 1)

        a2 = ledger.activate_revision(
            r2,
            event_id="evt-r2",
            sequence=2,
            expected_base_publication_id=rb["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-R2",
            moc_ref="MOC-2",
            now=T3,
        )
        self.assertEqual(a2["source_sequence"], 2)
        self.assertEqual(a2["publication_sequence"], 4)

    def test_scn004_reconciliation_handles_duplicates_gaps_malformed_events_and_conflicts(self):
        r0 = self._slice_graph("R0")
        r1 = self._slice_graph("R1")
        r2 = self._slice_graph("R2")
        bad = copy.deepcopy(r2)
        bad["edges"].append({"kind": "FLOW", "source": r2["nodes"][0]["id"], "target": "missing:404"})

        ledger = cp.PublicationLedger(self.ledger_path)

        # Caller role cannot be bypassed via event payload (LIONG-009:18).
        with self.assertRaises(cp.AuthorizationError):
            cp.reconcile_event_stream(ledger, [], actor_role=cp.REVIEWER_ROLE)

        # Batch with gap (1, 3, and 4 without 2) + malformed events must park 3 and 4, report missing=[2] only!
        gap_report = cp.reconcile_event_stream(
            ledger,
            [
                {"event_id": "evt-1", "sequence": 1, "graph": r0, "now": T0, "engineering_decision": "approved", "approval_ref": "APP-1"},
                {"event_id": "evt-1", "sequence": 1, "graph": r0, "now": T0, "engineering_decision": "approved", "approval_ref": "APP-1"},
                {"event_id": "evt-3", "sequence": 3, "graph": r2, "now": T2, "engineering_decision": "approved", "approval_ref": "APP-3"},
                {"event_id": "evt-4-parked", "sequence": 4, "graph": r2, "now": T3, "engineering_decision": "approved", "approval_ref": "APP-4P"},
                {"event_id": "evt-bad-ts", "sequence": 5, "graph": r1, "now": "not-a-timestamp", "engineering_decision": "approved", "approval_ref": "APP-4"},
                {"event_id": "evt-no-graph", "sequence": 6, "now": T3, "engineering_decision": "approved", "approval_ref": "APP-5"},
                {"event_id": "evt-bool-seq", "sequence": True, "graph": r1, "now": T3, "engineering_decision": "approved", "approval_ref": "APP-6"},
                {"event_id": "evt-no-decision", "sequence": 7, "graph": r1, "now": T3},
            ],
            actor_role=cp.PUBLISHER_ROLE,
        )
        self.assertEqual(gap_report["last_source_sequence"], 1)
        self.assertEqual(gap_report["active_snapshot_id"], gp.snapshot_id(r0))
        self.assertEqual(gap_report["duplicates_ignored"], ["evt-1"])
        self.assertEqual([p["event_id"] for p in gap_report["parked"]], ["evt-3", "evt-4-parked"])
        self.assertEqual(gap_report["missing_sequences"], [2])
        self.assertEqual(len(gap_report["rejected"]), 4)

        # Supplying missing sequence 2 along with replayed 3 + invalid 4 converges cleanly to R2.
        recovery = cp.reconcile_event_stream(
            ledger,
            [
                {"event_id": "evt-3", "sequence": 3, "graph": r2, "now": T2, "engineering_decision": "approved", "approval_ref": "APP-3"},
                {"event_id": "evt-2", "sequence": 2, "graph": r1, "now": T1, "engineering_decision": "approved", "approval_ref": "APP-2"},
                {"event_id": "evt-4-bad", "sequence": 4, "graph": bad, "now": T3, "engineering_decision": "approved", "approval_ref": "APP-4"},
            ],
            actor_role=cp.PUBLISHER_ROLE,
        )
        self.assertEqual(recovery["last_source_sequence"], 3)
        self.assertEqual(recovery["active_snapshot_id"], gp.snapshot_id(r2))
        self.assertEqual(recovery["parked"], [])
        self.assertEqual(recovery["missing_sequences"], [])
        self.assertEqual([r["event_id"] for r in recovery["rejected"]], ["evt-4-bad"])

        # Event with stale expected_base_publication_id is rejected by reconciliation.
        stale_rep = cp.reconcile_event_stream(
            ledger,
            [
                {
                    "event_id": "evt-stale-base",
                    "sequence": 4,
                    "graph": r1,
                    "expected_base_publication_id": "pub-0001",
                    "now": T4,
                    "engineering_decision": "approved",
                    "approval_ref": "APP-STALE",
                }
            ],
            actor_role=cp.PUBLISHER_ROLE,
        )
        self.assertEqual(len(stale_rep["rejected"]), 1)
        self.assertIn("expected base publication", stale_rep["rejected"][0]["reason"])

        # Replaying an already-used event_id with DIFFERENT graph content fails closed.
        with self.assertRaises(cp.ConflictError):
            ledger.activate_revision(
                r1,
                event_id="evt-1",
                sequence=4,
                expected_base_publication_id=ledger.active_publication_id,
                actor_role=cp.PUBLISHER_ROLE,
                engineering_decision="approved",
                approval_ref="APP-CONFLICT",
                now=T4,
            )

        # Regressive sequence fails closed, and bool/float sequences are rejected.
        for bad_seq, exc_type in ((2, cp.ConflictError), (True, cp.PublicationControlError), (1.5, cp.PublicationControlError)):
            with self.assertRaises(exc_type):
                ledger.activate_revision(
                    r0,
                    event_id=f"evt-bad-{bad_seq!r}",
                    sequence=bad_seq,  # type: ignore[arg-type]
                    expected_base_publication_id=ledger.active_publication_id,
                    actor_role=cp.PUBLISHER_ROLE,
                    engineering_decision="approved",
                    approval_ref="APP-BADSEQ",
                    now=T4,
                )

    def test_scn005_scn008_mandatory_candidate_validation_atomic_failure_and_tamper_detection(self):
        r0 = self._slice_graph("R0")
        r1 = self._slice_graph("R1")
        ledger = cp.PublicationLedger(self.ledger_path)

        a0 = ledger.activate_revision(
            r0,
            event_id="evt-r0",
            sequence=1,
            expected_base_publication_id=None,
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-R0",
            now=T0,
        )
        orig_bytes = self.ledger_path.read_bytes()

        # SCN-005: Fault injected at os.replace inside _atomic_write_json preserves R0 untouched and cleans temp file.
        with mock.patch("controlled_publication.os.replace", side_effect=OSError("disk full during rename")):
            with self.assertRaisesRegex(OSError, "disk full"):
                ledger.activate_revision(
                    r1,
                    event_id="evt-r1-io-fail",
                    sequence=2,
                    expected_base_publication_id=a0["publication_id"],
                    actor_role=cp.PUBLISHER_ROLE,
                    engineering_decision="approved",
                    approval_ref="APP-R1",
                    now=T1,
                )
        self.assertEqual(self.ledger_path.read_bytes(), orig_bytes)
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])
        self.assertEqual(ledger.active_publication_id, a0["publication_id"])

        # SCN-005 variants: (a) dangling edge, (b) duplicate tag V1==VB, (c) wrong equipment kind, (d) missing I1 unit.
        dangling = copy.deepcopy(r0)
        dangling["edges"].append({"kind": "FLOW", "source": r0["nodes"][0]["id"], "target": "missing:999"})
        with self.assertRaises(gp.PublishError):
            ledger.activate_revision(
                dangling,
                event_id="evt-rbad",
                sequence=2,
                expected_base_publication_id=a0["publication_id"],
                actor_role=cp.PUBLISHER_ROLE,
                engineering_decision="approved",
                approval_ref="APP-BAD",
                now=T1,
            )

        dup_tag = copy.deepcopy(r0)
        valves = [n for n in dup_tag["nodes"] if n.get("tag") in ("XV-101", "XV-102")]
        self.assertEqual(len(valves), 2)
        valves[1]["tag"] = valves[0]["tag"]
        with self.assertRaises(cp.CandidateValidationError) as ctx_dup:
            ledger.activate_revision(
                dup_tag,
                event_id="evt-dup-tag",
                sequence=2,
                expected_base_publication_id=a0["publication_id"],
                actor_role=cp.PUBLISHER_ROLE,
                engineering_decision="approved",
                approval_ref="APP-DUP",
                now=T1,
            )
        self.assertEqual(ctx_dup.exception.findings[0]["code"], "DUPLICATE_TAG")

        bad_kind = copy.deepcopy(r0)
        bad_kind["nodes"][0]["kind"] = "unknown_boiler"
        with self.assertRaises(cp.CandidateValidationError) as ctx_kind:
            cp.validate_candidate_graph(bad_kind)
        self.assertEqual(ctx_kind.exception.findings[0]["code"], "INVALID_NODE_KIND")

        missing_unit_reg = [{"instrument_tag": "PI-102", "parent_tag": "TK-102", "unit": "", "range": "0-10 bar"}]
        with self.assertRaises(cp.CandidateValidationError) as ctx_unit:
            cp.validate_candidate_graph(r0, instrumentation_register=missing_unit_reg)
        self.assertEqual(ctx_unit.exception.findings[0]["code"], "MISSING_MANDATORY_INSTRUMENT_UNIT")

        # SCN-008: Register declares PI-102 (I1) parent as TK-101 (E1) while engineering graph places I1 under TK-202 (E2).
        conflict_reg = [{"instrument_tag": "PI-102", "parent_tag": "TK-101", "unit": "bar", "range": "0-10 bar"}]
        with self.assertRaises(cp.CandidateValidationError) as ctx_scn8:
            ledger.activate_revision(
                r1,
                event_id="evt-scn008-conflict",
                sequence=2,
                expected_base_publication_id=a0["publication_id"],
                actor_role=cp.PUBLISHER_ROLE,
                engineering_decision="approved",
                approval_ref="APP-SCN8",
                now=T1,
                instrumentation_register=conflict_reg,
            )
        self.assertEqual(ctx_scn8.exception.findings[0]["code"], "INSTRUMENT_PARENT_CONFLICT")
        self.assertEqual(ledger.active_publication_id, a0["publication_id"])

        # SCN-008 corrected register with missing optional range succeeds and records non-blocking gap.
        corrected_reg = [{"instrument_tag": "PI-102", "parent_tag": "TK-202", "unit": "bar", "range": None}]
        ok_r1 = ledger.activate_revision(
            r1,
            event_id="evt-scn008-ok",
            sequence=2,
            expected_base_publication_id=a0["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-SCN8-OK",
            now=T1,
            instrumentation_register=corrected_reg,
        )
        self.assertEqual(ok_r1["outcome"], "activated")
        self.assertEqual([g["code"] for g in ok_r1["gaps"]], ["MISSING_OPTIONAL_INSTRUMENT_RANGE"])

        # Tampering with persisted ledger fails closed on read (LIONG-009:48).
        tampered = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        tampered["publications"][ok_r1["publication_id"]]["engineering_decision"] = "not_applicable"
        self.ledger_path.write_text(json.dumps(tampered), encoding="utf-8")
        with self.assertRaisesRegex(cp.PublicationControlError, "state_sha256"):
            cp.PublicationLedger(self.ledger_path)

    def test_scn006_scn007_immutability_roles_stale_proposals_concurrency_and_bitemporal_c1(self):
        r0 = self._slice_graph("R0")
        r1 = self._slice_graph("R1")
        r2 = self._slice_graph("R2")

        ledger_a = cp.PublicationLedger(self.ledger_path)
        ledger_b = cp.PublicationLedger(self.ledger_path)

        # Cannot stage a proposal on an empty ledger.
        with self.assertRaises(cp.PublicationControlError):
            ledger_a.stage_proposal(
                r1,
                proposal_id="PROP-EMPTY",
                expected_base_publication_id="pub-0001",
                proposer_role=cp.REVIEWER_ROLE,
                moc_ref="MOC-0",
                now=T0,
            )

        # Role enforcement: approver cannot activate; approved requires non-empty approval_ref.
        with self.assertRaises(cp.AuthorizationError):
            ledger_a.activate_revision(
                r0,
                event_id="evt-bad-role",
                sequence=1,
                expected_base_publication_id=None,
                actor_role=cp.APPROVER_ROLE,
                engineering_decision="approved",
                approval_ref="APP-0",
                now=T0,
            )
        with self.assertRaises(cp.PublicationControlError):
            ledger_a.activate_revision(
                r0,
                event_id="evt-no-ref",
                sequence=1,
                expected_base_publication_id=None,
                actor_role=cp.PUBLISHER_ROLE,
                engineering_decision="approved",
                approval_ref=None,
                now=T0,
            )

        # Proposed DEC-109: initial drawing-only baseline published with engineering_decision='not_applicable'.
        pub_draw = ledger_a.activate_revision(
            r0,
            event_id="evt-draw-r0",
            sequence=1,
            expected_base_publication_id=None,
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="not_applicable",
            now="2029-12-31T08:02:00+00:00",
            effective_from="2029-12-31T00:00:00+00:00",
        )
        # Non-reviewer / empty role cannot stage proposals.
        with self.assertRaises(cp.AuthorizationError):
            ledger_a.stage_proposal(
                r1,
                proposal_id="PROP-NOROLE",
                expected_base_publication_id=pub_draw["publication_id"],
                proposer_role="",
                moc_ref="MOC-1",
                now=T0,
            )
        # Proposal cannot base on unapproved drawing baseline.
        with self.assertRaisesRegex(cp.PublicationControlError, "DEC-109"):
            ledger_a.stage_proposal(
                r1,
                proposal_id="PROP-BLOCKED",
                expected_base_publication_id=pub_draw["publication_id"],
                proposer_role=cp.REVIEWER_ROLE,
                moc_ref="MOC-1",
                now=T0,
            )

        # Re-publishing the SAME R0 graph with verifiable approval creates a NEW publication ID and keeps pub_draw intact!
        pub_r0 = ledger_a.activate_revision(
            r0,
            event_id="evt-approved-r0",
            sequence=2,
            expected_base_publication_id=pub_draw["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-BASE-R0",
            now=T0,
            effective_from="2030-01-01T00:00:00+00:00",
        )
        self.assertNotEqual(pub_r0["publication_id"], pub_draw["publication_id"])
        self.assertEqual(ledger_a.get_publication(pub_draw["publication_id"])["engineering_decision"], "not_applicable")
        self.assertEqual(ledger_a.get_publication(pub_r0["publication_id"])["engineering_decision"], "approved")

        # Cannot overwrite an approved baseline with engineering_decision='not_applicable' (LIONG-008:46).
        with self.assertRaises(cp.PublicationControlError):
            ledger_a.activate_revision(
                r1,
                event_id="evt-downgrade",
                sequence=3,
                expected_base_publication_id=pub_r0["publication_id"],
                actor_role=cp.PUBLISHER_ROLE,
                engineering_decision="not_applicable",
                now=T1,
            )

        # Staging a proposal whose content equals active R0 must NOT mutate active publication or snapshot!
        same_prop = ledger_a.stage_proposal(
            r0,
            proposal_id="PROP-SAME-CONTENT",
            expected_base_publication_id=pub_r0["publication_id"],
            proposer_role=cp.REVIEWER_ROLE,
            moc_ref="MOC-SAME",
            now=T0,
        )
        self.assertEqual(ledger_a.get_active_publication()["publication_id"], pub_r0["publication_id"])
        self.assertEqual(ledger_a.get_active_publication()["engineering_decision"], "approved")
        self.assertEqual(ledger_a.get_proposal(same_prop["proposal_id"])["state"], "proposed")

        # SCN-006: Stage Q1 (R2 deletion) on approved R0. Active queries still return R0 (17/31).
        q1 = ledger_a.stage_proposal(
            r2,
            proposal_id="Q1",
            expected_base_publication_id=pub_r0["publication_id"],
            proposer_role=cp.REVIEWER_ROLE,
            moc_ref="MOC-Q1",
            now=T0,
        )
        self.assertEqual(ledger_a.get_active_publication()["node_count"], 17)
        self.assertEqual(len(ledger_a.list_proposals()), 2)

        # Reviewer cannot approve; publisher cannot promote unapproved proposal; approver cannot activate!
        with self.assertRaises(cp.AuthorizationError):
            ledger_a.approve_proposal(
                "Q1",
                expected_base_publication_id=pub_r0["publication_id"],
                approver_role=cp.REVIEWER_ROLE,
                approval_ref="APP-Q1-BAD",
                now=T0,
            )
        with self.assertRaises(cp.PublicationControlError):
            ledger_a.publish_approved_proposal(
                "Q1",
                expected_base_publication_id=pub_r0["publication_id"],
                actor_role=cp.PUBLISHER_ROLE,
                now=T0,
            )

        # Competing writers (ledger_a vs ledger_b) both attempt to activate over pub_r0:
        # Writer A publishes R1; Writer B's stale base fails closed without losing Writer A's state!
        pub_r1 = ledger_a.activate_revision(
            r1,
            event_id="evt-r1",
            sequence=3,
            expected_base_publication_id=pub_r0["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-R1",
            moc_ref="MOC-1",
            now=T1,
            effective_from="2030-01-02T00:00:00+00:00",
        )
        with self.assertRaises(cp.StaleBaseError):
            ledger_b.activate_revision(
                r2,
                event_id="evt-r2-race",
                sequence=4,
                expected_base_publication_id=pub_r0["publication_id"],
                actor_role=cp.PUBLISHER_ROLE,
                engineering_decision="approved",
                approval_ref="APP-RACE",
                now=T1,
            )
        self.assertEqual(ledger_b.active_publication_id, pub_r1["publication_id"])

        # SCN-006 stale base: approving Q1 after R1 has published fails even if caller passes R1 as expected base!
        with self.assertRaises(cp.StaleBaseError):
            ledger_a.approve_proposal(
                "Q1",
                expected_base_publication_id=pub_r1["publication_id"],
                approver_role=cp.APPROVER_ROLE,
                approval_ref="APP-Q1-STALE",
                now=T1,
            )

        # Roll back to R0 (with an explicit cutover time); Q1 anchored to old pub_r0 MUST STAY STALE!
        pub_rb = ledger_a.rollback_to(
            pub_r0["publication_id"],
            expected_base_publication_id=pub_r1["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            rollback_authorization_ref="AUTH-RB",
            moc_ref="MOC-RB",
            reason="Rollback R1 before rebase test",
            now=T2,
            effective_from="2030-01-03T08:02:00+00:00",
        )
        self.assertNotEqual(pub_rb["publication_id"], pub_r0["publication_id"])
        with self.assertRaises(cp.StaleBaseError):
            ledger_a.approve_proposal(
                "Q1",
                expected_base_publication_id=pub_rb["publication_id"],
                approver_role=cp.APPROVER_ROLE,
                approval_ref="APP-Q1-AFTER-RB",
                now=T2,
            )
        # Cannot roll back to already-active publication or with non-publisher role.
        with self.assertRaises(cp.PublicationControlError):
            ledger_a.rollback_to(
                pub_rb["publication_id"],
                expected_base_publication_id=pub_rb["publication_id"],
                actor_role=cp.PUBLISHER_ROLE,
                rollback_authorization_ref="AUTH-RB2",
                moc_ref="MOC-RB2",
                reason="No-op rollback must fail",
                now=T2,
            )
        with self.assertRaises(cp.AuthorizationError):
            ledger_a.rollback_to(
                pub_r1["publication_id"],
                expected_base_publication_id=pub_rb["publication_id"],
                actor_role=cp.APPROVER_ROLE,
                rollback_authorization_ref="AUTH-RB3",
                moc_ref="MOC-RB3",
                reason="Approver cannot activate rollback",
                now=T2,
            )

        # Rebase Q1 onto current active publication, approve as approver, activate as publisher!
        ledger_a.stage_proposal(
            r2,
            proposal_id="Q1-REBASED",
            expected_base_publication_id=pub_rb["publication_id"],
            proposer_role=cp.REVIEWER_ROLE,
            moc_ref="MOC-Q1-R",
            now=T2,
        )
        ledger_a.approve_proposal(
            "Q1-REBASED",
            expected_base_publication_id=pub_rb["publication_id"],
            approver_role=cp.APPROVER_ROLE,
            approval_ref="APP-Q1-R",
            now=T2,
        )
        with self.assertRaises(cp.AuthorizationError):
            ledger_a.publish_approved_proposal(
                "Q1-REBASED",
                expected_base_publication_id=pub_rb["publication_id"],
                actor_role=cp.APPROVER_ROLE,
                now=T2,
            )
        pub_q1 = ledger_a.publish_approved_proposal(
            "Q1-REBASED",
            expected_base_publication_id=pub_rb["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            now=T2,
            effective_from="2030-01-03T00:00:00+00:00",
        )
        self.assertEqual(ledger_a.get_active_publication()["node_count"], 15)
        self.assertEqual(pub_q1["snapshot_id"], q1["snapshot_id"])

        # Later publication Q1 (eff=Jan 3 00:00) supersedes earlier rollback (eff=Jan 3 08:02) at Jan 4!
        eff_jan4 = ledger_a.query_effective_as_of(
            "2030-01-04T00:00:00+00:00", known_at="2030-01-05T12:00:00+00:00"
        )
        self.assertEqual(eff_jan4["publication_id"], pub_q1["publication_id"])

        # Rolling back to unapproved drawing baseline pub_draw preserves engineering_decision='not_applicable'
        # and effective_from, so stage_proposal STILL refuses it (LIONG-008:45 / proposed DEC-109)!
        pub_rb_draw = ledger_a.rollback_to(
            pub_draw["publication_id"],
            expected_base_publication_id=pub_q1["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            rollback_authorization_ref="AUTH-RB-DRAW",
            moc_ref="MOC-RB-DRAW",
            reason="Restore drawing-only baseline",
            now=T3,
        )
        active_after_draw_rb = ledger_a.get_active_publication()
        self.assertEqual(active_after_draw_rb["engineering_decision"], "not_applicable")
        self.assertIsNone(active_after_draw_rb["approval_ref"])
        self.assertEqual(active_after_draw_rb["effective_from"], "2029-12-31T00:00:00+00:00")
        with self.assertRaisesRegex(cp.PublicationControlError, "DEC-109"):
            ledger_a.stage_proposal(
                r1,
                proposal_id="PROP-ON-RB-DRAW",
                expected_base_publication_id=pub_rb_draw["publication_id"],
                proposer_role=cp.REVIEWER_ROLE,
                moc_ref="MOC-BAD-RB",
                now=T3,
            )

        # History retains all prior entries including rolled-back R1 and rollback MOC/sequence!
        hist = ledger_a.history()
        rb_entries = [h for h in hist if h["action"] == "rollback"]
        self.assertEqual(len(rb_entries), 2)
        self.assertEqual(rb_entries[0]["moc_ref"], "MOC-RB")
        self.assertIsInstance(rb_entries[0]["publication_sequence"], int)
        self.assertTrue(any(h.get("publication_id") == pub_r1["publication_id"] for h in hist))

    def test_scn007_bitemporal_temporal_correction_c1_and_monotonic_timestamps(self):
        r0 = self._slice_graph("R0")
        r1 = self._slice_graph("R1")
        r2 = self._slice_graph("R2")
        ledger = cp.PublicationLedger(self.tmp / "scn007_ledger.json")

        pub_r0 = ledger.activate_revision(
            r0,
            event_id="evt-s7-r0",
            sequence=1,
            expected_base_publication_id=None,
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-S7-R0",
            now=T0,
            effective_from="2030-01-01T00:00:00+00:00",
        )
        pub_r1 = ledger.activate_revision(
            r1,
            event_id="evt-s7-r1",
            sequence=2,
            expected_base_publication_id=pub_r0["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-S7-R1",
            moc_ref="MOC-1",
            now=T1,
            effective_from="2030-01-02T00:00:00+00:00",
        )
        pub_r2 = ledger.activate_revision(
            r2,
            event_id="evt-s7-r2",
            sequence=3,
            expected_base_publication_id=pub_r1["publication_id"],
            actor_role=cp.PUBLISHER_ROLE,
            engineering_decision="approved",
            approval_ref="APP-S7-R2",
            moc_ref="MOC-2",
            now=T2,
            effective_from="2030-01-03T00:00:00+00:00",
        )

        # Back-dated history timestamp fails closed.
        with self.assertRaisesRegex(cp.PublicationControlError, "precedes"):
            ledger.record_temporal_correction(
                correction_id="C-EARLY",
                target_publication_id=pub_r1["publication_id"],
                new_effective_from="2030-01-01T12:00:00+00:00",
                moc_ref="MOC-1",
                approval_ref="APP-C1",
                reason="Backdated timestamp must fail",
                actor_role=cp.PUBLISHER_ROLE,
                now=T0,
            )

        # SCN-007 temporal correction C1 (LIONG-006:122-124): recorded Jan 4, moves R1 effective start to Jan 1 12:00.
        ledger.record_temporal_correction(
            correction_id="C1",
            target_publication_id=pub_r1["publication_id"],
            new_effective_from="2030-01-01T12:00:00+00:00",
            moc_ref="MOC-1",
            approval_ref="APP-C1",
            reason="Correct R1 effective start to 2030-01-01T12:00Z",
            actor_role=cp.PUBLISHER_ROLE,
            now=T3,
        )
        # Engineering time Jan 1 13:00 known on Jan 3 -> R0 (TK-102); known on Jan 5 -> R1 (TK-202);
        # Jan 4 known on Jan 5 -> R2 (15 nodes); pinned R0 -> TK-102.
        as_known_jan3 = ledger.query_effective_as_of(
            "2030-01-01T13:00:00+00:00", known_at="2030-01-03T12:00:00+00:00"
        )
        as_known_jan5 = ledger.query_effective_as_of(
            "2030-01-01T13:00:00+00:00", known_at="2030-01-05T12:00:00+00:00"
        )
        eff_jan4 = ledger.query_effective_as_of(
            "2030-01-04T00:00:00+00:00", known_at="2030-01-05T12:00:00+00:00"
        )
        pinned_r0 = ledger.get_publication(pub_r0["publication_id"])
        self.assertEqual(as_known_jan3["publication_id"], pub_r0["publication_id"])
        self.assertEqual(as_known_jan5["publication_id"], pub_r1["publication_id"])
        self.assertEqual(eff_jan4["publication_id"], pub_r2["publication_id"])
        e2_jan3 = [n["tag"] for n in as_known_jan3["graph"]["nodes"] if n.get("tag") in ("TK-102", "TK-202")]
        e2_jan5 = [n["tag"] for n in as_known_jan5["graph"]["nodes"] if n.get("tag") in ("TK-102", "TK-202")]
        e2_pin = [n["tag"] for n in pinned_r0["graph"]["nodes"] if n.get("tag") in ("TK-102", "TK-202")]
        self.assertEqual((e2_jan3, e2_jan5, e2_pin), (["TK-102"], ["TK-202"], ["TK-102"]))

    def test_canonical_world_yaml_and_json_intake_revisions_direction_and_rejections(self):
        # Load the repository's YAML canonical world (worlds/R0.yaml) across R0, R2, and rejected Rbad!
        r0_yaml = ROOT / "worlds" / "R0.yaml"
        ledger = cp.PublicationLedger(self.ledger_path)

        pub_r0 = cp.ingest_canonical_world(
            ledger,
            r0_yaml,
            revision="R0",
            event_id="evt-yaml-r0",
            sequence=1,
            expected_base_publication_id=None,
            now=T0,
        )
        active_r0 = ledger.get_active_publication()
        self.assertEqual(active_r0["engineering_decision"], "not_applicable")
        self.assertEqual((active_r0["node_count"], active_r0["edge_count"]), (17, 31))

        # Verify exact ON_SHEET direction: source is engineering node, target is drawing node!
        on_sheet_edges = [e for e in active_r0["graph"]["edges"] if e["kind"] == "ON_SHEET"]
        nodes_by_id = {n["id"]: n for n in active_r0["graph"]["nodes"]}
        self.assertEqual(len(on_sheet_edges), 15)
        for edge in on_sheet_edges:
            self.assertNotEqual(nodes_by_id[edge["source"]]["kind"], "drawing")
            self.assertEqual(nodes_by_id[edge["target"]]["kind"], "drawing")

        # Revision R2 applies the revision chain: 15 nodes, 26 edges, E2 renamed to TK-202.
        pub_r2 = cp.ingest_canonical_world(
            ledger,
            r0_yaml,
            revision="R2",
            event_id="evt-yaml-r2",
            sequence=2,
            expected_base_publication_id=pub_r0["publication_id"],
            engineering_decision="approved",
            approval_ref="APP-YAML-R2",
            now=T1,
        )
        active_r2 = ledger.get_publication(pub_r2["publication_id"])
        self.assertEqual((active_r2["node_count"], active_r2["edge_count"]), (15, 26))
        self.assertEqual(
            [n["tag"] for n in active_r2["graph"]["nodes"] if n["id"].endswith(":E2")],
            ["TK-202"],
        )

        # Revision marked expected: rejected (Rbad) fails closed!
        with self.assertRaisesRegex(gp.PublishError, "expected: rejected"):
            cp.ingest_canonical_world(
                ledger,
                r0_yaml,
                revision="Rbad",
                event_id="evt-yaml-rbad",
                sequence=3,
                expected_base_publication_id=pub_r2["publication_id"],
                now=T2,
            )

        # Non-drawing sheet target is rejected via world.problems; non-mapping input raises PublishError.
        bad_sheet_world = {
            "schema_version": 1,
            "world": "DEMO-BAD-SHEET",
            "tag_context": "Demo plant",
            "nodes": {
                "S1": {"class": "drawing", "name": "DEMO-SHEET-01"},
                "V1": {"class": "equipment", "tag": "V-101", "sheet": "S1"},
                "P1": {"class": "equipment", "tag": "P-101", "sheet": "V1"},
            },
            "edges": {"FLOW": [["V1", "P1"]]},
            "revisions": {"R0": {"base": None, "moc": None}},
        }
        with self.assertRaisesRegex(gp.PublishError, "not a drawing node"):
            cp.canonical_world_to_graph(bad_sheet_world, revision="R0")
        with self.assertRaises(gp.PublishError):
            cp.canonical_world_to_graph(["not-a-mapping"], revision="R0")

        # JSON canonical world with role/attributes preserves them in node evidence.
        json_world = {
            "schema_version": 1,
            "world": "DEMO-M2",
            "tag_context": "Demo unit test plant",
            "nodes": {
                "S1": {"class": "drawing", "name": "DEMO-SHEET-01"},
                "V1": {
                    "class": "equipment",
                    "tag": "V-101",
                    "sheet": "S1",
                    "role": "feed_vessel",
                    "attributes": {"design_pressure_bar": 12},
                },
            },
            "edges": {"FLOW": []},
            "revisions": {"R0": {"base": None, "moc": None}},
        }
        json_path = self.tmp / "demo.json"
        json_path.write_text(json.dumps(json_world) + "\n", encoding="utf-8")
        g = cp.canonical_world_to_graph(cp.load_canonical_world(json_path), revision="R0")
        v1 = [n for n in g["nodes"] if n["id"] == "world:DEMO-M2:V1"][0]
        self.assertEqual(v1["evidence"][0]["role"], "feed_vessel")
        self.assertEqual(v1["evidence"][0]["attributes"], {"design_pressure_bar": 12})


if __name__ == "__main__":
    unittest.main()
