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

    def test_tampered_digest_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_manifest = Path(tmp) / "manifest.json"
            data = json.loads(contract_manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
            data["artifacts"][0]["sha256"] = "0" * 64
            copy_manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            errs = contract_manifest.errors(manifest_path=copy_manifest)
            self.assertTrue(any("does not match manifest" in e for e in errs), errs)

    def test_invalid_scope_fails_schema_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy_manifest = Path(tmp) / "manifest.json"
            data = json.loads(contract_manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
            data["flat_drawing_extraction_included"] = True
            copy_manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            errs = contract_manifest.errors(manifest_path=copy_manifest)
            self.assertTrue(any(e.startswith("schema:") for e in errs), errs)

    def test_missing_artifact_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(contract_manifest.ROOT / "schemas", tmp_root / "schemas")
            shutil.copytree(contract_manifest.ROOT / "standards", tmp_root / "standards")
            (tmp_root / "docs").mkdir()
            # Intentionally omit docs/LIONG-005-data-contracts.md
            errs = contract_manifest.errors(root=tmp_root)
            self.assertTrue(any("does not exist" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
