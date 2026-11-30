# DEC-090: Publish a versioned structured-DEXPI contract release manifest pinned by SHA-256

Status: Decided
Date: 2026-11-30

## Context

The structured slice (`MILESTONE-001` and `MILESTONE-001b`) already validates
`schemas/canonical-world.schema.json`, `schemas/outbox.sql`, the pinned DEXPI
2.0.1 artifacts in `standards/dexpi/2.0.1/MANIFEST.json`, and the draft logical
contracts in [LIONG-005](../LIONG-005-data-contracts.md). Downstream consumers
need an explicit, machine-verifiable structured-DEXPI contract release to pin
against without waiting for flat-drawing PDF or CAD extraction.

## Decision

1. **Publish a versioned structured-DEXPI contract release manifest.**
   `schemas/structured-dexpi-release-manifest.json` (validated by
   `schemas/structured-dexpi-contract-manifest.schema.json` and
   `scripts/contract_manifest.py`) pins the four structured-DEXPI contract
   artifacts by exact SHA-256 under release `structured-dexpi-v1.0.0`. This
   manifest-verification practice is captured in section 7 of
   [the delivery playbook](../delivery-playbook.md).
2. **Scope this contract release strictly to the structured DEXPI path.**
   Flat-drawing PDF and CAD extraction stays out of scope for
   `structured-dexpi-v1.0.0` (`flat_drawing_extraction_included: false`).
3. **Bump `CONTRACT_RELEASE` before mutating any published tag.** As a release
   discipline convention (not read from git tags by `contract_manifest.py`),
   editing any pinned contract file after a release tag is published requires
   bumping `CONTRACT_RELEASE` in `scripts/contract_manifest.py` before running
   `contract_manifest.py write`.
4. **Publish the initial annotated git release tag `structured-dexpi-v1.0.0`.**
   Once this record is promoted to `Decided` on `main`, cut and push the
   annotated git tag `structured-dexpi-v1.0.0` pointing at `main` so downstream
   consumers can pin an approved structured-DEXPI release.

## Alternatives considered

- Waiting until flat-drawing PDF/CAD extraction is complete before publishing
  any contract release: rejected because downstream consumers only need the
  structured DEXPI contract path now.
- Pinning raw Git commit SHAs without a release manifest: rejected because a
  manifest makes the exact contract surface and SHA-256 checksums explicit and
  CI-enforced.

## Owner's words

For downstream scope context, the owner previously wrote in the consuming
repository on 2026-11-29:

"Option A: Narrow EDI R6 gate to tagged structured-DEXPI release and defer GAP-005 beyond R6"

On 2026-11-30, after PR #60 merged the four-file SHA-256 manifest mechanism and
Proposed DEC-090, the agent asked in the session:

1. EDI (DEC-090): "Do you approve DEC-090 (four-file SHA-256 structured-DEXPI
   contract release manifest with flat-drawing extraction out of scope) so I can
   flip DEC-090 from Proposed to Decided and cut the structured-dexpi-v1.0.0 git
   release tag?"

The owner answered:

> approved

## Evidence

- `schemas/structured-dexpi-contract-manifest.schema.json` and
  `schemas/structured-dexpi-release-manifest.json`.
- `scripts/contract_manifest.py` and `scripts/test_contract_manifest.py`, wired
  into `scripts/check.sh`.
- Verified DEXPI 2.0.1 pins in `standards/dexpi/2.0.1/MANIFEST.json`.
