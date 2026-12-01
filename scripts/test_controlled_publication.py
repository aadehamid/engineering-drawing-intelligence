#!/usr/bin/env python3
"""Tests for M2 controlled publication (scripts/controlled_publication.py, SCN-003..SCN-008)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import controlled_publication as cp  # noqa: E402
import graph_publish as gp  # noqa: E402
import run_slice  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
T0 = "2026-11-30T10:00:00+00:00"
T1 = "2026-11-30T11:00:00+00:00"
T2 = "2026-11-30T12:00:00+00:00"
T3 = "2026-11-30T13:00:00+00:00"
T4 = "2026-11-30T14:00:00+00:00"


class ControlledPublicationM2Test(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="edi-m2-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ledger_path = self.tmp / "ledger.json"

    def _slice_graph(self, revision: str) -> dict:
        out = self.tmp / f"slice-{revision}"
        res = run_slice.run(revision, out, now=T0)
        self.assertEqual(res["outcome"], "accepted", res)
        return res["graph"]

    def test_scn003_scn005_stable_id_diff_and_failed_candidate_retains_active(self):
        r0 = self._slice_graph("R0")
        r1 = self._slice_graph("R1")
        r2 = self._slice_graph("R2")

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

        ledger = cp.PublicationLedger(self.ledger_path)
        a0 = ledger.activate_revision(
            r0,
            event_id="evt-r0",
            sequence=1,
            expected_base_snapshot_id=None,
            actor_role="publisher_service",
            now=T0,
            approval_state="approved",
        )
        self.assertEqual(a0["outcome"], "activated")

        # SCN-005: Injected failure before atomic commit leaves R0 active and ledger intact.
        with self.assertRaisesRegex(RuntimeError, "injected failure"):
            ledger.activate_revision(
                r1,
                event_id="evt-r1-fail",
                sequence=2,
                expected_base_snapshot_id=a0["snapshot_id"],
                actor_role="publisher_service",
                now=T1,
                approval_state="approved",
                fail_before_commit=True,
            )
        reloaded = cp.PublicationLedger(self.ledger_path)
        self.assertEqual(reloaded.active_snapshot_id, a0["snapshot_id"])
        self.assertEqual(reloaded.active_sequence, 1)

        # Malformed Rbad-like graph (dangling edge endpoint) is refused without touching active R0.
        bad = copy.deepcopy(r0)
        bad["edges"].append({"kind": "FLOW", "source": r0["nodes"][0]["id"], "target": "missing:999"})
        with self.assertRaises(gp.PublishError):
            reloaded.activate_revision(
                bad,
                event_id="evt-rbad",
                sequence=2,
                expected_base_snapshot_id=a0["snapshot_id"],
                actor_role="publisher_service",
                now=T1,
                approval_state="approved",
            )
        self.assertEqual(reloaded.active_snapshot_id, a0["snapshot_id"])

    def test_scn004_reconciliation_handles_duplicates_out_of_order_and_conflicts(self):
        r0 = self._slice_graph("R0")
        r1 = self._slice_graph("R1")
        r2 = self._slice_graph("R2")
        bad = copy.deepcopy(r2)
        bad["edges"].append({"kind": "FLOW", "source": r2["nodes"][0]["id"], "target": "missing:404"})

        ledger = cp.PublicationLedger(self.ledger_path)
        report = cp.reconcile_event_stream(
            ledger,
            [
                {"event_id": "evt-3", "sequence": 3, "graph": r2, "now": T2},
                {"event_id": "evt-1", "sequence": 1, "graph": r0, "now": T0},
                {"event_id": "evt-1", "sequence": 1, "graph": r0, "now": T0},  # exact duplicate
                {"event_id": "evt-2", "sequence": 2, "graph": r1, "now": T1},
                {"event_id": "evt-4-bad", "sequence": 4, "graph": bad, "now": T3},
            ],
        )
        self.assertEqual(report["active_sequence"], 3)
        self.assertEqual(report["active_snapshot_id"], gp.snapshot_id(r2))
        self.assertEqual(report["duplicates_ignored"], ["evt-1"])
        self.assertEqual(len(report["activated"]), 3)
        self.assertEqual(len(report["rejected"]), 1)
        self.assertEqual(report["rejected"][0]["event_id"], "evt-4-bad")

        # Replaying an already-used event_id with DIFFERENT graph content fails closed.
        with self.assertRaises(cp.ConflictError):
            ledger.activate_revision(
                r1,
                event_id="evt-1",
                sequence=4,
                expected_base_snapshot_id=ledger.active_snapshot_id,
                actor_role="publisher_service",
                now=T3,
                approval_state="approved",
            )

        # Attempting to activate an older sequence fails closed without regression.
        with self.assertRaises(cp.ConflictError):
            ledger.activate_revision(
                r0,
                event_id="evt-regress",
                sequence=2,
                expected_base_snapshot_id=ledger.active_snapshot_id,
                actor_role="publisher_service",
                now=T3,
                approval_state="approved",
            )
        self.assertEqual(ledger.active_snapshot_id, gp.snapshot_id(r2))

    def test_scn006_scn007_dec109_proposal_isolation_role_gate_stale_base_and_rollback(self):
        r0 = self._slice_graph("R0")
        r1 = self._slice_graph("R1")
        r2 = self._slice_graph("R2")

        ledger = cp.PublicationLedger(self.ledger_path)
        # DEC-109: initial drawing-baseline acceptance (approval_state='not_applicable').
        a0_unapproved = ledger.activate_revision(
            r0,
            event_id="evt-baseline-initial",
            sequence=1,
            expected_base_snapshot_id=None,
            actor_role="publisher_service",
            now=T0,
            approval_state="not_applicable",
        )
        # Engineering proposal cannot base on an unapproved drawing-baseline acceptance.
        with self.assertRaisesRegex(cp.PublicationControlError, "DEC-109"):
            ledger.stage_proposal(
                r1,
                proposal_id="PROP-BLOCKED",
                expected_base_snapshot_id=a0_unapproved["snapshot_id"],
                proposer_role="reviewer",
                moc_ref="MOC-2026-001",
                now=T1,
            )

        # Publish approved baseline R1, then stage proposal R2.
        a1 = ledger.activate_revision(
            r1,
            event_id="evt-r1-approved",
            sequence=2,
            expected_base_snapshot_id=a0_unapproved["snapshot_id"],
            actor_role=cp.APPROVER_ROLE,
            now=T1,
            approval_state="approved",
        )
        prop = ledger.stage_proposal(
            r2,
            proposal_id="PROP-001",
            expected_base_snapshot_id=a1["snapshot_id"],
            proposer_role="reviewer",
            moc_ref="MOC-2026-002",
            now=T2,
        )
        # Active query must NOT leak proposed snapshot R2 (REQ-009).
        self.assertEqual(ledger.active_snapshot_id, a1["snapshot_id"])
        self.assertEqual(len(ledger.list_proposals()), 1)

        # Reviewer cannot self-escalate to approve (REQ-009 / REQ-017).
        with self.assertRaises(cp.AuthorizationError):
            ledger.approve_and_activate(
                prop["snapshot_id"],
                expected_base_snapshot_id=a1["snapshot_id"],
                approver_role="reviewer",
                now=T3,
            )

        # Stale expected base fails closed (DEC-103 / DEC-105).
        with self.assertRaises(cp.StaleBaseError):
            ledger.approve_and_activate(
                prop["snapshot_id"],
                expected_base_snapshot_id="stale-snapshot-id",
                approver_role=cp.APPROVER_ROLE,
                now=T3,
            )

        # Authorized approver activates proposal R2 atomically.
        promoted = ledger.approve_and_activate(
            prop["snapshot_id"],
            expected_base_snapshot_id=a1["snapshot_id"],
            approver_role=cp.APPROVER_ROLE,
            now=T3,
        )
        self.assertEqual(promoted["outcome"], "approved_and_activated")
        self.assertEqual(ledger.active_snapshot_id, prop["snapshot_id"])
        self.assertEqual(ledger.list_proposals(), [])

        # SCN-007 / REQ-010: time-qualified query and rollback preserve immutable history.
        self.assertEqual(ledger.query_active_as_of(T1)["snapshot_id"], a1["snapshot_id"])
        self.assertEqual(ledger.query_active_as_of(T3)["snapshot_id"], prop["snapshot_id"])

        rb = ledger.rollback_to(
            a1["snapshot_id"],
            expected_base_snapshot_id=prop["snapshot_id"],
            actor_role=cp.APPROVER_ROLE,
            reason="Post-commissioning tie-in deferred",
            now=T4,
        )
        self.assertEqual(rb["outcome"], "rolled_back")
        self.assertEqual(ledger.active_snapshot_id, a1["snapshot_id"])
        # Original promoted snapshot R2 remains preserved in immutable storage.
        self.assertIsNotNone(ledger.get_snapshot(prop["snapshot_id"]))
        self.assertEqual(ledger.query_active_as_of(T4)["snapshot_id"], a1["snapshot_id"])

    def test_canonical_world_intake_validates_and_activates_immutable_snapshot(self):
        world = {
            "schema_version": 1,
            "world": "DEMO-M2",
            "tag_context": "Demo unit test plant",
            "nodes": {
                "S1": {"class": "drawing", "name": "DEMO-SHEET-01"},
                "V1": {"class": "equipment", "tag": "V-101", "sheet": "S1"},
                "P1": {"class": "equipment", "tag": "P-101", "sheet": "S1"},
            },
            "edges": {
                "FLOW": [["V1", "P1"]],
            },
            "revisions": {
                "R0": {"base": None, "moc": None},
            },
        }
        world_path = self.tmp / "demo_canonical_world.json"
        world_path.write_text(json.dumps(world, indent=2) + "\n", encoding="utf-8")

        ledger = cp.PublicationLedger(self.ledger_path)
        res = cp.ingest_canonical_world(
            ledger,
            world_path,
            event_id="evt-world-1",
            sequence=1,
            source_revision="demo:world:R0",
            now=T0,
        )
        self.assertEqual(res["outcome"], "activated")
        active = ledger.get_active_snapshot()
        self.assertIsNotNone(active)
        self.assertEqual(active["node_count"], 3)
        self.assertEqual(active["edge_count"], 3)

        # Invalid canonical world missing required tag_context fails closed against JSON Schema.
        bad_world = copy.deepcopy(world)
        del bad_world["tag_context"]
        bad_path = self.tmp / "bad_canonical_world.json"
        bad_path.write_text(json.dumps(bad_world), encoding="utf-8")
        with self.assertRaisesRegex(gp.PublishError, "schema validation"):
            cp.ingest_canonical_world(
                ledger,
                bad_path,
                event_id="evt-world-bad",
                sequence=2,
                source_revision="demo:world:Rbad",
                now=T1,
            )


if __name__ == "__main__":
    unittest.main()
