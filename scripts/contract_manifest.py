#!/usr/bin/env python3
"""Build and verify the structured-DEXPI contract release manifest.

`schemas/structured-dexpi-release-manifest.json` pins exact SHA-256 digests of the
structured DEXPI 2.0.1 contract files that downstream consumers may pin against.
Flat-drawing PDF/CAD extraction is explicitly out of scope for this contract release.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
MANIFEST_SCHEMA = ROOT / "schemas" / "structured-dexpi-contract-manifest.schema.json"
MANIFEST_PATH = ROOT / "schemas" / "structured-dexpi-release-manifest.json"
CONTRACT_RELEASE = "structured-dexpi-v1.0.0"
DEXPI_VERSION = "2.0.1"

PINNED_ARTIFACTS: tuple[tuple[str, str, str], ...] = (
    (
        "Canonical Engineering World Schema",
        "schemas/canonical-world.schema.json",
        "Structured DEXPI equipment, functional position, connector, and revision JSON Schema",
    ),
    (
        "Transactional Outbox DDL",
        "schemas/outbox.sql",
        "Structured revision publication outbox table contract",
    ),
    (
        "DEXPI 2.0.1 Standard Pin Manifest",
        "standards/dexpi/2.0.1/MANIFEST.json",
        "Pinned DEXPI 2.0.1 XSD and Core/Plant model checksums and attribution notice",
    ),
    (
        "Logical Data and Publication Contracts",
        "docs/LIONG-005-data-contracts.md",
        "Engineering publication, review receipt, and directed topology boundary specification",
    ),
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_manifest(root: Path = ROOT) -> dict[str, Any]:
    artifacts = []
    for name, rel_path, role in PINNED_ARTIFACTS:
        target = root / rel_path
        if not target.is_file():
            raise FileNotFoundError(f"Missing contract artifact: {rel_path}")
        artifacts.append(
            {
                "name": name,
                "path": rel_path,
                "role": role,
                "sha256": _sha256(target),
            }
        )
    return {
        "schema_version": "1.0.0",
        "contract_release": CONTRACT_RELEASE,
        "dexpi_standard_version": DEXPI_VERSION,
        "scope": "structured_dexpi_only",
        "flat_drawing_extraction_included": False,
        "artifacts": artifacts,
    }


def errors(root: Path = ROOT, manifest_path: Path | None = None) -> list[str]:
    target = manifest_path or (root / "schemas" / "structured-dexpi-release-manifest.json")
    schema_file = root / "schemas" / "structured-dexpi-contract-manifest.schema.json"
    problems: list[str] = []
    if not schema_file.is_file():
        return [f"missing schema: {schema_file.relative_to(root)}"]
    if not target.is_file():
        return [f"missing manifest: {target}"]
    try:
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
        data = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [f"invalid JSON: {exc}"]

    validator = Draft202012Validator(schema)
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.path)):
        problems.append(f"schema: {err.message}")
    if problems:
        return problems

    expected_paths = {rel for _, rel, _ in PINNED_ARTIFACTS}
    found_paths = {entry["path"] for entry in data["artifacts"]}
    for missing in sorted(expected_paths - found_paths):
        problems.append(f"{missing}: required contract artifact missing from manifest")
    for extra in sorted(found_paths - expected_paths):
        problems.append(f"{extra}: unexpected artifact listed in manifest")

    for entry in data["artifacts"]:
        rel = entry["path"]
        artifact_file = root / rel
        if not artifact_file.is_file():
            problems.append(f"{rel}: file does not exist")
            continue
        actual = _sha256(artifact_file)
        if actual != entry["sha256"]:
            problems.append(
                f"{rel}: SHA-256 {actual} does not match manifest {entry['sha256']}"
            )
    return problems


def main(argv: list[str]) -> int:
    if argv == ["write"]:
        payload = build_manifest()
        MANIFEST_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {MANIFEST_PATH.relative_to(ROOT)} ({len(payload['artifacts'])} artifacts)")
        return 0
    if argv == ["check"]:
        problems = errors()
        for problem in problems:
            print(problem, file=sys.stderr)
        if problems:
            return 1
        print(
            f"Structured DEXPI contract manifest matches ({CONTRACT_RELEASE}, "
            f"{len(PINNED_ARTIFACTS)} artifacts)."
        )
        return 0
    print("usage: contract_manifest.py [check|write]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
