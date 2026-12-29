# Freezing human KG mappings and ontologies

Run these commands from the separate reproducibility checkout on the build host. This workflow targets the full HSA configuration in BioCypher KG at `f1821d2`. It runs that checkout's existing adapters and entry point. It does not edit the source checkout or change permissions on the shared dataset.

## 1. Freeze the auxiliary mappings

Use the KG environment created with `uv sync --locked` for the cache commands. Replace the paths with the matching server locations.

```bash
export KG=/path/to/biocypher-kg
export INPUT=/path/to/input/hsa
export WORK=/path/to/biocypher-kg-work
"$KG/.venv/bin/python" -m kg_repro.cache freeze-aux
```

This copies the auxiliary files from `$KG/aux_files` into `$WORK/caches/hsa-01/inputs/aux_files`. It also stages the configuration and dependency files. It skips dbSNP, SQLite databases and runtime locks. The shared datasets stay in place. There are no adapter calls, ontology downloads or graph builds in this step.

The command checks the required mapping files and processor metadata, compares the copied files with the source using SHA-256 and makes the copies read-only. It records the hashes in `$WORK/caches/hsa-01/auxiliary.json`. Repeating the command verifies the same copy. A later change to the original mappings does not replace that copy. Use a new `--name` to start a different baseline.

The `deferred` list identifies files to be finalized during the offline freeze. The GO mapping depends on the selected GO ontology. A missing CATlas cCRE label map can be generated from the local catalog if `catlas_master_available` is true. If false, locate the catalog or an existing map before the final freeze. A successful auxiliary check covers only the files listed under `sha256`.

## 2. Stage the ontology cache

```bash
"$KG/.venv/bin/python" -m kg_repro.cache prepare
```

Preparation checks the frozen auxiliary files and copies available ontology pairs from `$KG/ontology_dataset_cache`. The printed status includes missing files and a Linux isolation check. This step downloads nothing and starts no graph build.

An existing directory can supply additional pairs. Use a trusted cache containing the adapter's OWL files and matching metadata, for example `go.owl` and `go_meta.json`.

```bash
"$KG/.venv/bin/python" -m kg_repro.cache prepare --ontology-dir /path/to/another/ontology_dataset_cache
"$KG/.venv/bin/python" -m kg_repro.cache status
```

Repeated preparation fills missing pairs only. Existing staged files stay unchanged. For a separate baseline, pass a new `--name` to every command. Run one command at a time for a given name.

## 3. Resolve missing inputs

The pinned configuration uses 11 distinct ontologies across 31 adapter entries. An empty cache requires an initial source for these files. Prefer importing a complete existing cache. Only if downloading the missing ontologies once is intended, run

```bash
"$KG/.venv/bin/python" -m kg_repro.cache fetch
```

This is the only online adapter preparation step. It calls the configured adapter in a separate process for each missing ontology. It validates file and metadata pairs and skips complete pairs. Keep download logs local. If any source fails, inspect the indicated log, supply the missing pair, then run status again. No measured build calls fetch.

- Resolve missing mapping files in the staged auxiliary directory. The CATlas cCRE label map can be generated offline during freeze if `$INPUT/catlasv1/cCRE_hg38.tsv.gz` exists. If both are absent, supply the existing derived map or arrange the master file separately.
- The offline steps require usable Linux bubblewrap (`bwrap`) network and mount namespaces on the build host. If `offline_support` is not `ready`, stop and review that message. The tool never switches silently to an online build.
- An OWL file with unresolved imports may fail an offline probe. Keep the error and resolve its local dependencies before using that baseline.

## 4. Freeze and verify

```bash
"$KG/.venv/bin/python" -m kg_repro.cache freeze
"$KG/.venv/bin/python" -m kg_repro.cache status
```

Freeze loads each ontology once through its real adapter in a network-isolated probe. It requires log evidence of cached loads. It rebuilds the GO namespace mapping from the cached graph and checks its metadata signature. After successful validation it records SHA-256 digests in `frozen.json` and makes the baseline read-only. Status checks those digests again. Freeze starts no measured graph build.

## 5. Later, run two separate builds

These commands start real full-size builds. Check free storage, memory, and the shared dataset inventory before starting. Arrange for other jobs to leave the input files unchanged. If another process can change them, recheck a fresh inventory before, between and after the runs as described in the [verification guide](README.md). The build's read-only view protects against writes by the build itself. It cannot prevent other users modifying the originals.

```bash
"$KG/.venv/bin/python" -m kg_repro.cache build --label A
# Check the first log and shared input inventory before proceeding.
"$KG/.venv/bin/python" -m kg_repro.cache build --label B
```

Each label must be new. Both runs use the full human graph, common dbSNP cache at `$INPUT/dbsnp/rsids_map/common`, one worker and Neo4j CSV output without checkpoints. No graph is loaded into a database. Each run has its own configuration, mappings and processor lock files. The ontology directory and mapping files are mounted read-only. The existing adapter code can try a remote version check, but the network namespace prevents a remote refresh. Cache omissions, unexpected ontology downloads and changed mappings invalidate the run.

Look in `$WORK/caches/hsa-01/runs` for each run's command and log. Only use a run with a successful `cache-check.json`. Check for skipped records and other application warnings. When both are ready, compare the exports.

```bash
OUT="$WORK/caches/hsa-01/builds"
python3 -m kg_repro compare "$OUT/A" "$OUT/B" --expected-adapters 146
```
