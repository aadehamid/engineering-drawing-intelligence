#!/usr/bin/env python3
"""Tests for the topology slice of a pinned world bundle (property WM2-PROJ-06).

Each line connects exactly the tank and the place that the publisher wrote, and a bundle that is
not byte for byte the pinned one is never read. The bundle here is made up in this file: two tanks,
three terminals and three lines. The shared cases in fixtures/world-bundle/parity_vectors.json are
the publisher's own, copied without a change.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

import world_bundle_consumer as consumer
import world_topology
from liong_facts import ROOT, Edge
from world_topology import LOCKFILE, SLICE, Topology, open_topology, pinned_digest, topology_problems

VECTORS = ROOT / "fixtures" / "world-bundle" / "parity_vectors.json"
Refused = consumer.BundleRefused
SPUR = "LINE-B"


def topology() -> dict[str, Any]:
    """Return a small slice: tank T-1 feeds the places D-1 and D-3, each over a line of its own."""
    def line(name: str, source: str, destination: str) -> dict[str, Any]:
        return {"id": name, "source": source, "destination": destination}

    return {
        "facility_id": "EXAMPLE",
        "tanks": [{"id": "T-1"}, {"id": "T-2"}],
        "terminals": [{"id": "D-1"}, {"id": "D-2"}, {"id": "D-3"}],
        "transfer_lines": [line("LINE-A", "T-1", "D-1"), line(SPUR, "T-1", "D-3"), line("LINE-C", "T-2", "UNIT-9")],
        "pumps": [{"id": "P-1", "line_id": "LINE-A"}],
        "control_volumes": [{"id": "CV-1", "tank_id": "T-1", "outflow_line_ids": ["LINE-A", SPUR]}],
        "spur_customers": [{"customer_id": "C-1", "line_id": SPUR, "terminal_id": "D-3"}],
    }


def write_bundle(folder: Path, files: dict[str, Any], **header: Any) -> str:
    """Write a complete bundle the way the publisher does, and return the digest of its manifest."""
    shutil.rmtree(folder, ignore_errors=True)
    entries = []
    for path, value in files.items():
        data = json.dumps(value).encode()
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_bytes(data)
        entries.append({"path": path, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})

    def part(name: str) -> dict[str, Any]:
        held = [path for path in files if name in path.split("/")]
        if held:
            return {"state": "INCLUDED", "files": held}
        return {"state": "NOT_ESTABLISHED", "reason": "The example has none."}

    manifest = {
        **dict.fromkeys(consumer.HEADER, "example"),
        "schema_version": consumer.MANIFEST_VERSION,
        "observable_cutoff": "2026-06-01T06:00:00.000000Z",
        "splits": ["development"],
        "slices": {name: part(name) for name in consumer.SLICES},
        "files": entries,
        **header,
    }
    data = json.dumps(manifest).encode()
    (folder / consumer.MANIFEST).write_bytes(data)
    return hashlib.sha256(data).hexdigest()


class BundleCase(unittest.TestCase):
    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name) / "bundle"
        self.files = {SLICE: topology(), consumer.VECTORS: json.loads(VECTORS.read_bytes())}

    def publish(self, **header: Any) -> str:
        return write_bundle(self.folder, self.files, **header)


class OpenTest(BundleCase):
    def test_a_sound_bundle_gives_its_lines(self) -> None:
        world = open_topology(self.folder, self.publish())
        self.assertEqual(world.lines, {"LINE-A": ("T-1", "D-1"), SPUR: ("T-1", "D-3"), "LINE-C": ("T-2", "UNIT-9")})
        self.assertEqual((world.tanks, world.terminals), ({"T-1", "T-2"}, {"D-1", "D-2", "D-3"}))

    def test_one_changed_byte_is_refused(self) -> None:
        digest = self.publish()
        path = self.folder / SLICE
        path.write_bytes(path.read_bytes().replace(b"EXAMPLE", b"EXAMPLF"))
        with self.assertRaisesRegex(Refused, "topology.json"):
            open_topology(self.folder, digest)

    def test_a_missing_file_is_refused(self) -> None:
        self.files["projections/ice_ot_l0/not_read_here.json"] = []
        digest = self.publish()
        (self.folder / "projections/ice_ot_l0/not_read_here.json").unlink()
        with self.assertRaisesRegex(Refused, "not_read_here"):
            open_topology(self.folder, digest)

    def test_an_added_file_is_refused(self) -> None:
        digest = self.publish()
        (self.folder / "added.json").write_text("{}")
        with self.assertRaisesRegex(Refused, "added.json"):
            open_topology(self.folder, digest)

    def test_a_manifest_that_is_not_the_pinned_one_is_refused(self) -> None:
        digest = self.publish()
        self.publish(world_version="another")
        with self.assertRaises(Refused):
            open_topology(self.folder, digest)

    def test_a_forbidden_word_is_refused(self) -> None:
        for word in consumer.OBSERVABLE_ONLY_FORBIDDEN_TOKENS:
            self.files[SLICE]["note"] = f"see {word} here"
            with self.subTest(word), self.assertRaises(Refused):
                open_topology(self.folder, self.publish())

    def test_the_months_that_are_kept_back_are_refused(self) -> None:
        digest = self.publish(splits=["development", consumer.HOLDOUT])
        with self.assertRaises(Refused):
            open_topology(self.folder, digest)

    def test_a_bundle_without_the_slice_or_the_cases_is_refused(self) -> None:
        for name in (SLICE, consumer.VECTORS):
            left = {path: value for path, value in self.files.items() if path != name}
            digest = write_bundle(self.folder, left)
            with self.subTest(name), self.assertRaisesRegex(Refused, Path(name).name):
                open_topology(self.folder, digest)

    def test_every_shared_case_is_answered_as_the_publisher_wrote_it(self) -> None:
        self.assertEqual(consumer.vector_problems(self.files[consumer.VECTORS]), [])

    def test_a_bundle_with_a_case_that_this_reader_fails_is_refused(self) -> None:
        for case in self.files[consumer.VECTORS]["cases"]:
            if case["kind"] == "cents":
                case["expected"] = -1
                break
        with self.assertRaisesRegex(Refused, "shared case"):
            open_topology(self.folder, self.publish())


class ConnectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.held = topology()

    def test_two_places_that_share_a_tank_are_not_connected_to_each_other(self) -> None:
        world = Topology(self.held)
        self.assertNotIn("D-3", world.fed_by("D-1"))
        self.assertEqual(world.fed_by("T-1"), {"D-1", "D-3"})
        self.assertEqual((world.fed_by("D-1"), world.fed_by("D-3")), (frozenset(), frozenset()))

    def test_shutting_one_line_leaves_the_other_place_supplied(self) -> None:
        world = Topology(self.held)
        self.assertEqual(world.fed_by("T-1", closed=["LINE-A"]), {"D-3"})
        self.assertEqual(world.fed_by("T-1", closed=[SPUR]), {"D-1"})

    def test_product_is_followed_over_several_lines_and_around_a_loop(self) -> None:
        self.held["transfer_lines"] += [{"id": "LINE-D", "source": "UNIT-9", "destination": "T-1"},
                                        {"id": "LINE-E", "source": "D-1", "destination": "T-2"}]
        self.assertEqual(Topology(self.held).fed_by("T-2"), {"UNIT-9", "T-1", "D-1", "D-3", "T-2"})

    def test_the_edges_use_the_direction_of_the_line(self) -> None:
        edges = Topology(self.held).flow_edges()
        self.assertEqual(len(edges), 2 * len(self.held["transfer_lines"]))
        self.assertLessEqual({Edge("FLOW", "T-1", SPUR), Edge("FLOW", SPUR, "D-3")}, edges)

    def test_an_end_that_no_list_names_stays_visible(self) -> None:
        self.assertEqual(Topology(self.held).ends_not_listed, {"UNIT-9"})


class LostPartTest(unittest.TestCase):
    """A slice that disagrees with itself is refused, whatever its digest says."""

    def refused(self, held: Any, words: str) -> None:
        problems = topology_problems(held)
        self.assertTrue(any(words in problem for problem in problems), (words, problems))
        with self.assertRaises(Refused):
            Topology(held)

    def test_the_slice_is_sound_before_it_is_changed(self) -> None:
        self.assertEqual(topology_problems(topology()), [])

    def test_a_lost_line_is_noticed_from_each_part_that_names_it(self) -> None:
        for part, words in (("control_volumes", "leave T-1"), ("spur_customers", f"line {SPUR} is not there")):
            held = topology()
            held["transfer_lines"] = [line for line in held["transfer_lines"] if line["id"] != SPUR]
            for other in {"control_volumes", "spur_customers"} - {part}:
                held[other] = []
            with self.subTest(part):
                self.refused(held, words)
        held = topology()
        held["transfer_lines"] = [line for line in held["transfer_lines"] if line["id"] != "LINE-A"]
        held["control_volumes"] = []
        self.refused(held, "line LINE-A is not there")

    def test_each_wrong_entry_is_named(self) -> None:
        def entry(part: str, number: int, **changes: Any) -> dict[str, Any]:
            held = copy.deepcopy(topology())
            held[part][number].update(changes)
            return held

        for words, held in (
            ("does not end at D-3", entry("transfer_lines", 1, destination="D-1")),
            ("leave T-1", entry("transfer_lines", 2, source="T-1")),
            ("ends where it starts", entry("transfer_lines", 2, destination="T-2")),
            ("start or end at a line", entry("transfer_lines", 2, destination="LINE-A")),
            ("at a pump or a control volume", entry("transfer_lines", 2, destination=topology()["pumps"][0]["id"])),
            ("at a pump or a control volume", entry("transfer_lines", 2, source=topology()["control_volumes"][0]["id"])),
            ("a row has no customer_id", entry("spur_customers", 0, customer_id=None)),
            ("a row has no customer_id", entry("spur_customers", 0, customer_id=" ")),
            ("a row has no customer_id", entry("spur_customers", 0, customer_id=[])),
            ("T-1 is the id of a part of the plant", entry("spur_customers", 0, customer_id="T-1")),
            ("a source and a destination", entry("transfer_lines", 2, destination=None)),
            ("a source and a destination", entry("transfer_lines", 2, source=" ")),
            ("LINE-A is there twice", entry("transfer_lines", 1, id="LINE-A")),
            ("T-1 is there twice", entry("terminals", 0, id="T-1")),
            ("a row has no id", entry("pumps", 0, id=None)),
            ("its line LINE-X is not there", entry("pumps", 0, line_id="LINE-X")),
            ("its tank D-1 is not there", entry("control_volumes", 0, tank_id="D-1")),
            ("it names no lines", entry("control_volumes", 0, outflow_line_ids=None)),
            ("leave T-1", entry("control_volumes", 0, outflow_line_ids=["LINE-A", SPUR, SPUR])),
            ("its terminal D-9 is not there", entry("spur_customers", 0, terminal_id="D-9")),
        ):
            with self.subTest(words):
                self.refused(held, words)

    def test_a_slice_of_another_shape_is_refused(self) -> None:
        without = topology()
        del without["pumps"]
        for held in (None, [], without, {**topology(), "tanks": {}}, {**topology(), "tanks": ["T-1"]}):
            with self.subTest(repr(held)[:40]), self.assertRaises(Refused):
                Topology(held)
        for part, name in (("pumps", "line_id"), ("control_volumes", "tank_id"), ("spur_customers", "line_id"), ("spur_customers", "terminal_id")):
            for wrong in (["T-1"], {}, None):
                held = topology()
                held[part][0][name] = wrong
                with self.subTest(part=part, name=name, wrong=wrong), self.assertRaisesRegex(Refused, "is not there"):
                    Topology(held)


class LockfileTest(unittest.TestCase):
    def lock(self, **changes: Any) -> Path:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        path = Path(holder.name) / "lock.json"
        path.write_text(json.dumps({**json.loads(LOCKFILE.read_bytes()), **changes}))
        return path

    def test_the_committed_lockfile_is_sound(self) -> None:
        lock = json.loads(LOCKFILE.read_bytes())
        if lock["expected_manifest_sha256"] is None:
            self.assertIsNone(lock["bundle_version"])
            with self.assertRaisesRegex(Refused, "no bundle is pinned"):
                pinned_digest()
        else:
            self.assertRegex(pinned_digest(), r"\A[0-9a-f]{64}\Z")

    def test_a_pinned_digest_is_returned(self) -> None:
        self.assertEqual(pinned_digest(self.lock(expected_manifest_sha256="a" * 64)), "a" * 64)

    def test_a_changed_copy_of_the_reader_is_refused(self) -> None:
        with self.assertRaisesRegex(Refused, "not the copy"):
            pinned_digest(self.lock(consumer_sha256="0" * 64))

    def test_another_format_is_refused(self) -> None:
        for changes in ({"schema_version": "world-bundle-lock/2"}, {"extra": 1}):
            with self.subTest(changes), self.assertRaisesRegex(Refused, "world-bundle-lock/1"):
                pinned_digest(self.lock(**changes))


class CommandTest(BundleCase):
    def run_command(self, *arguments: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = world_topology.main([str(self.folder), *arguments])
        return code, out.getvalue(), err.getvalue()

    def test_the_command_prints_the_connections(self) -> None:
        code, out, _ = self.run_command("--sha256", self.publish())
        shown = json.loads(out)
        self.assertEqual((code, shown["lines"][SPUR]), (0, ["T-1", "D-3"]))
        self.assertEqual((shown["ends_not_listed"], shown["terminals_without_a_line"]), (["UNIT-9"], ["D-2"]))

    def test_the_command_can_keep_the_names_to_itself(self) -> None:
        code, out, _ = self.run_command("--sha256", self.publish(), "--check-only")
        self.assertEqual((code, out), (0, "accepted: every file and shared case was checked, and the topology agrees with itself\n"))
        code, out, _ = self.run_command("--sha256", "0" * 64, "--check-only")
        self.assertEqual((code, out), (1, ""))

    def test_the_command_says_why_it_refuses(self) -> None:
        self.publish()
        code, out, err = self.run_command("--sha256", "0" * 64)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("refused:", err)


class CopiedDataTest(unittest.TestCase):
    def test_the_reader_names_nothing_of_the_publisher(self) -> None:
        text = (ROOT / "scripts" / "world_topology.py").read_text(encoding="utf-8")
        for word in ("PPC", "Pearland", "TK-", "TERM-", "LINE-"):
            self.assertNotIn(word, text)

    def test_no_bundle_is_committed(self) -> None:
        self.assertEqual({path.name for path in LOCKFILE.parent.iterdir()}, 
                         {"README.md", "lock.json", "parity_vectors.json"})


if __name__ == "__main__":
    unittest.main()
