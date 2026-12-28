# Engineering drawing-to-graph

An open-source project to convert engineering backend records and flat piping
and instrumentation diagrams (P&IDs) into a maintained engineering knowledge graph.

Lagos Integrated Oil and Gas Company (LIONG) is the reference organization,
with a demonstration facility set in Lekki, Lagos State, Nigeria. The project
will use public and clearly labeled synthetic data, not internal LIONG records.

The structured path converts backend records into DEXPI before graph ingestion.
The flat-file path extracts engineering information from drawings, validates it,
and publishes reviewed results through the same engineering model.

## Documentation

- [Review package and reading order](docs/LIONG-000-index.md): eleven draft documents, decisions, references, and implementation gates.
- [Download the complete Markdown package](docs/releases/LIONG-review-package-v0.1.zip): individual files with a SHA-256 manifest.

The original approved baseline remains available:

- [Problem statement](PROBLEM_STATEMENT.md): the engineering problem, intended outcome, and scope.
- [Architecture](ARCHITECTURE.md): ingestion paths, source authority, graph domains, and change handling.
- [Requirements](REQUIREMENTS.md): confirmed behavior and acceptance evidence.
- [Glossary](GLOSSARY.md): project terminology.

## Project status

The scope is confirmed. The expanded version 0.1 package is a draft for review;
new technical proposals are not automatically approved. On 2026-11-26 this
repository was renamed from `aadehamid/Engineering_Drawing_to_Graph` to
`aadehamid/engineering-drawing-intelligence`. LIONG remains independent of PPC,
which is a documentation and architecture reference. PPC reconciled its baseline
on 2026-11-26 (`ADR-0040` through `ADR-0056`), replacing DuckLake, Kafka,
Jena/Fuseki, and Cloudflare D1 with Delta Lake on R2, NATS JetStream with a
transactional outbox, Git Turtle with `pyshacl` projected to Neo4j Community,
and PostgreSQL workflow state; see
[LIONG-007](docs/LIONG-007-stack-and-architecture.md#2026-11-26-ppc-baseline-update).

Across the five-repository downstream ecosystem (`enterprise-performance-model`,
`pearland-petroleum-corporation`, `industrial-context-engineering`,
`engineering-drawing-intelligence`, and `enterprise-context-engineering`),
`aadehamid/enterprise-performance-model` (`EPM`) retains semantic authority over
KPI and performance meaning with generalized downstream process ontology
`ds-business-process/1.0` (`PENDING_UPSTREAM_RELEASE`), and
`aadehamid/pearland-petroleum-corporation` (`PPC`) instantiates synthetic
Refinery A operations (registered in
[REF-PPC-001](docs/LIONG-REF-001-reference-register.md#ref-ppc-001-ppc-documentation-reference)).
`EDI` remains an enterprise-agnostic engine with no hardcoded `PPC` data or
runtime dependency on `PPC`; `PPC` serves as a downstream integration consumer.
`PPC` adopted this repository's approved `structured-dexpi-v1.0.0` contract
release (`DEC-090`, promoting its `ADR-0042` EDI adapter from
`PROVISIONAL_COMMIT_PIN` to `APPROVED_UPSTREAM_RELEASE`), verified this
repository's M2 controlled publication runtime live against Refinery A `CFG-0`,
separated Cloudflare R2 storage into an operational bucket
(`pearland-petroleum-corp`, which includes `exports/world_bundle/observable/`)
and a restricted hidden-truth bucket (`pearland-petroleum-hidden`, `ADR-0057`),
and scoped `R6` to a tagged structured-DEXPI release while deferring
flat-drawing PDF/CAD extraction (`GAP-005`) beyond `R6` (`ADR-0077` `D-17`).
LIONG's local fixtures (`R0.yaml` and `W-SP.yaml`) remain this repository's
standalone regression worlds for fast isolated testing.
`scripts/world_topology.py` reads the tank, line and terminal connections of a pinned
bundle that a synthetic world publishes. `PPC` has not released a bundle of its World
Model v2, so `fixtures/world-bundle/lock.json` pins none. Nothing else in this repository
uses the script yet. The steps to pin a bundle are in `fixtures/world-bundle/README.md`.

This repository contains the documentation package, documentation-checking
utilities, and the implemented structured-DEXPI (M1/M1b) and M2 controlled
publication pipelines (`scripts/run_slice.py`, `scripts/controlled_publication.py`,
and `schemas/structured-dexpi-release-manifest.json`). Flat-drawing P&ID
extraction, dataset admission for public drawings, component locks, and hosted
deployment remain implementation gates;
[the decision register](docs/LIONG-REG-001-decisions.md#open-questions-and-package-level-gates) holds each one's state.

Cloudflare services and Databricks Free Edition are permitted exceptions to the
open-source condition. Their use is optional and requires verified fit and separate
authorization before provisioning or spending. SQL Server, hosted on an Azure SQL
Database free-offer database, is a further exception: both synthetic vendor-style
backends run on it (DEC-027).

The [drawing extraction assessment](docs/LIONG-007-stack-and-architecture.md#modern-drawing-extraction-candidates)
covers LiteParse, LlamaParse, Firecrawl Parse, document and vision-language models
on Hugging Face, and optional SAM 3 segmentation. These are candidates, not selected
dependencies. Proprietary API assessment does not authorize uploads or paid calls;
SAM 3 also requires custom-license review. P&ID authoring remains out of scope.

## Check and rebuild the documentation package

Requires Python 3.12 and `uv`, which installs the locked dependencies in `uv.lock`,
including the CommonMark parser the checks use.

```sh
uv run python scripts/bundle_docs.py
uv run python scripts/check_docs.py
uv run python scripts/test_doc_tools.py
uv run python scripts/bundle_docs.py --check
```

Build the archive first when working from an extracted copy. The archive does
not contain another copy of itself.

These checks validate documentation and archive integrity. They do not execute
engineering acceptance scenarios or establish standards compliance.
