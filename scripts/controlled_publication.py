#!/usr/bin/env python3
"""M2 Controlled Publication: local ledger exercising proposed publication controls.

Exercises the proposed rules in LIONG-005, LIONG-006, LIONG-008, LIONG-009, and LIONG-REG-001
(including proposed items DEC-103, DEC-105, and DEC-109, which remain proposals pending owner
decisions) with simulated local authorization (LIONG-009:34):

- Content-addressed immutable `snapshots`, append-only immutable `publications`, and isolated
  `proposals` persisted in a locked, integrity-checked JSON ledger (temp write + file fsync +
  atomic replace + directory fsync).
- Separation of simulated roles matching LIONG-009:20-27: `engineering_data_reviewer` stages
  proposals, `engineering_change_approver` records approval decisions, and `logical_publisher`
  activates snapshots, promotes approved proposals, records temporal corrections, and executes
  audited rollbacks.
- Separate monotonic `source_sequence` (source revision stream) and `publication_sequence`
  (ledger activation order) counters, idempotent event receipts, contiguous-sequence gap parking
  (LIONG-005:115-116), and bitemporal `effective_from` / `published_at` queries (SCN-007).
- Mandatory candidate validation helpers for SCN-005 (duplicate tags, invalid classes, missing
  mandatory instrument units) and SCN-008 (instrumentation register parent conflict vs optional
  range gap).
- `canonical-world.schema.json` YAML/JSON intake reusing `scripts/world.py` revision evaluation.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Iterator, Mapping, Sequence

import graph_publish as gp
import world as world_mod
import yaml

ROOT = Path(__file__).resolve().parent.parent
LEDGER_SCHEMA_VERSION = "2.0.0"

REVIEWER_ROLE = "engineering_data_reviewer"
APPROVER_ROLE = "engineering_change_approver"
PUBLISHER_ROLE = "logical_publisher"
ALLOWED_ENGINEERING_DECISIONS = frozenset({"not_applicable", "approved"})
ALLOWED_NODE_KINDS = frozenset(
    {
        "drawing",
        "equipment",
        "valve",
        "pipe_segment",
        "instrument",
        "junction",
        "sheet_connector",
        "connection_point",
    }
)


class PublicationControlError(Exception):
    """Base error for controlled-publication invariant violations."""


class StaleBaseError(PublicationControlError):
    """Raised when expected_base_publication_id does not match the active publication."""


class ConflictError(PublicationControlError):
    """Raised on conflicting event_id replay, regressive sequence, or duplicate proposal_id."""


class AuthorizationError(PublicationControlError):
    """Raised when the caller's simulated role is not permitted for the requested action."""


class CandidateValidationError(PublicationControlError):
    """Raised when mandatory candidate or register validation fails (SCN-005, SCN-008)."""

    def __init__(self, message: str, findings: Sequence[Mapping[str, Any]] = ()) -> None:
        super().__init__(message)
        self.findings: list[dict[str, Any]] = [dict(f) for f in findings]


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PublicationControlError(f"{field_name} must be a non-empty string")
    return value.strip()


def _require_positive_int(value: Any, field_name: str) -> int:
    if type(value) is not int or value < 1:
        raise PublicationControlError(f"{field_name} must be an integer >= 1, got {value!r}")
    return value


def _parse_iso(ts: Any) -> datetime:
    if not isinstance(ts, str) or not ts.strip():
        raise PublicationControlError(f"Timestamp must be a non-empty ISO-8601 UTC string, got {ts!r}")
    norm = ts.strip()
    if norm.endswith(("Z", "z")):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise PublicationControlError(f"Invalid ISO-8601 timestamp {ts!r}: {exc}") from exc
    if dt.tzinfo is None:
        raise PublicationControlError(f"Timestamp must include explicit UTC offset: {ts!r}")
    return dt.astimezone(timezone.utc)


def _fsync_directory(dir_path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    dir_fd = os.open(str(dir_path), flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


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
        _fsync_directory(path.parent)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _compute_state_sha256(state: Mapping[str, Any]) -> str:
    body = {k: v for k, v in state.items() if k != "state_sha256"}
    canonical_bytes = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical_bytes).hexdigest()


def _empty_state() -> dict[str, Any]:
    state: dict[str, Any] = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "active_publication_id": None,
        "publication_sequence": 0,
        "last_source_sequence": 0,
        "snapshots": {},
        "publications": {},
        "proposals": {},
        "temporal_corrections": [],
        "event_receipts": {},
        "history": [],
    }
    state["state_sha256"] = _compute_state_sha256(state)
    return state


def _validate_ledger_state(raw: Any) -> dict[str, Any]:
    """Fail closed if persisted ledger state is malformed or tampered with (LIONG-009:48)."""
    if not isinstance(raw, Mapping):
        raise PublicationControlError("ledger file root must be a JSON object")
    if raw.get("schema_version") != LEDGER_SCHEMA_VERSION:
        raise PublicationControlError(
            f"unsupported ledger schema_version {raw.get('schema_version')!r}; expected {LEDGER_SCHEMA_VERSION!r}"
        )
    expected_digest = raw.get("state_sha256")
    if not isinstance(expected_digest, str) or _compute_state_sha256(raw) != expected_digest:
        raise PublicationControlError("ledger integrity check failed: state_sha256 mismatch")

    required_dicts = ("snapshots", "publications", "proposals", "event_receipts")
    for key in required_dicts:
        if not isinstance(raw.get(key), dict):
            raise PublicationControlError(f"ledger field {key!r} must be a JSON object")
    for key in ("temporal_corrections", "history"):
        if not isinstance(raw.get(key), list):
            raise PublicationControlError(f"ledger field {key!r} must be a JSON list")
    for key in ("publication_sequence", "last_source_sequence"):
        val = raw.get(key)
        if type(val) is not int or val < 0:
            raise PublicationControlError(f"ledger field {key!r} must be a non-negative integer")

    snapshots: dict[str, Any] = raw["snapshots"]
    for sid, rec in snapshots.items():
        if not isinstance(rec, Mapping) or "graph" not in rec:
            raise PublicationControlError(f"malformed snapshot record {sid!r}")
        computed = gp.snapshot_id(rec["graph"])
        if computed != sid:
            raise PublicationControlError(f"snapshot {sid!r} content hash mismatch ({computed!r})")
        if rec.get("node_count") != len(rec["graph"]["nodes"]) or rec.get("edge_count") != len(rec["graph"]["edges"]):
            raise PublicationControlError(f"snapshot {sid!r} node/edge counts do not match stored graph")

    publications: dict[str, Any] = raw["publications"]
    for pub_id, pub in publications.items():
        if not isinstance(pub, Mapping):
            raise PublicationControlError(f"malformed publication record {pub_id!r}")
        if pub.get("snapshot_id") not in snapshots:
            raise PublicationControlError(f"publication {pub_id!r} references missing snapshot {pub.get('snapshot_id')!r}")
        decision = pub.get("engineering_decision")
        if decision not in ALLOWED_ENGINEERING_DECISIONS:
            raise PublicationControlError(f"publication {pub_id!r} has invalid engineering_decision {decision!r}")
        if decision == "approved" and not (isinstance(pub.get("approval_ref"), str) and pub["approval_ref"].strip()):
            raise PublicationControlError(f"approved publication {pub_id!r} is missing approval_ref")
        _parse_iso(pub.get("published_at"))
        _parse_iso(pub.get("effective_from"))

    active_pub = raw.get("active_publication_id")
    if active_pub is not None and active_pub not in publications:
        raise PublicationControlError(f"active_publication_id {active_pub!r} not found in publications")

    prev_ts: datetime | None = None
    for entry in raw["history"]:
        if not isinstance(entry, Mapping):
            raise PublicationControlError("history entry must be a JSON object")
        ts = _parse_iso(entry.get("timestamp"))
        if prev_ts is not None and ts < prev_ts:
            raise PublicationControlError("ledger history timestamps are not monotonic")
        prev_ts = ts

    return copy.deepcopy(dict(raw))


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


def validate_candidate_graph(
    graph: Mapping[str, Any],
    *,
    instrumentation_register: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run mandatory candidate and register validation checks (SCN-005, SCN-008).

    Mandatory failures raise `CandidateValidationError` with structured findings:
    - Invalid graph shape or dangling edge endpoints (`gp.canonical`).
    - Unknown node `kind` outside `ALLOWED_NODE_KINDS` (SCN-005 wrong equipment type).
    - Duplicate non-empty engineering `tag` across distinct nodes (SCN-005 duplicate tag).
    - Instrument node with an explicit `unit` in `instrumentation_register` that is missing/empty
      (SCN-005 missing mandatory instrument unit).
    - Instrumentation register parent conflict where `parent_tag` / `parent_id` disagrees with the
      graph's `INSTRUMENT_PARENT` edge (SCN-008 mandatory parent consistency).

    Optional missing instrument range (`range` absent or null) is recorded in `gaps` without
    blocking publication (SCN-008).
    """
    canon = gp.canonical(dict(graph))
    mandatory_findings: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []

    nodes_by_id = {n["id"]: n for n in canon["nodes"]}
    tags_seen: dict[str, str] = {}
    for node in canon["nodes"]:
        kind = node["kind"]
        if kind not in ALLOWED_NODE_KINDS:
            mandatory_findings.append(
                {
                    "code": "INVALID_NODE_KIND",
                    "severity": "mandatory",
                    "node_id": node["id"],
                    "detail": f"unsupported node kind {kind!r}",
                }
            )
        tag = node.get("tag")
        if tag is not None:
            if not isinstance(tag, str) or not tag.strip():
                mandatory_findings.append(
                    {
                        "code": "EMPTY_TAG",
                        "severity": "mandatory",
                        "node_id": node["id"],
                        "detail": "node tag must be non-empty when present",
                    }
                )
            elif tag in tags_seen:
                mandatory_findings.append(
                    {
                        "code": "DUPLICATE_TAG",
                        "severity": "mandatory",
                        "node_id": node["id"],
                        "conflicting_node_id": tags_seen[tag],
                        "tag": tag,
                        "detail": f"duplicate engineering tag {tag!r} shared by {tags_seen[tag]!r} and {node['id']!r}",
                    }
                )
            else:
                tags_seen[tag] = node["id"]

    # Map instrument node_id -> parent node_id from INSTRUMENT_PARENT edges.
    instrument_parents: dict[str, set[str]] = {}
    for edge in canon["edges"]:
        if edge["kind"] == "INSTRUMENT_PARENT":
            instrument_parents.setdefault(edge["source"], set()).add(edge["target"])

    if instrumentation_register is not None:
        for row in instrumentation_register:
            if not isinstance(row, Mapping):
                mandatory_findings.append(
                    {
                        "code": "MALFORMED_REGISTER_ROW",
                        "severity": "mandatory",
                        "detail": f"instrumentation register row must be a mapping, got {type(row).__name__}",
                    }
                )
                continue
            inst_tag = row.get("instrument_tag")
            inst_id = row.get("instrument_id") or (tags_seen.get(inst_tag) if isinstance(inst_tag, str) else None)
            if not inst_id or inst_id not in nodes_by_id:
                mandatory_findings.append(
                    {
                        "code": "UNKNOWN_REGISTER_INSTRUMENT",
                        "severity": "mandatory",
                        "instrument_tag": inst_tag,
                        "detail": f"register instrument {inst_tag or inst_id!r} does not exist in candidate graph",
                    }
                )
                continue

            unit = row.get("unit")
            if not isinstance(unit, str) or not unit.strip():
                mandatory_findings.append(
                    {
                        "code": "MISSING_MANDATORY_INSTRUMENT_UNIT",
                        "severity": "mandatory",
                        "node_id": inst_id,
                        "instrument_tag": inst_tag,
                        "detail": f"instrument {inst_tag or inst_id!r} is missing mandatory engineering unit",
                    }
                )

            reg_parent_tag = row.get("parent_tag")
            reg_parent_id = row.get("parent_id") or (
                tags_seen.get(reg_parent_tag) if isinstance(reg_parent_tag, str) else None
            )
            graph_parents = instrument_parents.get(inst_id, set())
            if reg_parent_id is None or reg_parent_id not in nodes_by_id:
                mandatory_findings.append(
                    {
                        "code": "UNKNOWN_REGISTER_PARENT",
                        "severity": "mandatory",
                        "node_id": inst_id,
                        "parent_tag": reg_parent_tag,
                        "detail": f"register parent {reg_parent_tag or reg_parent_id!r} does not resolve in graph",
                    }
                )
            elif graph_parents != {reg_parent_id}:
                graph_parent_tags = sorted(nodes_by_id[p].get("tag") or p for p in graph_parents)
                reg_parent_label = nodes_by_id[reg_parent_id].get("tag") or reg_parent_id
                mandatory_findings.append(
                    {
                        "code": "INSTRUMENT_PARENT_CONFLICT",
                        "severity": "mandatory",
                        "node_id": inst_id,
                        "instrument_tag": inst_tag or nodes_by_id[inst_id].get("tag"),
                        "graph_parents": graph_parent_tags,
                        "register_parent": reg_parent_label,
                        "detail": (
                            f"parent conflict for {inst_tag or inst_id!r}: graph has {graph_parent_tags}, "
                            f"instrumentation register declares {reg_parent_label!r}"
                        ),
                    }
                )

            if row.get("range") is None or (isinstance(row.get("range"), str) and not row["range"].strip()):
                gaps.append(
                    {
                        "code": "MISSING_OPTIONAL_INSTRUMENT_RANGE",
                        "severity": "gap",
                        "node_id": inst_id,
                        "instrument_tag": inst_tag or nodes_by_id[inst_id].get("tag"),
                        "detail": f"optional instrument range not supplied for {inst_tag or inst_id!r}",
                    }
                )

    if mandatory_findings:
        summary = "; ".join(f["code"] + ": " + f["detail"] for f in mandatory_findings)
        raise CandidateValidationError(f"candidate validation failed: {summary}", findings=mandatory_findings)

    return {"mandatory_pass": True, "findings": [], "gaps": gaps}


def load_canonical_world(world_path: Path) -> dict[str, Any]:
    """Load a canonical-world.schema.json YAML or JSON document."""
    try:
        loaded = yaml.safe_load(world_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise gp.PublishError(f"failed to load canonical world {world_path}: {exc}") from exc
    if not isinstance(loaded, Mapping):
        raise gp.PublishError(
            f"canonical world must be a YAML/JSON object, got {type(loaded).__name__}"
        )
    return dict(loaded)


def canonical_world_to_graph(
    world_doc: Any,
    *,
    revision: str,
    source_revision: str | None = None,
) -> dict[str, Any]:
    """Validate a canonical world and materialize `revision` via `scripts/world.py`."""
    if not isinstance(world_doc, Mapping):
        raise gp.PublishError(
            f"canonical world must be a mapping, got {type(world_doc).__name__}"
        )
    raw = dict(world_doc)
    errors = world_mod.schema_errors(raw)
    if errors:
        raise gp.PublishError(f"canonical world failed schema validation: {'; '.join(errors)}")

    revisions = raw.get("revisions") or {}
    if revision not in revisions:
        raise gp.PublishError(f"canonical world has no revision named {revision!r}")
    rev_spec = revisions[revision]
    if rev_spec.get("expected") == "rejected":
        raise gp.PublishError(
            f"canonical world revision {revision!r} is marked expected: rejected and cannot be ingested"
        )

    try:
        materialized = world_mod.state(raw, revision)
    except world_mod.RevisionError as exc:
        raise gp.PublishError(f"canonical world revision {revision!r} failed to build: {exc}") from exc

    found_problems = world_mod.problems(materialized)
    if found_problems:
        raise gp.PublishError(
            f"canonical world revision {revision!r} is invalid: {'; '.join(found_problems)}"
        )

    world_name = str(raw["world"])
    nodes: list[dict[str, Any]] = []
    for alias, item in sorted(materialized.nodes.items()):
        node_id = f"world:{world_name}:{alias}"
        evidence_entry: dict[str, Any] = {"world": world_name, "revision": revision, "alias": alias}
        if item.get("role") is not None:
            evidence_entry["role"] = item["role"]
        if item.get("attributes") is not None:
            evidence_entry["attributes"] = copy.deepcopy(item["attributes"])
        node: dict[str, Any] = {
            "id": node_id,
            "kind": str(item["class"]),
            "evidence": [evidence_entry],
        }
        if item.get("tag") is not None:
            node["tag"] = str(item["tag"])
        if item.get("name") is not None:
            node["name"] = str(item["name"])
        nodes.append(node)

    edges: list[dict[str, Any]] = []
    for edge in sorted(materialized.all_edges()):
        edges.append(
            {
                "kind": edge.kind,
                "source": f"world:{world_name}:{edge.source}",
                "target": f"world:{world_name}:{edge.target}",
                "evidence": [{"world": world_name, "revision": revision, "edge_kind": edge.kind}],
            }
        )

    rev_label = source_revision or f"{world_name}:{revision}"
    return gp.canonical({"source_revision": rev_label, "nodes": nodes, "edges": edges})


class PublicationLedger:
    """Locked, integrity-checked local ledger for immutable snapshots, publications, and proposals."""

    def __init__(self, ledger_path: Path) -> None:
        self._path = ledger_path
        self._lock_path = ledger_path.with_name(f"{ledger_path.name}.lock")
        if ledger_path.is_file():
            self._state = self._read_state_locked()
        else:
            # Opening a non-existent ledger does not create files on disk until first mutation.
            self._state = _empty_state()

    @contextmanager
    def _file_lock(self, *, exclusive: bool) -> Iterator[None]:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _load_disk_unlocked(self) -> dict[str, Any]:
        if not self._path.is_file():
            return _empty_state()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PublicationControlError(f"failed to parse ledger {self._path}: {exc}") from exc
        return _validate_ledger_state(raw)

    def _read_state_locked(self) -> dict[str, Any]:
        with self._file_lock(exclusive=False):
            state = self._load_disk_unlocked()
            self._state = state
            return copy.deepcopy(state)

    def _commit_unlocked(self, candidate_state: dict[str, Any]) -> None:
        candidate_state["state_sha256"] = _compute_state_sha256(candidate_state)
        validated = _validate_ledger_state(candidate_state)
        _atomic_write_json(self._path, validated)
        self._state = validated

    def _ensure_monotonic_timestamp(self, state: Mapping[str, Any], ts: str) -> datetime:
        parsed = _parse_iso(ts)
        history = state["history"]
        if history:
            prev = _parse_iso(history[-1]["timestamp"])
            if parsed < prev:
                raise PublicationControlError(
                    f"timestamp {ts!r} precedes previous history timestamp {history[-1]['timestamp']!r}"
                )
        return parsed

    def _store_immutable_snapshot(self, state: dict[str, Any], canon: dict[str, Any]) -> str:
        sid = gp.snapshot_id(canon)
        existing = state["snapshots"].get(sid)
        if existing is not None:
            if gp.snapshot_id(existing["graph"]) != sid or existing["graph"] != canon:
                raise gp.PublishError(f"snapshot {sid} already exists with conflicting content")
            return sid
        state["snapshots"][sid] = {
            "snapshot_id": sid,
            "source_revision": canon["source_revision"],
            "node_count": len(canon["nodes"]),
            "edge_count": len(canon["edges"]),
            "graph": canon,
        }
        return sid

    @property
    def active_publication_id(self) -> str | None:
        return self._read_state_locked()["active_publication_id"]

    @property
    def active_snapshot_id(self) -> str | None:
        state = self._read_state_locked()
        pub_id = state["active_publication_id"]
        return state["publications"][pub_id]["snapshot_id"] if pub_id is not None else None

    @property
    def publication_sequence(self) -> int:
        return int(self._read_state_locked()["publication_sequence"])

    @property
    def last_source_sequence(self) -> int:
        return int(self._read_state_locked()["last_source_sequence"])

    def get_active_publication(self) -> dict[str, Any] | None:
        state = self._read_state_locked()
        pub_id = state["active_publication_id"]
        if pub_id is None:
            return None
        return self._hydrate_publication(state, pub_id)

    def get_publication(self, publication_id: str) -> dict[str, Any] | None:
        state = self._read_state_locked()
        if publication_id not in state["publications"]:
            return None
        return self._hydrate_publication(state, publication_id)

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        state = self._read_state_locked()
        rec = state["snapshots"].get(snapshot_id)
        return copy.deepcopy(rec) if rec is not None else None

    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        state = self._read_state_locked()
        rec = state["proposals"].get(proposal_id)
        if rec is None:
            return None
        out = copy.deepcopy(rec)
        out["snapshot"] = copy.deepcopy(state["snapshots"][rec["snapshot_id"]])
        return out

    def list_proposals(self) -> list[dict[str, Any]]:
        """Return open proposals separately from published state (REQ-009, SCN-006)."""
        state = self._read_state_locked()
        result: list[dict[str, Any]] = []
        for proposal_id in sorted(state["proposals"]):
            rec = state["proposals"][proposal_id]
            if rec["state"] in ("proposed", "approved"):
                item = copy.deepcopy(rec)
                item["snapshot"] = copy.deepcopy(state["snapshots"][rec["snapshot_id"]])
                result.append(item)
        return result

    def history(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._read_state_locked()["history"])

    def _hydrate_publication(self, state: Mapping[str, Any], publication_id: str) -> dict[str, Any]:
        pub = copy.deepcopy(state["publications"][publication_id])
        snap = copy.deepcopy(state["snapshots"][pub["snapshot_id"]])
        pub["node_count"] = snap["node_count"]
        pub["edge_count"] = snap["edge_count"]
        pub["graph"] = snap["graph"]
        return pub

    def query_active_as_of(self, as_of_iso: str) -> dict[str, Any] | None:
        """Return the immutable publication that was active at `as_of_iso` (published time)."""
        target = _parse_iso(as_of_iso)
        state = self._read_state_locked()
        chosen_pub: str | None = None
        for entry in state["history"]:
            if entry.get("action") in ("activate", "publish_approved_proposal", "rollback"):
                if _parse_iso(entry["timestamp"]) <= target:
                    chosen_pub = entry["publication_id"]
        return self._hydrate_publication(state, chosen_pub) if chosen_pub is not None else None

    def query_effective_as_of(self, effective_at: str, *, known_at: str) -> dict[str, Any] | None:
        """Bitemporal query distinguishing engineering effective time from knowledge time (SCN-007).

        Builds the effective timeline in publication order for all publications known by
        `known_at` (applying any temporal corrections known by `known_at`). A later publication
        supersedes earlier timeline segments starting at or after its effective start, so a later
        published revision is never shadowed by an earlier superseded or rolled-back publication.
        """
        eff_target = _parse_iso(effective_at)
        known_target = _parse_iso(known_at)
        state = self._read_state_locked()

        effective_overrides: dict[str, datetime] = {}
        for corr in state["temporal_corrections"]:
            if _parse_iso(corr["published_at"]) <= known_target:
                effective_overrides[corr["target_publication_id"]] = _parse_iso(corr["new_effective_from"])

        known_pubs = [
            pub
            for pub in state["publications"].values()
            if _parse_iso(pub["published_at"]) <= known_target
        ]
        known_pubs.sort(key=lambda p: int(p["publication_sequence"]))

        # Timeline segments: list of (effective_start, publication_id), strictly increasing by start.
        timeline: list[tuple[datetime, str]] = []
        for pub in known_pubs:
            pub_id = pub["publication_id"]
            eff_start = effective_overrides.get(pub_id, _parse_iso(pub["effective_from"]))
            # Later publications supersede any earlier segments at or after `eff_start`.
            timeline = [(start, pid) for start, pid in timeline if start < eff_start]
            timeline.append((eff_start, pub_id))

        chosen_pub_id: str | None = None
        for start, pid in timeline:
            if start <= eff_target:
                chosen_pub_id = pid
            else:
                break
        return self._hydrate_publication(state, chosen_pub_id) if chosen_pub_id is not None else None

    def activate_revision(
        self,
        graph: Mapping[str, Any],
        *,
        event_id: str,
        sequence: int,
        expected_base_publication_id: str | None,
        actor_role: str,
        engineering_decision: str,
        now: str,
        approval_ref: str | None = None,
        moc_ref: str | None = None,
        effective_from: str | None = None,
        instrumentation_register: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Validate, store an immutable snapshot, and atomically publish a new publication ID."""
        if actor_role != PUBLISHER_ROLE:
            raise AuthorizationError(
                f"role {actor_role!r} cannot activate snapshots; {PUBLISHER_ROLE!r} required"
            )
        _require_non_empty_str(event_id, "event_id")
        seq = _require_positive_int(sequence, "sequence")
        if engineering_decision not in ALLOWED_ENGINEERING_DECISIONS:
            raise PublicationControlError(
                f"engineering_decision must be one of {sorted(ALLOWED_ENGINEERING_DECISIONS)}, "
                f"got {engineering_decision!r}"
            )
        if engineering_decision == "approved":
            approval_ref = _require_non_empty_str(approval_ref, "approval_ref")
        elif approval_ref is not None:
            raise PublicationControlError(
                "engineering_decision='not_applicable' must not carry an approval_ref"
            )

        _parse_iso(now)
        eff_iso = effective_from if effective_from is not None else now
        _parse_iso(eff_iso)

        validation = validate_candidate_graph(graph, instrumentation_register=instrumentation_register)
        canon = gp.canonical(dict(graph))
        sid = gp.snapshot_id(canon)

        with self._file_lock(exclusive=True):
            state = self._load_disk_unlocked()

            # Idempotent event delivery check (SCN-004, REQ-007).
            prior_event = state["event_receipts"].get(event_id)
            if prior_event is not None:
                if (
                    prior_event["snapshot_id"] == sid
                    and prior_event["source_sequence"] == seq
                    and prior_event["engineering_decision"] == engineering_decision
                    and prior_event.get("approval_ref") == approval_ref
                ):
                    return {
                        "outcome": "duplicate_ignored",
                        "publication_id": prior_event["publication_id"],
                        "snapshot_id": sid,
                        "event_id": event_id,
                    }
                raise ConflictError(
                    f"event_id {event_id!r} already processed for snapshot {prior_event['snapshot_id']} "
                    f"(seq={prior_event['source_sequence']}), cannot replay with {sid} (seq={seq})"
                )

            self._ensure_monotonic_timestamp(state, now)

            # Separate source_sequence check (independent of proposal promotions or rollbacks).
            if seq <= int(state["last_source_sequence"]):
                raise ConflictError(
                    f"stale source sequence {seq} cannot replace last_source_sequence {state['last_source_sequence']}"
                )

            active_pub_id = state["active_publication_id"]
            if expected_base_publication_id != active_pub_id:
                raise StaleBaseError(
                    f"expected base publication {expected_base_publication_id!r} != active {active_pub_id!r}"
                )

            # LIONG-008:46: an unapproved not_applicable baseline cannot overwrite an approved baseline.
            if active_pub_id is not None:
                active_pub = state["publications"][active_pub_id]
                if active_pub["engineering_decision"] == "approved" and engineering_decision == "not_applicable":
                    raise PublicationControlError(
                        "cannot activate engineering_decision='not_applicable' over an approved baseline"
                    )

            self._store_immutable_snapshot(state, canon)
            next_pub_seq = int(state["publication_sequence"]) + 1
            pub_id = f"pub-{next_pub_seq:04d}"

            state["publications"][pub_id] = {
                "publication_id": pub_id,
                "snapshot_id": sid,
                "predecessor_publication_id": active_pub_id,
                "source_revision": canon["source_revision"],
                "source_sequence": seq,
                "publication_sequence": next_pub_seq,
                "published_at": now,
                "effective_from": eff_iso,
                "engineering_decision": engineering_decision,
                "approval_ref": approval_ref,
                "moc_ref": moc_ref,
                "actor_role": actor_role,
                "gaps": validation["gaps"],
            }
            state["active_publication_id"] = pub_id
            state["publication_sequence"] = next_pub_seq
            state["last_source_sequence"] = seq
            state["event_receipts"][event_id] = {
                "event_id": event_id,
                "publication_id": pub_id,
                "snapshot_id": sid,
                "source_sequence": seq,
                "engineering_decision": engineering_decision,
                "approval_ref": approval_ref,
                "timestamp": now,
            }
            state["history"].append(
                {
                    "action": "activate",
                    "event_id": event_id,
                    "publication_id": pub_id,
                    "predecessor_publication_id": active_pub_id,
                    "snapshot_id": sid,
                    "source_revision": canon["source_revision"],
                    "source_sequence": seq,
                    "publication_sequence": next_pub_seq,
                    "engineering_decision": engineering_decision,
                    "approval_ref": approval_ref,
                    "moc_ref": moc_ref,
                    "actor_role": actor_role,
                    "timestamp": now,
                }
            )
            self._commit_unlocked(state)
            return {
                "outcome": "activated",
                "publication_id": pub_id,
                "snapshot_id": sid,
                "predecessor_publication_id": active_pub_id,
                "source_sequence": seq,
                "publication_sequence": next_pub_seq,
                "gaps": validation["gaps"],
            }

    def stage_proposal(
        self,
        graph: Mapping[str, Any],
        *,
        proposal_id: str,
        expected_base_publication_id: str,
        proposer_role: str,
        moc_ref: str,
        now: str,
        instrumentation_register: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Stage a proposal in isolated storage without touching snapshots or publications."""
        if proposer_role != REVIEWER_ROLE:
            raise AuthorizationError(
                f"role {proposer_role!r} cannot stage proposals; {REVIEWER_ROLE!r} required"
            )
        pid = _require_non_empty_str(proposal_id, "proposal_id")
        base_pid = _require_non_empty_str(expected_base_publication_id, "expected_base_publication_id")
        moc = _require_non_empty_str(moc_ref, "moc_ref")
        _parse_iso(now)

        validation = validate_candidate_graph(graph, instrumentation_register=instrumentation_register)
        canon = gp.canonical(dict(graph))

        with self._file_lock(exclusive=True):
            state = self._load_disk_unlocked()
            if pid in state["proposals"]:
                raise ConflictError(f"proposal_id {pid!r} already exists")
            self._ensure_monotonic_timestamp(state, now)

            active_pub_id = state["active_publication_id"]
            if active_pub_id is None:
                raise PublicationControlError(
                    "cannot stage an engineering proposal before an approved baseline is published"
                )
            if base_pid != active_pub_id:
                raise StaleBaseError(
                    f"proposal base publication {base_pid!r} != active {active_pub_id!r}"
                )

            base_pub = state["publications"][active_pub_id]
            # Proposed rule DEC-109 / LIONG-005:43-48: baseline must have explicit engineering approval.
            if base_pub["engineering_decision"] != "approved":
                raise PublicationControlError(
                    "DEC-109 (proposed): engineering proposal requires an approved baseline publication, "
                    f"not engineering_decision={base_pub['engineering_decision']!r}"
                )

            sid = self._store_immutable_snapshot(state, canon)
            state["proposals"][pid] = {
                "proposal_id": pid,
                "snapshot_id": sid,
                "source_revision": canon["source_revision"],
                "base_publication_id": active_pub_id,
                "base_snapshot_id": base_pub["snapshot_id"],
                "moc_ref": moc,
                "proposer_role": proposer_role,
                "staged_at": now,
                "state": "proposed",
                "approval_ref": None,
                "approved_by_role": None,
                "approved_at": None,
                "promoted_publication_id": None,
                "gaps": validation["gaps"],
            }
            state["history"].append(
                {
                    "action": "stage_proposal",
                    "proposal_id": pid,
                    "snapshot_id": sid,
                    "base_publication_id": active_pub_id,
                    "moc_ref": moc,
                    "actor_role": proposer_role,
                    "timestamp": now,
                }
            )
            self._commit_unlocked(state)
            return {
                "outcome": "proposed",
                "proposal_id": pid,
                "snapshot_id": sid,
                "base_publication_id": active_pub_id,
            }

    def approve_proposal(
        self,
        proposal_id: str,
        *,
        expected_base_publication_id: str,
        approver_role: str,
        approval_ref: str,
        now: str,
    ) -> dict[str, Any]:
        """Record engineering-change approval on a staged proposal without activating it."""
        if approver_role != APPROVER_ROLE:
            raise AuthorizationError(
                f"role {approver_role!r} cannot approve proposals; {APPROVER_ROLE!r} required"
            )
        pid = _require_non_empty_str(proposal_id, "proposal_id")
        base_pid = _require_non_empty_str(expected_base_publication_id, "expected_base_publication_id")
        aref = _require_non_empty_str(approval_ref, "approval_ref")
        _parse_iso(now)

        with self._file_lock(exclusive=True):
            state = self._load_disk_unlocked()
            self._ensure_monotonic_timestamp(state, now)

            prop = state["proposals"].get(pid)
            if prop is None or prop["state"] != "proposed":
                raise PublicationControlError(f"proposal {pid!r} is not in 'proposed' state")

            active_pub_id = state["active_publication_id"]
            if base_pid != active_pub_id or prop["base_publication_id"] != active_pub_id:
                raise StaleBaseError(
                    f"proposal {pid!r} base {prop['base_publication_id']!r} / expected {base_pid!r} "
                    f"is stale against active publication {active_pub_id!r}; rebase and re-review required"
                )

            prop["state"] = "approved"
            prop["approval_ref"] = aref
            prop["approved_by_role"] = approver_role
            prop["approved_at"] = now
            state["history"].append(
                {
                    "action": "approve_proposal",
                    "proposal_id": pid,
                    "snapshot_id": prop["snapshot_id"],
                    "base_publication_id": active_pub_id,
                    "approval_ref": aref,
                    "moc_ref": prop["moc_ref"],
                    "actor_role": approver_role,
                    "timestamp": now,
                }
            )
            self._commit_unlocked(state)
            return {
                "outcome": "approved",
                "proposal_id": pid,
                "snapshot_id": prop["snapshot_id"],
                "approval_ref": aref,
                "base_publication_id": active_pub_id,
            }

    def publish_approved_proposal(
        self,
        proposal_id: str,
        *,
        expected_base_publication_id: str,
        actor_role: str,
        now: str,
        effective_from: str | None = None,
    ) -> dict[str, Any]:
        """Logical publisher atomically promotes an approved proposal to a new publication ID."""
        if actor_role != PUBLISHER_ROLE:
            raise AuthorizationError(
                f"role {actor_role!r} cannot activate proposals; {PUBLISHER_ROLE!r} required"
            )
        pid = _require_non_empty_str(proposal_id, "proposal_id")
        base_pid = _require_non_empty_str(expected_base_publication_id, "expected_base_publication_id")
        _parse_iso(now)
        eff_iso = effective_from if effective_from is not None else now
        _parse_iso(eff_iso)

        with self._file_lock(exclusive=True):
            state = self._load_disk_unlocked()
            self._ensure_monotonic_timestamp(state, now)

            prop = state["proposals"].get(pid)
            if prop is None or prop["state"] != "approved" or not prop.get("approval_ref"):
                raise PublicationControlError(
                    f"proposal {pid!r} does not have a valid engineering approval"
                )

            active_pub_id = state["active_publication_id"]
            if base_pid != active_pub_id or prop["base_publication_id"] != active_pub_id:
                raise StaleBaseError(
                    f"proposal {pid!r} base {prop['base_publication_id']!r} / expected {base_pid!r} "
                    f"is stale against active publication {active_pub_id!r}; rebase and renewed approval required"
                )

            sid = prop["snapshot_id"]
            snap = state["snapshots"][sid]
            # Re-validate candidate content before activation (REQ-009).
            validate_candidate_graph(snap["graph"])
            if gp.snapshot_id(snap["graph"]) != sid:
                raise gp.PublishError(f"proposal snapshot {sid} failed integrity check")

            next_pub_seq = int(state["publication_sequence"]) + 1
            pub_id = f"pub-{next_pub_seq:04d}"

            state["publications"][pub_id] = {
                "publication_id": pub_id,
                "snapshot_id": sid,
                "predecessor_publication_id": active_pub_id,
                "source_revision": prop["source_revision"],
                "source_sequence": None,
                "publication_sequence": next_pub_seq,
                "published_at": now,
                "effective_from": eff_iso,
                "engineering_decision": "approved",
                "approval_ref": prop["approval_ref"],
                "moc_ref": prop["moc_ref"],
                "proposal_id": pid,
                "actor_role": actor_role,
                "gaps": prop.get("gaps", []),
            }
            prop["state"] = "promoted"
            prop["promoted_publication_id"] = pub_id
            state["active_publication_id"] = pub_id
            state["publication_sequence"] = next_pub_seq
            state["history"].append(
                {
                    "action": "publish_approved_proposal",
                    "proposal_id": pid,
                    "publication_id": pub_id,
                    "predecessor_publication_id": active_pub_id,
                    "snapshot_id": sid,
                    "publication_sequence": next_pub_seq,
                    "approval_ref": prop["approval_ref"],
                    "moc_ref": prop["moc_ref"],
                    "actor_role": actor_role,
                    "timestamp": now,
                }
            )
            self._commit_unlocked(state)
            return {
                "outcome": "published_proposal",
                "proposal_id": pid,
                "publication_id": pub_id,
                "snapshot_id": sid,
                "predecessor_publication_id": active_pub_id,
                "publication_sequence": next_pub_seq,
            }

    def rollback_to(
        self,
        target_publication_id: str,
        *,
        expected_base_publication_id: str,
        actor_role: str,
        rollback_authorization_ref: str,
        moc_ref: str,
        reason: str,
        now: str,
        effective_from: str | None = None,
    ) -> dict[str, Any]:
        """Publish a new rollback publication referencing an earlier published snapshot (REQ-010).

        Preserves the target publication's `engineering_decision`, `approval_ref`, and
        `effective_from` (unless an explicit engineering `effective_from` is supplied) so rolling
        back to a `not_applicable` drawing baseline never relabels it as `approved` (LIONG-008:45)
        and publication time never stands in for engineering effective time (SCN-007).
        Creates a distinct new `publication_id` so earlier publications stay immutable and stale
        proposals anchored to the target's old `publication_id` do not silently reactivate.
        """
        if actor_role != PUBLISHER_ROLE:
            raise AuthorizationError(
                f"role {actor_role!r} cannot execute rollback; {PUBLISHER_ROLE!r} required"
            )
        target_pub_id = _require_non_empty_str(target_publication_id, "target_publication_id")
        base_pid = _require_non_empty_str(expected_base_publication_id, "expected_base_publication_id")
        rb_auth = _require_non_empty_str(rollback_authorization_ref, "rollback_authorization_ref")
        moc = _require_non_empty_str(moc_ref, "moc_ref")
        why = _require_non_empty_str(reason, "reason")
        _parse_iso(now)
        if effective_from is not None:
            _parse_iso(effective_from)

        with self._file_lock(exclusive=True):
            state = self._load_disk_unlocked()
            self._ensure_monotonic_timestamp(state, now)

            active_pub_id = state["active_publication_id"]
            if base_pid != active_pub_id:
                raise StaleBaseError(
                    f"rollback expected base {base_pid!r} != active publication {active_pub_id!r}"
                )
            if target_pub_id == active_pub_id:
                raise PublicationControlError(
                    f"cannot roll back to already-active publication {target_pub_id!r}"
                )

            target_pub = state["publications"].get(target_pub_id)
            if target_pub is None:
                raise PublicationControlError(f"unknown target publication {target_pub_id!r}")
            target_sid = target_pub["snapshot_id"]
            active_sid = state["publications"][active_pub_id]["snapshot_id"]
            if target_sid == active_sid:
                raise PublicationControlError(
                    f"cannot roll back to publication {target_pub_id!r} with identical active snapshot {active_sid!r}"
                )

            target_snap = state["snapshots"][target_sid]
            if gp.snapshot_id(target_snap["graph"]) != target_sid:
                raise gp.PublishError(f"target rollback snapshot {target_sid} failed integrity check")

            next_pub_seq = int(state["publication_sequence"]) + 1
            new_pub_id = f"pub-{next_pub_seq:04d}"
            eff_iso = effective_from if effective_from is not None else target_pub["effective_from"]

            state["publications"][new_pub_id] = {
                "publication_id": new_pub_id,
                "snapshot_id": target_sid,
                "predecessor_publication_id": active_pub_id,
                "rollback_target_publication_id": target_pub_id,
                "source_revision": target_pub["source_revision"],
                "source_sequence": None,
                "publication_sequence": next_pub_seq,
                "published_at": now,
                "effective_from": eff_iso,
                "engineering_decision": target_pub["engineering_decision"],
                "approval_ref": target_pub["approval_ref"],
                "rollback_authorization_ref": rb_auth,
                "moc_ref": moc,
                "reason": why,
                "actor_role": actor_role,
                "gaps": target_pub.get("gaps", []),
            }
            state["active_publication_id"] = new_pub_id
            state["publication_sequence"] = next_pub_seq
            state["history"].append(
                {
                    "action": "rollback",
                    "publication_id": new_pub_id,
                    "rollback_target_publication_id": target_pub_id,
                    "previous_publication_id": active_pub_id,
                    "snapshot_id": target_sid,
                    "publication_sequence": next_pub_seq,
                    "engineering_decision": target_pub["engineering_decision"],
                    "approval_ref": target_pub["approval_ref"],
                    "rollback_authorization_ref": rb_auth,
                    "moc_ref": moc,
                    "reason": why,
                    "actor_role": actor_role,
                    "timestamp": now,
                }
            )
            self._commit_unlocked(state)
            return {
                "outcome": "rolled_back",
                "publication_id": new_pub_id,
                "rollback_target_publication_id": target_pub_id,
                "previous_publication_id": active_pub_id,
                "snapshot_id": target_sid,
                "engineering_decision": target_pub["engineering_decision"],
                "publication_sequence": next_pub_seq,
            }

    def record_temporal_correction(
        self,
        *,
        correction_id: str,
        target_publication_id: str,
        new_effective_from: str,
        moc_ref: str,
        approval_ref: str,
        reason: str,
        actor_role: str,
        now: str,
    ) -> dict[str, Any]:
        """Record a bitemporal correction (SCN-007 C1) without mutating historical publications."""
        if actor_role != PUBLISHER_ROLE:
            raise AuthorizationError(
                f"role {actor_role!r} cannot record temporal corrections; {PUBLISHER_ROLE!r} required"
            )
        cid = _require_non_empty_str(correction_id, "correction_id")
        target_pid = _require_non_empty_str(target_publication_id, "target_publication_id")
        _parse_iso(new_effective_from)
        moc = _require_non_empty_str(moc_ref, "moc_ref")
        aref = _require_non_empty_str(approval_ref, "approval_ref")
        why = _require_non_empty_str(reason, "reason")
        _parse_iso(now)

        with self._file_lock(exclusive=True):
            state = self._load_disk_unlocked()
            self._ensure_monotonic_timestamp(state, now)
            if target_pid not in state["publications"]:
                raise PublicationControlError(f"unknown target publication {target_pid!r}")
            if any(c["correction_id"] == cid for c in state["temporal_corrections"]):
                raise ConflictError(f"correction_id {cid!r} already recorded")

            corr = {
                "correction_id": cid,
                "target_publication_id": target_pid,
                "new_effective_from": new_effective_from,
                "moc_ref": moc,
                "approval_ref": aref,
                "reason": why,
                "actor_role": actor_role,
                "published_at": now,
            }
            state["temporal_corrections"].append(corr)
            state["history"].append(
                {
                    "action": "temporal_correction",
                    "correction_id": cid,
                    "target_publication_id": target_pid,
                    "new_effective_from": new_effective_from,
                    "moc_ref": moc,
                    "approval_ref": aref,
                    "reason": why,
                    "actor_role": actor_role,
                    "timestamp": now,
                }
            )
            self._commit_unlocked(state)
            return {"outcome": "correction_recorded", **corr}


def reconcile_event_stream(
    ledger: PublicationLedger,
    events: Sequence[Any],
    *,
    actor_role: str = PUBLISHER_ROLE,
) -> dict[str, Any]:
    """Reconcile an unordered/duplicate revision event stream deterministically (SCN-004).

    Authority comes exclusively from `actor_role` (never from payload fields; LIONG-009:18).
    Malformed events are recorded in `rejected` rather than aborting the batch. Events whose
    `sequence` skips missing predecessors (`sequence > last_source_sequence + 1`) are parked in
    `parked` with `missing_sequences` reported instead of silently skipping revisions
    (LIONG-005:115-116, LIONG-006:135).
    """
    if actor_role != PUBLISHER_ROLE:
        raise AuthorizationError(
            f"role {actor_role!r} cannot reconcile and activate events; {PUBLISHER_ROLE!r} required"
        )

    valid_candidates: list[tuple[int, str, Mapping[str, Any]]] = []
    activated: list[dict[str, Any]] = []
    duplicates: list[str] = []
    parked: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for idx, ev in enumerate(events):
        if not isinstance(ev, Mapping):
            rejected.append({"event_id": f"<index:{idx}>", "sequence": None, "reason": "event must be a mapping"})
            continue
        raw_eid = ev.get("event_id")
        raw_seq = ev.get("sequence")
        if not isinstance(raw_eid, str) or not raw_eid.strip():
            rejected.append({"event_id": repr(raw_eid), "sequence": raw_seq, "reason": "missing non-empty event_id"})
            continue
        if type(raw_seq) is not int or raw_seq < 1:
            rejected.append(
                {"event_id": raw_eid, "sequence": raw_seq, "reason": f"sequence must be int >= 1, got {raw_seq!r}"}
            )
            continue
        if not isinstance(ev.get("graph"), Mapping):
            rejected.append({"event_id": raw_eid, "sequence": raw_seq, "reason": "missing mapping field 'graph'"})
            continue
        try:
            _parse_iso(ev.get("now"))
        except PublicationControlError as exc:
            rejected.append({"event_id": raw_eid, "sequence": raw_seq, "reason": str(exc)})
            continue
        decision = ev.get("engineering_decision")
        if decision not in ALLOWED_ENGINEERING_DECISIONS:
            rejected.append(
                {
                    "event_id": raw_eid,
                    "sequence": raw_seq,
                    "reason": f"explicit engineering_decision required in {sorted(ALLOWED_ENGINEERING_DECISIONS)}",
                }
            )
            continue
        valid_candidates.append((raw_seq, raw_eid.strip(), ev))

    valid_candidates.sort(key=lambda item: (item[0], item[1]))
    parked_sequences: set[int] = set()

    for seq, event_id, ev in valid_candidates:
        expected_next = ledger.last_source_sequence + 1
        if seq > expected_next:
            parked_sequences.add(seq)
            parked.append(
                {
                    "event_id": event_id,
                    "sequence": seq,
                    "reason": f"waiting for missing predecessor sequence(s) before {seq} (expected {expected_next})",
                }
            )
            continue

        expected_base = (
            ev["expected_base_publication_id"]
            if "expected_base_publication_id" in ev
            else ledger.active_publication_id
        )
        try:
            res = ledger.activate_revision(
                ev["graph"],
                event_id=event_id,
                sequence=seq,
                expected_base_publication_id=expected_base,
                actor_role=actor_role,
                engineering_decision=ev["engineering_decision"],
                now=str(ev["now"]),
                approval_ref=ev.get("approval_ref"),
                moc_ref=ev.get("moc_ref"),
                effective_from=ev.get("effective_from"),
                instrumentation_register=ev.get("instrumentation_register"),
            )
            if res["outcome"] == "duplicate_ignored":
                duplicates.append(event_id)
            else:
                activated.append(res)
        except (gp.PublishError, PublicationControlError) as exc:
            rejected.append({"event_id": event_id, "sequence": seq, "reason": str(exc)})

    missing_sequences: list[int] = []
    if parked_sequences:
        first_expected = ledger.last_source_sequence + 1
        missing_sequences = sorted(
            s for s in range(first_expected, max(parked_sequences)) if s not in parked_sequences
        )

    return {
        "active_publication_id": ledger.active_publication_id,
        "active_snapshot_id": ledger.active_snapshot_id,
        "last_source_sequence": ledger.last_source_sequence,
        "publication_sequence": ledger.publication_sequence,
        "activated": activated,
        "duplicates_ignored": duplicates,
        "parked": parked,
        "missing_sequences": missing_sequences,
        "rejected": rejected,
    }


def ingest_canonical_world(
    ledger: PublicationLedger,
    world_path: Path,
    *,
    revision: str,
    event_id: str,
    sequence: int,
    expected_base_publication_id: str | None,
    actor_role: str = PUBLISHER_ROLE,
    engineering_decision: str = "not_applicable",
    approval_ref: str | None = None,
    moc_ref: str | None = None,
    source_revision: str | None = None,
    now: str | None = None,
    effective_from: str | None = None,
) -> dict[str, Any]:
    """Load a YAML/JSON canonical world, materialize `revision`, and activate it on `ledger`."""
    world_doc = load_canonical_world(world_path)
    graph = canonical_world_to_graph(world_doc, revision=revision, source_revision=source_revision)
    ts = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    return ledger.activate_revision(
        graph,
        event_id=event_id,
        sequence=sequence,
        expected_base_publication_id=expected_base_publication_id,
        actor_role=actor_role,
        engineering_decision=engineering_decision,
        approval_ref=approval_ref,
        moc_ref=moc_ref,
        now=ts,
        effective_from=effective_from,
    )
