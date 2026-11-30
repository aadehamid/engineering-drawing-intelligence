#!/usr/bin/env python3
"""Build and verify the structured-DEXPI contract release manifest.

`schemas/structured-dexpi-release-manifest.json` pins exact SHA-256 digests of the
structured DEXPI 2.0.1 contract files that downstream consumers may pin against.
Flat-drawing PDF/CAD extraction is explicitly out of scope for this contract release.

Immutability rule: once a git tag for `CONTRACT_RELEASE` is published, any edit to a
pinned artifact requires bumping `CONTRACT_RELEASE` here before regenerating the
manifest with `uv run --locked python scripts/contract_manifest.py write`.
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
        "JSON Schema for hand-authored canonical worlds: nodes, edges, and revisions from a named base",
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
        "Draft logical records, time fields, DEXPI mapping boundary, and revision processing contracts",
    ),
)

REMEDIATION_HINT = (
    "If this release tag is already published, bump CONTRACT_RELEASE in "
    "scripts/contract_manifest.py first, then run: "
    "uv run --locked python scripts/contract_manifest.py write"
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
    target = manifest_path or (
        MANIFEST_PATH if root == ROOT else root / "schemas" / "structured-dexpi-release-manifest.json"
    )
    schema_file = (
        MANIFEST_SCHEMA
        if root == ROOT
        else root / "schemas" / "structured-dexpi-contract-manifest.schema.json"
    )
    problems: list[str] = []
    if not schema_file.is_file():
        return [f"missing schema: {schema_file}"]
    if not target.is_file():
        return [f"missing manifest: {target}. {REMEDIATION_HINT}"]
    try:
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
        data = json.loads(target.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [f"unreadable JSON manifest: {exc}"]

    validator = Draft202012Validator(schema)
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.path)):
        problems.append(f"schema: {err.message}")
    if problems:
        return problems

    try:
        expected = build_manifest(root)
    except FileNotFoundError as exc:
        return [str(exc)]

    if data != expected:
        if data.get("contract_release") != expected["contract_release"]:
            problems.append(
                f"contract_release {data.get('contract_release')!r} != expected {expected['contract_release']!r}"
            )
        if data.get("dexpi_standard_version") != expected["dexpi_standard_version"]:
            problems.append(
                f"dexpi_standard_version {data.get('dexpi_standard_version')!r} != expected {expected['dexpi_standard_version']!r}"
            )
        expected_by_path = {entry["path"]: entry for entry in expected["artifacts"]}
        found_paths = [entry["path"] for entry in data["artifacts"]]
        if len(found_paths) != len(set(found_paths)):
            problems.append("duplicate artifact paths found in manifest")
        for missing in sorted(set(expected_by_path) - set(found_paths)):
            problems.append(f"{missing}: required contract artifact missing from manifest")
        for extra in sorted(set(found_paths) - set(expected_by_path)):
            problems.append(f"{extra}: unexpected artifact listed in manifest")
        for entry in data["artifacts"]:
            exp = expected_by_path.get(entry["path"])
            if exp is not None and entry != exp:
                if entry["sha256"] != exp["sha256"]:
                    problems.append(
                        f"{entry['path']}: SHA-256 {exp['sha256']} does not match manifest {entry['sha256']}"
                    )
                if entry["name"] != exp["name"] or entry["role"] != exp["role"]:
                    problems.append(f"{entry['path']}: artifact name or role differs from expected contract")
        if not problems:
            problems.append("manifest does not match generated contract manifest")
        problems.append(REMEDIATION_HINT)
    return problems


def write_manifest(root: Path = ROOT, manifest_path: Path | None = None) -> dict[str, Any]:
    target = manifest_path or (
        MANIFEST_PATH if root == ROOT else root / "schemas" / "structured-dexpi-release-manifest.json"
    )
    payload = build_manifest(root)
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def main(argv: list[str]) -> int:
    if argv == ["write"]:
        payload = write_manifest()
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
