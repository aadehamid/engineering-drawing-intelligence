# DEC-090: Publish a versioned structured-DEXPI contract release manifest pinned by SHA-256

Status: Decided
Date: 2026-11-30

## Context

The structured slice (`MILESTONE-001` and `MILESTONE-001b`) already validates
`schemas/canonical-world.schema.json`, `schemas/outbox.sql`, the pinned DEXPI
2.0.1 artifacts in `standards/dexpi/2.0.1/MANIFEST.json`, and the logical
publication contracts in [LIONG-005](../LIONG-005-data-contracts.md). Downstream
consumers need an explicit, machine-verifiable structured-DEXPI contract release
to pin against without waiting for flat-drawing PDF or CAD extraction.

## Decision

1. **Publish a versioned structured-DEXPI contract release manifest.**
   `schemas/structured-dexpi-release-manifest.json` (validated by
   `schemas/structured-dexpi-contract-manifest.schema.json` and
   `scripts/contract_manifest.py`) pins the four structured-DEXPI contract
   artifacts by exact SHA-256 under release `structured-dexpi-v1.0.0`.
2. **Scope this contract release strictly to the structured DEXPI path.**
   Flat-drawing PDF and CAD extraction stays out of scope for
   `structured-dexpi-v1.0.0` (`flat_drawing_extraction_included: false`).
3. **Require a version bump before mutating any published tag.** Once a release
   tag is published, editing any pinned contract file (including
   `docs/LIONG-005-data-contracts.md`) requires bumping `CONTRACT_RELEASE` in
   `scripts/contract_manifest.py` before running `contract_manifest.py write`.

## Alternatives considered

- Waiting until flat-drawing PDF/CAD extraction is complete before publishing
  any contract release: rejected because downstream consumers only need the
  structured DEXPI contract path now.
- Pinning raw Git commit SHAs without a release manifest: rejected because a
  manifest makes the exact contract surface and SHA-256 checksums explicit and
  CI-enforced.

## Owner's words

On 2026-11-29, the owner narrowed the downstream release gate to a tagged
structured-DEXPI contract release and deferred flat-drawing PDF and CAD
extraction beyond that gate. On 2026-11-30, the owner selected the recommended
next step to start the upstream contract releases in ICE, EDI, and ECE while
holding EPM for the ontology work.

The owner answered:

> Option A: Narrow EDI R6 gate to tagged structured-DEXPI release and defer GAP-005 beyond R6

## Evidence

- `schemas/structured-dexpi-contract-manifest.schema.json` and
  `schemas/structured-dexpi-release-manifest.json`.
- `scripts/contract_manifest.py` and `scripts/test_contract_manifest.py`, wired
  into `scripts/check.sh`.
- Verified DEXPI 2.0.1 pins in `standards/dexpi/2.0.1/MANIFEST.json`.
