#!/usr/bin/env python3
"""M2 Controlled Publication: immutable candidate snapshots, revision reconciliation, proposals,
atomic activation with expected-base checks, and rollback history (DEC-103, DEC-105, DEC-109).

Extends MILESTONE-001's immutable `graph_publish` snapshots with:
- Atomic on-disk publication ledger (write-temp + fsync + replace) so failures never corrupt state.
- Idempotent event-receipt tracking (`SCN-004`, `REQ-007`) preventing duplicate or regressive loads.
- Stale-base expected-snapshot checks (`DEC-103`, `DEC-105`) and strict role-gated promotion of
  proposed snapshots (`DEC-109`, `REQ-009`, `SCN-006`) with zero proposed-state leakage into
  active queries.
- Immutable history, time-qualified queries, stable-ID revision diffs (`SCN-003`), and audited
  rollback (`REQ-010`, `SCN-007`).
- `canonical-world.schema.json` intake helper (`ingest_canonical_world`) translating validated
  canonical worlds into immutable snapshots without coupling to any downstream repository.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Mapping, Sequence

import graph_publish as gp
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
CANONICAL_WORLD_SCHEMA_PATH = ROOT / "schemas" / "canonical-world.schema.json"

APPROVER_ROLE = "engineering_change_approver"
PUBLISHER_ROLES = frozenset({"publisher_service", APPROVER_ROLE})
ALLOWED_APPROVAL_STATES = frozenset({"not_applicable", "proposed", "approved"})


class PublicationControlError(Exception):
    """Base error for controlled-publication invariant violations."""


class StaleBaseError(PublicationControlError):
    """Raised when expected_base_snapshot_id does not match the active snapshot."""


class ConflictError(PublicationControlError):
    """Raised when an event_id is replayed with conflicting snapshot content or regressive sequence."""


class AuthorizationError(PublicationControlError):
    """Raised when an actor role is not permitted to perform a controlled publication action."""


def _parse_iso(ts: str) -> datetime:
    norm = ts.strip()
    if norm.endswith(("Z", "z")):
        norm = norm[:-1] + "+00:00"
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp must include explicit UTC offset: {ts!r}")
    return dt.astimezone(timezone.utc)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def diff_snapshots(base_graph: Mapping[str, Any], next_graph: Mapping[str, Any]) -> dict[str, Any]:
    """Compute a deterministic stable-ID diff between two canonical snapshots (SCN-003, REQ-005)."""
    base = gp.canonical(dict(base_graph))
    nxt = gp.canonical(dict(next_graph))

    base_nodes = {n["id"]: n for n in base["nodes"]}
    next_nodes = {n["id"]: n for n in nxt["nodes"]}

    added_nodes = sorted(set(next_nodes) - set(base_nodes))
    removed_nodes = sorted(set(base_nodes) - set(next_nodes))
    renamed_nodes: list[dict[str, Any]] = []
    for node_id in sorted(set(base_nodes) & set(next_nodes)):
        old_tag, new_tag = base_nodes[node_id].get("tag"), next_nodes[node_id].get("tag")
        old_name, new_name = base_nodes[node_id].get("name"), next_nodes[node_id].get("name")
        if old_tag != new_tag or old_name != new_name:
            renamed_nodes.append(
                {
                    "id": node_id,
                    "old_tag": old_tag,
                    "new_tag": new_tag,
                    "old_name": old_name,
                    "new_name": new_name,
                }
            )

    def _edge_key(edge: Mapping[str, Any]) -> tuple[str, str, str]:
        return (str(edge["kind"]), str(edge["source"]), str(edge["target"]))

    base_edges = {_edge_key(e) for e in base["edges"]}
    next_edges = {_edge_key(e) for e in nxt["edges"]}

    return {
        "base_revision": base["source_revision"],
        "next_revision": nxt["source_revision"],
        "added_node_ids": added_nodes,
        "removed_node_ids": removed_nodes,
        "renamed_nodes": renamed_nodes,
        "added_edges": [
            {"kind": k, "source": s, "target": t} for k, s, t in sorted(next_edges - base_edges)
        ],
        "removed_edges": [
            {"kind": k, "source": s, "target": t} for k, s, t in sorted(base_edges - next_edges)
        ],
    }


def canonical_world_to_graph(world: Mapping[str, Any], *, source_revision: str) -> dict[str, Any]:
    """Validate a `canonical-world.schema.json` document and translate it to `graph_publish` format."""
    schema = json.loads(CANONICAL_WORLD_SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = sorted(
        Draft202012Validator(schema).iter_errors(dict(world)),
        key=lambda err: list(err.path),
    )
    if errors:
        detail = "; ".join(f"{'.'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors)
        raise gp.PublishError(f"canonical world failed schema validation: {detail}")

    world_name = str(world["world"])
    raw_nodes: Mapping[str, Mapping[str, Any]] = world["nodes"]
    raw_edges: Mapping[str, Sequence[Sequence[str]]] = world["edges"]

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    for alias, item in sorted(raw_nodes.items()):
        node_id = f"world:{world_name}:{alias}"
        kind = str(item["class"])
        node: dict[str, Any] = {
            "id": node_id,
            "kind": kind,
            "evidence": [{"world": world_name, "alias": alias}],
        }
        if item.get("tag") is not None:
            node["tag"] = str(item["tag"])
        if item.get("name") is not None:
            node["name"] = str(item["name"])
        nodes.append(node)
        if kind != "drawing" and item.get("sheet") is not None:
            sheet_alias = str(item["sheet"])
            edges.append(
                {
                    "kind": "ON_SHEET",
                    "source": node_id,
                    "target": f"world:{world_name}:{sheet_alias}",
                    "evidence": [{"world": world_name, "sheet": sheet_alias}],
                }
            )

    for edge_kind in ("FLOW", "INSTRUMENT_PARENT", "CROSS_SHEET_REFERENCE"):
        for pair in raw_edges.get(edge_kind) or []:
            src_alias, dst_alias = str(pair[0]), str(pair[1])
            edges.append(
                {
                    "kind": edge_kind,
                    "source": f"world:{world_name}:{src_alias}",
                    "target": f"world:{world_name}:{dst_alias}",
                    "evidence": [{"world": world_name, "edge_kind": edge_kind}],
                }
            )

    return gp.canonical({"source_revision": source_revision, "nodes": nodes, "edges": edges})


class PublicationLedger:
    """Atomic, immutable snapshot and activation ledger for M2 controlled publication."""

    def __init__(self, ledger_path: Path) -> None:
        self._path = ledger_path
        if ledger_path.is_file():
            self._state: dict[str, Any] = json.loads(ledger_path.read_text(encoding="utf-8"))
        else:
            self._state = {
                "schema_version": "1.0.0",
                "active_snapshot_id": None,
                "active_sequence": 0,
                "snapshots": {},
                "event_receipts": {},
                "history": [],
            }
            _atomic_write_json(self._path, self._state)

    @property
    def active_snapshot_id(self) -> str | None:
        return self._state["active_snapshot_id"]

    @property
    def active_sequence(self) -> int:
        return int(self._state["active_sequence"])

    def get_active_snapshot(self) -> dict[str, Any] | None:
        sid = self._state["active_snapshot_id"]
        if sid is None:
            return None
        return copy.deepcopy(self._state["snapshots"][sid])

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        rec = self._state["snapshots"].get(snapshot_id)
        return copy.deepcopy(rec) if rec is not None else None

    def list_proposals(self) -> list[dict[str, Any]]:
        """Return staged proposals separately from active queries (REQ-009, SCN-006)."""
        return [
            copy.deepcopy(rec)
            for rec in self._state["snapshots"].values()
            if rec.get("status") == "proposed"
        ]

    def history(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._state["history"])

    def query_active_as_of(self, as_of_iso: str) -> dict[str, Any] | None:
        """Return the immutable snapshot that was active at `as_of_iso` (REQ-010, SCN-007)."""
        target = _parse_iso(as_of_iso)
        chosen_sid: str | None = None
        for entry in self._state["history"]:
            if entry.get("action") in ("activate", "approve_and_activate", "rollback"):
                if _parse_iso(entry["timestamp"]) <= target:
                    chosen_sid = entry["snapshot_id"]
        return self.get_snapshot(chosen_sid) if chosen_sid is not None else None

    def _persist(self, candidate_state: Mapping[str, Any], *, fail_before_commit: bool = False) -> None:
        if fail_before_commit:
            raise RuntimeError("injected failure before atomic ledger commit")
        _atomic_write_json(self._path, candidate_state)
        self._state = copy.deepcopy(dict(candidate_state))

    def activate_revision(
        self,
        graph: Mapping[str, Any],
        *,
        event_id: str,
        sequence: int,
        expected_base_snapshot_id: str | None,
        actor_role: str,
        now: str,
        approval_state: str = "not_applicable",
        moc_ref: str | None = None,
        fail_before_commit: bool = False,
    ) -> dict[str, Any]:
        """Validate, store an immutable snapshot, and atomically activate it (DEC-103/105/109)."""
        if actor_role not in PUBLISHER_ROLES:
            raise AuthorizationError(f"role {actor_role!r} cannot activate snapshots")
        if approval_state not in ALLOWED_APPROVAL_STATES or approval_state == "proposed":
            raise PublicationControlError(
                f"direct activation requires approval_state in ('not_applicable', 'approved'), got {approval_state!r}"
            )
        _parse_iso(now)
        if sequence < 1:
            raise PublicationControlError(f"revision sequence must be >= 1, got {sequence}")

        canon = gp.canonical(dict(graph))
        sid = gp.snapshot_id(canon)

        # Idempotent event delivery check (SCN-004, REQ-007).
        prior_event = self._state["event_receipts"].get(event_id)
        if prior_event is not None:
            if prior_event["snapshot_id"] == sid and prior_event["sequence"] == sequence:
                return {"outcome": "duplicate_ignored", "snapshot_id": sid, "event_id": event_id}
            raise ConflictError(
                f"event_id {event_id!r} already processed for snapshot {prior_event['snapshot_id']} "
                f"(seq={prior_event['sequence']}), cannot replay with {sid} (seq={sequence})"
            )

        # Prevent silent regression from out-of-order stale events (SCN-004).
        if sequence <= self.active_sequence:
            raise ConflictError(
                f"stale sequence {sequence} cannot replace active sequence {self.active_sequence}"
            )

        # Expected-base concurrency check (DEC-103, DEC-105).
        if expected_base_snapshot_id != self.active_snapshot_id:
            raise StaleBaseError(
                f"expected base {expected_base_snapshot_id!r} != active snapshot {self.active_snapshot_id!r}"
            )

        next_state = copy.deepcopy(self._state)
        prev_sid = next_state["active_snapshot_id"]
        if prev_sid is not None:
            next_state["snapshots"][prev_sid]["status"] = "superseded"

        existing_snap = next_state["snapshots"].get(sid)
        if existing_snap is not None and gp.snapshot_id(existing_snap["graph"]) != sid:
            raise gp.PublishError(f"snapshot {sid} exists with tampered content")

        record = {
            "snapshot_id": sid,
            "source_revision": canon["source_revision"],
            "sequence": sequence,
            "base_snapshot_id": prev_sid,
            "published_at": now,
            "status": "active",
            "approval_state": approval_state,
            "moc_ref": moc_ref,
            "actor_role": actor_role,
            "node_count": len(canon["nodes"]),
            "edge_count": len(canon["edges"]),
            "graph": canon,
        }
        next_state["snapshots"][sid] = record
        next_state["active_snapshot_id"] = sid
        next_state["active_sequence"] = sequence
        next_state["event_receipts"][event_id] = {
            "event_id": event_id,
            "snapshot_id": sid,
            "sequence": sequence,
            "timestamp": now,
        }
        next_state["history"].append(
            {
                "action": "activate",
                "event_id": event_id,
                "snapshot_id": sid,
                "base_snapshot_id": prev_sid,
                "source_revision": canon["source_revision"],
                "sequence": sequence,
                "approval_state": approval_state,
                "moc_ref": moc_ref,
                "actor_role": actor_role,
                "timestamp": now,
            }
        )
        self._persist(next_state, fail_before_commit=fail_before_commit)
        return {
            "outcome": "activated",
            "snapshot_id": sid,
            "base_snapshot_id": prev_sid,
            "sequence": sequence,
        }

    def stage_proposal(
        self,
        graph: Mapping[str, Any],
        *,
        proposal_id: str,
        expected_base_snapshot_id: str | None,
        proposer_role: str,
        moc_ref: str,
        now: str,
    ) -> dict[str, Any]:
        """Stage a proposed snapshot without exposing it to active queries (DEC-109, REQ-009)."""
        _parse_iso(now)
        if not moc_ref.strip():
            raise PublicationControlError("moc_ref is required for an engineering proposal")
        if expected_base_snapshot_id != self.active_snapshot_id:
            raise StaleBaseError(
                f"proposal base {expected_base_snapshot_id!r} != active snapshot {self.active_snapshot_id!r}"
            )
        if expected_base_snapshot_id is not None:
            base_rec = self._state["snapshots"][expected_base_snapshot_id]
            # DEC-109: engineering proposals cannot base on an unapproved drawing-baseline acceptance.
            if base_rec.get("approval_state") != "approved":
                raise PublicationControlError(
                    "DEC-109: engineering proposal requires an approved baseline snapshot, "
                    f"not approval_state={base_rec.get('approval_state')!r}"
                )

        canon = gp.canonical(dict(graph))
        sid = gp.snapshot_id(canon)
        next_state = copy.deepcopy(self._state)
        next_state["snapshots"][sid] = {
            "snapshot_id": sid,
            "proposal_id": proposal_id,
            "source_revision": canon["source_revision"],
            "sequence": self.active_sequence + 1,
            "base_snapshot_id": expected_base_snapshot_id,
            "published_at": now,
            "status": "proposed",
            "approval_state": "proposed",
            "moc_ref": moc_ref,
            "actor_role": proposer_role,
            "node_count": len(canon["nodes"]),
            "edge_count": len(canon["edges"]),
            "graph": canon,
        }
        next_state["history"].append(
            {
                "action": "stage_proposal",
                "proposal_id": proposal_id,
                "snapshot_id": sid,
                "base_snapshot_id": expected_base_snapshot_id,
                "moc_ref": moc_ref,
                "actor_role": proposer_role,
                "timestamp": now,
            }
        )
        self._persist(next_state)
        return {"outcome": "proposed", "proposal_id": proposal_id, "snapshot_id": sid}

    def approve_and_activate(
        self,
        snapshot_id: str,
        *,
        expected_base_snapshot_id: str | None,
        approver_role: str,
        now: str,
        fail_before_commit: bool = False,
    ) -> dict[str, Any]:
        """Approve a staged proposal and atomically promote it (REQ-009, SCN-006)."""
        if approver_role != APPROVER_ROLE:
            raise AuthorizationError(
                f"role {approver_role!r} cannot approve proposals; {APPROVER_ROLE!r} required"
            )
        _parse_iso(now)
        rec = self._state["snapshots"].get(snapshot_id)
        if rec is None or rec.get("status") != "proposed":
            raise PublicationControlError(f"snapshot {snapshot_id!r} is not a staged proposal")
        if expected_base_snapshot_id != self.active_snapshot_id or rec["base_snapshot_id"] != self.active_snapshot_id:
            raise StaleBaseError(
                f"proposal base {rec['base_snapshot_id']!r} / expected {expected_base_snapshot_id!r} "
                f"is stale against active {self.active_snapshot_id!r}"
            )
        # Re-validate snapshot content before activation (REQ-009: approval still requires validation).
        if gp.snapshot_id(rec["graph"]) != snapshot_id:
            raise gp.PublishError(f"staged proposal {snapshot_id} failed content integrity check")

        next_state = copy.deepcopy(self._state)
        prev_sid = next_state["active_snapshot_id"]
        if prev_sid is not None:
            next_state["snapshots"][prev_sid]["status"] = "superseded"
        new_seq = int(next_state["active_sequence"]) + 1
        next_state["snapshots"][snapshot_id]["status"] = "active"
        next_state["snapshots"][snapshot_id]["approval_state"] = "approved"
        next_state["snapshots"][snapshot_id]["approved_by_role"] = approver_role
        next_state["snapshots"][snapshot_id]["approved_at"] = now
        next_state["snapshots"][snapshot_id]["sequence"] = new_seq
        next_state["active_snapshot_id"] = snapshot_id
        next_state["active_sequence"] = new_seq
        next_state["history"].append(
            {
                "action": "approve_and_activate",
                "proposal_id": rec.get("proposal_id"),
                "snapshot_id": snapshot_id,
                "base_snapshot_id": prev_sid,
                "sequence": new_seq,
                "moc_ref": rec.get("moc_ref"),
                "actor_role": approver_role,
                "timestamp": now,
            }
        )
        self._persist(next_state, fail_before_commit=fail_before_commit)
        return {
            "outcome": "approved_and_activated",
            "snapshot_id": snapshot_id,
            "base_snapshot_id": prev_sid,
            "sequence": new_seq,
        }

    def rollback_to(
        self,
        target_snapshot_id: str,
        *,
        expected_base_snapshot_id: str | None,
        actor_role: str,
        reason: str,
        now: str,
    ) -> dict[str, Any]:
        """Atomically reactivate an earlier immutable snapshot while preserving history (REQ-010)."""
        if actor_role != APPROVER_ROLE:
            raise AuthorizationError(
                f"role {actor_role!r} cannot roll back active publication; {APPROVER_ROLE!r} required"
            )
        _parse_iso(now)
        if not reason.strip():
            raise PublicationControlError("rollback requires a non-empty reason")
        if expected_base_snapshot_id != self.active_snapshot_id:
            raise StaleBaseError(
                f"rollback expected base {expected_base_snapshot_id!r} != active {self.active_snapshot_id!r}"
            )
        target = self._state["snapshots"].get(target_snapshot_id)
        if target is None or target.get("status") == "proposed":
            raise PublicationControlError(
                f"cannot roll back to unknown or unapproved snapshot {target_snapshot_id!r}"
            )
        if gp.snapshot_id(target["graph"]) != target_snapshot_id:
            raise gp.PublishError(f"target rollback snapshot {target_snapshot_id} failed integrity check")

        next_state = copy.deepcopy(self._state)
        prev_sid = next_state["active_snapshot_id"]
        if prev_sid is not None and prev_sid != target_snapshot_id:
            next_state["snapshots"][prev_sid]["status"] = "rolled_back"
        next_state["snapshots"][target_snapshot_id]["status"] = "active"
        next_state["active_snapshot_id"] = target_snapshot_id
        # Advance active_sequence monotonically so rolled-back events cannot silently re-trigger.
        next_state["active_sequence"] = int(next_state["active_sequence"]) + 1
        next_state["history"].append(
            {
                "action": "rollback",
                "snapshot_id": target_snapshot_id,
                "previous_snapshot_id": prev_sid,
                "reason": reason,
                "actor_role": actor_role,
                "timestamp": now,
            }
        )
        self._persist(next_state)
        return {
            "outcome": "rolled_back",
            "snapshot_id": target_snapshot_id,
            "previous_snapshot_id": prev_sid,
        }


def reconcile_event_stream(
    ledger: PublicationLedger,
    events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Reconcile an unordered/duplicate stream of revision events deterministically (SCN-004).

    Validates each candidate before activation, sorts eligible candidates by ascending `sequence`,
    ignores exact duplicate `event_id` deliveries, skips stale sequences and invalid graphs without
    corrupting the active snapshot, and returns a reconciliation report.
    """
    ordered = sorted(events, key=lambda e: (int(e["sequence"]), str(e["event_id"])))
    activated: list[dict[str, Any]] = []
    duplicates: list[str] = []
    rejected: list[dict[str, Any]] = []

    for ev in ordered:
        event_id = str(ev["event_id"])
        seq = int(ev["sequence"])
        try:
            res = ledger.activate_revision(
                ev["graph"],
                event_id=event_id,
                sequence=seq,
                expected_base_snapshot_id=ledger.active_snapshot_id,
                actor_role=str(ev.get("actor_role") or "publisher_service"),
                now=str(ev["now"]),
                approval_state=str(ev.get("approval_state") or "approved"),
                moc_ref=ev.get("moc_ref"),
            )
            if res["outcome"] == "duplicate_ignored":
                duplicates.append(event_id)
            else:
                activated.append(res)
        except (gp.PublishError, PublicationControlError) as exc:
            rejected.append({"event_id": event_id, "sequence": seq, "reason": str(exc)})

    return {
        "active_snapshot_id": ledger.active_snapshot_id,
        "active_sequence": ledger.active_sequence,
        "activated": activated,
        "duplicates_ignored": duplicates,
        "rejected": rejected,
    }


def ingest_canonical_world(
    ledger: PublicationLedger,
    world_path: Path,
    *,
    event_id: str,
    sequence: int,
    source_revision: str,
    actor_role: str = APPROVER_ROLE,
    approval_state: str = "approved",
    now: str | None = None,
) -> dict[str, Any]:
    """Load a canonical-world.schema.json file, convert it, and activate it on `ledger`."""
    world = json.loads(world_path.read_text(encoding="utf-8"))
    graph = canonical_world_to_graph(world, source_revision=source_revision)
    ts = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    return ledger.activate_revision(
        graph,
        event_id=event_id,
        sequence=sequence,
        expected_base_snapshot_id=ledger.active_snapshot_id,
        actor_role=actor_role,
        now=ts,
        approval_state=approval_state,
    )
