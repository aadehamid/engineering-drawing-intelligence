#!/usr/bin/env python3
"""Tests for the structured-DEXPI contract release manifest."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path

import contract_manifest


class TestContractManifest(unittest.TestCase):
    def test_committed_manifest_passes(self) -> None:
        self.assertEqual(contract_manifest.errors(), [])
        self.assertEqual(contract_manifest.main(["check"]), 0)

    def test_tampered_digest_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_manifest = Path(tmp) / "manifest.json"
            data = json.loads(contract_manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
            data["artifacts"][0]["sha256"] = "0" * 64
            copy_manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            errs = contract_manifest.errors(manifest_path=copy_manifest)
            self.assertTrue(any("does not match manifest" in e for e in errs), errs)
            self.assertTrue(any("contract_manifest.py write" in e for e in errs), errs)

    def test_wrong_release_or_dexpi_version_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for field, bad_val in (
                ("contract_release", "structured-dexpi-v9.9.9"),
                ("dexpi_standard_version", "3.0.0"),
            ):
                copy_manifest = Path(tmp) / f"{field}.json"
                data = json.loads(contract_manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
                data[field] = bad_val
                copy_manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
                errs = contract_manifest.errors(manifest_path=copy_manifest)
                self.assertTrue(any(field in e for e in errs), errs)

    def test_mutated_name_role_or_duplicate_entry_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Mutated name/role
            mut_path = Path(tmp) / "mut.json"
            data = json.loads(contract_manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
            data["artifacts"][0]["role"] = "tampered role"
            mut_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            errs = contract_manifest.errors(manifest_path=mut_path)
            self.assertTrue(any("name or role differs" in e for e in errs), errs)

            # Duplicate entry
            dup_path = Path(tmp) / "dup.json"
            data = json.loads(contract_manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
            data["artifacts"].append(dict(data["artifacts"][0]))
            dup_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            errs = contract_manifest.errors(manifest_path=dup_path)
            self.assertTrue(any(e.startswith("schema:") for e in errs), errs)

    def test_missing_or_extra_path_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            extra_path = Path(tmp) / "extra.json"
            data = json.loads(contract_manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
            data["artifacts"][0]["path"] = "schemas/unexpected.json"
            extra_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            errs = contract_manifest.errors(manifest_path=extra_path)
            self.assertTrue(any("missing from manifest" in e for e in errs), errs)
            self.assertTrue(any("unexpected artifact" in e for e in errs), errs)

    def test_invalid_scope_and_invalid_utf8_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_manifest = Path(tmp) / "manifest.json"
            data = json.loads(contract_manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
            data["flat_drawing_extraction_included"] = True
            copy_manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            errs = contract_manifest.errors(manifest_path=copy_manifest)
            self.assertTrue(any(e.startswith("schema:") for e in errs), errs)

            bad_bytes = Path(tmp) / "bad_utf8.json"
            bad_bytes.write_bytes(b"\xff\xfe\xfd")
            errs = contract_manifest.errors(manifest_path=bad_bytes)
            self.assertTrue(any("unreadable JSON manifest" in e for e in errs), errs)

    def test_missing_artifact_and_write_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(contract_manifest.ROOT / "schemas", tmp_root / "schemas")
            shutil.copytree(contract_manifest.ROOT / "standards", tmp_root / "standards")
            (tmp_root / "docs").mkdir()
            errs = contract_manifest.errors(root=tmp_root)
            self.assertTrue(any("Missing contract artifact" in e for e in errs), errs)

            shutil.copy2(
                contract_manifest.ROOT / "docs" / "LIONG-005-data-contracts.md",
                tmp_root / "docs" / "LIONG-005-data-contracts.md",
            )
            out_file = tmp_root / "schemas" / "structured-dexpi-release-manifest.json"
            contract_manifest.write_manifest(root=tmp_root, manifest_path=out_file)
            self.assertEqual(contract_manifest.errors(root=tmp_root, manifest_path=out_file), [])


if __name__ == "__main__":
    unittest.main()
