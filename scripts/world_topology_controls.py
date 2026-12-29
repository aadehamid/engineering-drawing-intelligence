#!/usr/bin/env python3
"""Take one guard of the topology reader away at a time and show that a named test notices.

Each control changes one text in a copy of the files, never in the repository. The named test must
fail there by assertion and print the expected words. The change is then undone in the copy, and
the same test must pass.

Usage: world_topology_controls.py [--logs FOLDER]
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
CONSUMER, READER = "scripts/world_bundle_consumer.py", "scripts/world_topology.py"
# The test imports liong_facts.py, which imports other scripts, so the copy holds all of them.
COPIED = (*sorted(path.relative_to(ROOT).as_posix() for path in (ROOT / "scripts").glob("*.py")),
          "fixtures/world-bundle/lock.json", "fixtures/world-bundle/parity_vectors.json")


class Control(NamedTuple):
    name: str
    file: str
    old: str
    new: str
    test: str
    words: str


CONTROLS = (
    Control("changed-byte-accepted", CONSUMER,
            'if len(data) != entry["bytes"] or _sha256(data) != entry["sha256"]:', 'if len(data) != entry["bytes"]:',
            "OpenTest.test_one_changed_byte_is_refused", "BundleRefused not raised"),
    Control("missing-file-accepted", CONSUMER,
            "    _complete(root, {*entries, MANIFEST})\n",
            "    entries = {path: one for path, one in entries.items() if (root / path).is_file()}\n",
            "OpenTest.test_a_missing_file_is_refused", "BundleRefused not raised"),
    Control("added-file-accepted", CONSUMER,
            "    if found != names:\n", "    if names - found:\n",
            "OpenTest.test_an_added_file_is_refused", "BundleRefused not raised"),
    Control("forbidden-word-accepted", CONSUMER,
            '        found = [*forbidden_tokens(path.encode("utf-8")), *forbidden_tokens(data)]\n', "        found = []\n",
            "OpenTest.test_a_forbidden_word_is_refused", "BundleRefused not raised"),
    Control("kept-back-months-opened", CONSUMER,
            "split in OPEN_SPLITS or (split == HOLDOUT and evaluation is True) for split",
            "split in (*OPEN_SPLITS, HOLDOUT) for split",
            "OpenTest.test_every_shared_case_is_answered_as_the_publisher_wrote_it", "SPL-02"),
    Control("shared-cases-not-asked", READER,
            "    wrong = consumer.vector_problems(consumer.read_json(files[consumer.VECTORS]))\n", "    wrong: list[str] = []\n",
            "OpenTest.test_a_bundle_with_a_case_that_this_reader_fails_is_refused", "BundleRefused not raised"),
    Control("lost-line-not-noticed-by-its-tank", READER,
            "        if sorted(listed) != leaving:\n", "        if not set(leaving) <= set(listed):\n",
            "LostPartTest.test_a_lost_line_is_noticed_from_each_part_that_names_it", "leave T-1"),
    Control("lost-line-not-noticed-by-its-customer", READER,
            'problems.append(f"{name}: its line {line} is not there")', "pass",
            "LostPartTest.test_a_lost_line_is_noticed_from_each_part_that_names_it", "line LINE-B is not there"),
    Control("line-to-another-place", READER,
            '        elif lines[line].get("destination") != terminal:\n', "        elif False:\n",
            "LostPartTest.test_each_wrong_entry_is_named", "does not end at D-3"),
    Control("places-coupled-through-their-tank", READER,
            "                if source == here and name not in closed and destination not in reached:\n",
            "                destination = destination if source == here else source if destination == here else here\n"
            "                if destination != here and name not in closed and destination not in reached:\n",
            "ConnectionTest.test_two_places_that_share_a_tank_are_not_connected_to_each_other", "'D-3' unexpectedly found in"),
    Control("line-ending-at-a-pump", READER,
            '        elif inner & {line["source"], line["destination"]}:\n', "        elif False:\n",
            "LostPartTest.test_each_wrong_entry_is_named", "pump or a control volume"),
    Control("customer-without-a-name", READER,
            "        if not _named(name):\n", "        if isinstance(name, list):\n",
            "LostPartTest.test_each_wrong_entry_is_named", "a row has no customer_id"),
    Control("shut-line-still-carries", READER,
            "source == here and name not in closed and", "source == here and",
            "ConnectionTest.test_shutting_one_line_leaves_the_other_place_supplied", "!= {'D-3'}"),
)


def run_test(folder: Path, test: str) -> tuple[int, str]:
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([sys.executable, "scripts/test_world_topology.py", test], cwd=folder, env=environment,
                          capture_output=True, text=True, encoding="utf-8")
    return done.returncode, done.stdout + done.stderr


def run_control(control: Control, logs: Path | None = None) -> str:
    """Return what went wrong with one control, or an empty text."""
    with tempfile.TemporaryDirectory() as name:
        folder = Path(name)
        for item in COPIED:
            (folder / item).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / item, folder / item)
        path = folder / control.file
        sound = path.read_text(encoding="utf-8")
        if sound.count(control.old) != 1:
            return "the text to change is not there exactly once"
        path.write_text(sound.replace(control.old, control.new), encoding="utf-8")
        changed = run_test(folder, control.test)
        path.write_text(sound, encoding="utf-8")
        restored = run_test(folder, control.test)
    if logs is not None:
        for stage, (code, text) in (("changed", changed), ("restored", restored)):
            shown = text.replace(os.path.realpath(name), "<copy>").replace(name, "<copy>").replace(str(Path.home()), "<home>")
            head = f"control: {control.name}\nstage: {stage}\ntest: {control.test}\nexit: {code}\n"
            (logs / f"{control.name}.{stage}.log").write_text(head + shown, encoding="utf-8")
    if changed[0] != 1 or "FAILED (" not in changed[1] or "errors=" in changed[1] or control.words not in changed[1]:
        return f"the test did not notice the change (exit {changed[0]})"
    if restored[0] != 0:
        return f"the test did not pass after the change was undone (exit {restored[0]})"
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Show that each guard of the topology reader is needed.")
    parser.add_argument("--logs", type=Path, help="write the output of each run to this folder")
    logs = parser.parse_args().logs
    if logs is not None:
        logs.mkdir(parents=True, exist_ok=True)
    problems = {control.name: run_control(control, logs) for control in CONTROLS}
    for name, problem in problems.items():
        print(f"{name}: {problem or 'noticed, and passes again'}")
    print(f"{sum(not problem for problem in problems.values())} of {len(problems)} noticed")
    return int(any(problems.values()))


if __name__ == "__main__":
    raise SystemExit(main())
