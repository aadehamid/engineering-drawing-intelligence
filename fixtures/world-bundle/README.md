# The pinned bundle of a synthetic world

`scripts/world_topology.py` reads which tank feeds which terminal from a bundle that a synthetic world publishes. This folder holds what the script needs to trust a bundle. The bundle itself is never committed.

| File | What it holds |
|---|---|
| `lock.json` | The version and manifest digest of the accepted bundle, and the digest of `scripts/world_bundle_consumer.py` |
| `parity_vectors.json` | The publisher's shared cases with their expected answers, copied without a change |

No bundle has been released yet, so the lockfile pins none and the script opens nothing without a digest. Nothing else in this repository uses the script yet.

## Take a new bundle

1. Download the bundle to a folder outside this repository. Get the SHA-256 of its manifest from the publisher's release and never from the bundle.
2. If the publisher's `v2_bundle_consumer.py` has changed, copy it over `scripts/world_bundle_consumer.py`. Do not edit the copy.
3. Try the bundle:

   ```bash
   uv run python scripts/world_topology.py FOLDER --sha256 DIGEST
   ```

   The script refuses a bundle with a missing, an added or a changed file, a forbidden word, or months that are kept back for evaluation. It also refuses a topology that does not agree with itself, for example when a customer names a line that is not there. With `--check-only` it prints only that it accepted the bundle.
4. Read the printed lines. `ends_not_listed` names the places that only a line mentions, such as process units. A misspelled place would show up there too.
5. Write the version, both digests and a note into `lock.json`, and copy the bundle's `conformance/parity_vectors.json` here.
6. Run `scripts/check.sh`.
