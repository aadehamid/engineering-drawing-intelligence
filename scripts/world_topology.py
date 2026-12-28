#!/usr/bin/env python3
"""Read which tank feeds which terminal from a pinned bundle of a synthetic world.

A synthetic world can publish a bundle: one folder with a manifest that names every file and its
SHA-256. This script checks the bundle against the digest in fixtures/world-bundle/lock.json and
reads its topology slice: tanks, terminals, transfer lines, pumps, control volumes and customers
on a spur line. It holds no name of a company, a tank or a line. All of that comes from the bundle.

A line runs one way, from its source to its destination. Two terminals that share a tank are not
connected to each other. The slice has to agree with itself, or nothing is read: a pump, a control
volume or a customer that names a line which is not there means that a line was lost.

world_bundle_consumer.py is a verbatim copy of the file that the publisher gives to its readers.
Do not edit it: take a new copy with a new bundle.

Usage: world_topology.py FOLDER [--sha256 DIGEST] [--check-only]
The digest comes from the lockfile. Pass one only to try a new bundle before it is pinned.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

import world_bundle_consumer as consumer
from liong_facts import ROOT, Edge

LOCKFILE = ROOT / "fixtures" / "world-bundle" / "lock.json"
LOCK_VERSION = "world-bundle-lock/1"
LOCK_KEYS = {"schema_version", "bundle_version", "expected_manifest_sha256", "consumer_sha256", "note"}
SLICE = "projections/edi_topology/topology.json"
PARTS = ("tanks", "terminals", "transfer_lines", "pumps", "control_volumes", "spur_customers")
FLOW = "FLOW"


def pinned_digest(lockfile: Path = LOCKFILE) -> str:
    """Return the manifest digest of the bundle that this repository has accepted."""
    lock = consumer.read_json(lockfile.read_bytes())
    if not isinstance(lock, dict) or set(lock) != LOCK_KEYS or lock["schema_version"] != LOCK_VERSION:
        raise consumer.BundleRefused(f"the lockfile is no {LOCK_VERSION}")
    if hashlib.sha256(Path(consumer.__file__).read_bytes()).hexdigest() != lock["consumer_sha256"]:
        raise consumer.BundleRefused("world_bundle_consumer.py is not the copy that the lockfile names")
    if lock["expected_manifest_sha256"] is None:
        raise consumer.BundleRefused(f"no bundle is pinned: {lock['note']}")
    return lock["expected_manifest_sha256"]


def _named(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _among(value: Any, names: Collection[str]) -> bool:
    return isinstance(value, str) and value in names


def topology_problems(held: Any) -> list[str]:
    """Say where a topology slice is incomplete or disagrees with itself. An empty list means it is sound."""
    if not isinstance(held, dict) or any(not isinstance(held.get(part), list) for part in PARTS):
        return [f"the slice has to hold the lists {', '.join(PARTS)}"]
    if any(not isinstance(row, dict) for part in PARTS for row in held[part]):
        return ["a row of the slice is no object"]
    problems = []
    seen: set[str] = set()
    for part in ("tanks", "terminals", "transfer_lines", "pumps", "control_volumes"):
        for row in held[part]:
            if not _named(row.get("id")):
                problems.append(f"{part}: a row has no id")
            elif row["id"] in seen:
                problems.append(f"{part}: {row['id']} is there twice")
            else:
                seen.add(row["id"])
    if problems:
        return problems
    tanks, terminals = ({row["id"] for row in held[part]} for part in ("tanks", "terminals"))
    lines = {row["id"]: row for row in held["transfer_lines"]}
    # A pump sits on a line and a control volume lies around a tank. Neither is a place.
    inner = {row["id"] for part in ("pumps", "control_volumes") for row in held[part]}
    for name, line in lines.items():
        if not _named(line.get("source")) or not _named(line.get("destination")):
            problems.append(f"{name}: a line needs a source and a destination")
        elif line["source"] == line["destination"]:
            problems.append(f"{name}: the line ends where it starts")
        elif lines.keys() & {line["source"], line["destination"]}:
            problems.append(f"{name}: a line cannot start or end at a line")
        elif inner & {line["source"], line["destination"]}:
            problems.append(f"{name}: a line cannot start or end at a pump or a control volume")
    for pump in held["pumps"]:
        if not _among(pump.get("line_id"), lines):
            problems.append(f"{pump['id']}: its line {pump.get('line_id')} is not there")
    for volume in held["control_volumes"]:
        name, tank, listed = volume["id"], volume.get("tank_id"), volume.get("outflow_line_ids")
        if not _among(tank, tanks):
            problems.append(f"{name}: its tank {tank} is not there")
        if not isinstance(listed, list) or not all(_named(line) for line in listed):
            problems.append(f"{name}: it names no lines")
            continue
        leaving = sorted(line_id for line_id, line in lines.items() if line.get("source") == tank)
        if sorted(listed) != leaving:
            problems.append(f"{name}: it names the lines {sorted(listed)}, and {leaving} leave {tank}")
    for customer in held["spur_customers"]:
        name, line, terminal = (customer.get(key) for key in ("customer_id", "line_id", "terminal_id"))
        if not _named(name):
            problems.append("spur_customers: a row has no customer_id")
        elif name in seen:
            problems.append(f"spur_customers: {name} is the id of a part of the plant")
        if not _among(terminal, terminals):
            problems.append(f"{name}: its terminal {terminal} is not there")
        if not _among(line, lines):
            problems.append(f"{name}: its line {line} is not there")
        elif lines[line].get("destination") != terminal:
            problems.append(f"{name}: its line {line} does not end at {terminal}")
    return problems


class Topology:
    """The connections of one checked slice."""

    def __init__(self, held: Mapping[str, Any]) -> None:
        problems = topology_problems(held)
        if problems:
            raise consumer.BundleRefused(f"the topology does not agree with itself: {problems[:3]}")
        self.tanks = frozenset(row["id"] for row in held["tanks"])
        self.terminals = frozenset(row["id"] for row in held["terminals"])
        self.lines = {row["id"]: (row["source"], row["destination"]) for row in held["transfer_lines"]}
        ends = {end for pair in self.lines.values() for end in pair}
        # The slice names some ends, such as process units, on a line only. They stay visible as such.
        self.ends_not_listed = frozenset(ends - self.tanks - self.terminals)

    def flow_edges(self) -> frozenset[Edge]:
        """Return the connections as this repository's FLOW edges: source to line, and line to destination."""
        pairs = ((name, *ends) for name, ends in self.lines.items())
        return frozenset(edge for name, start, end in pairs for edge in (Edge(FLOW, start, name), Edge(FLOW, name, end)))

    def fed_by(self, start: str, closed: Collection[str] = ()) -> frozenset[str]:
        """Return every place that product from ``start`` can reach while the ``closed`` lines are shut."""
        reached: set[str] = set()
        todo = [start]
        while todo:
            here = todo.pop()
            for name, (source, destination) in self.lines.items():
                if source == here and name not in closed and destination not in reached:
                    reached.add(destination)
                    todo.append(destination)
        return frozenset(reached)


def open_topology(folder: Path, expected_manifest_sha256: str | None = None) -> Topology:
    """Check a bundle and the publisher's shared cases, and return the bundle's topology."""
    if expected_manifest_sha256 is None:
        expected_manifest_sha256 = pinned_digest()
    files = consumer.open_bundle(folder, expected_manifest_sha256).files
    missing = [name for name in (SLICE, consumer.VECTORS) if name not in files]
    if missing:
        raise consumer.BundleRefused(f"the bundle has no {missing}")
    wrong = consumer.vector_problems(consumer.read_json(files[consumer.VECTORS]))
    if wrong:
        raise consumer.BundleRefused(f"this reader answers a shared case wrongly: {wrong[:3]}")
    return Topology(consumer.read_json(files[SLICE]))


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a world bundle and print its connections.")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--sha256", help="the digest of the manifest, to try a bundle that is not pinned")
    parser.add_argument("--check-only", action="store_true", help="print only that the bundle was accepted, for a log that others may read")
    given = parser.parse_args(arguments)
    try:
        topology = open_topology(given.folder, given.sha256)
    except (consumer.BundleRefused, OSError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    if given.check_only:
        print("accepted: every file and shared case was checked, and the topology agrees with itself")
        return 0
    shown = {
        "lines": {name: list(ends) for name, ends in sorted(topology.lines.items())},
        "ends_not_listed": sorted(topology.ends_not_listed),
        "terminals_without_a_line": sorted(topology.terminals - {end for _, end in topology.lines.values()}),
    }
    print(json.dumps(shown, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
