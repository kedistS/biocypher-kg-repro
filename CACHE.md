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

Use these commands only for an unchanged configuration. If Build A lost UniProt edges, follow [the corrected full run](#run-the-corrected-full-human-build) after the replay. A new label alone keeps the original output paths.

These commands start real full-size builds. Check free storage, memory, and the shared dataset inventory before starting. Arrange for other jobs to leave the input files unchanged. If another process can change them, recheck a fresh inventory before, between and after the runs as described in the [verification guide](README.md). The build's read-only view protects against writes by the build itself. It cannot prevent other users modifying the originals.

```bash
"$KG/.venv/bin/python" -m kg_repro.cache build --label A
# Check the first log and shared input inventory before proceeding.
"$KG/.venv/bin/python" -m kg_repro.cache build --label B
```

Each label must be new. Both runs use the full human graph, common dbSNP cache at `$INPUT/dbsnp/rsids_map/common`, one worker and Neo4j CSV output without checkpoints. No graph is loaded into a database. Each run has its own configuration, mappings and processor lock files. The ontology directory and mapping files are mounted read-only. The existing adapter code can try a remote version check, but the network namespace prevents a remote refresh. Cache omissions, unexpected ontology downloads and changed mappings invalidate the run.

## 6. Validate each export

After each run, use its label and the same original shared input inventory. Run this from the helper checkout. The KG environment supplies PyYAML. Replace the inventory path below with the one printed by the initial `kg_repro inventory` command.

```bash
export BASELINE="$WORK/reports/<initial-inventory-report>/inventory.json"
"$KG/.venv/bin/python" -m kg_repro.validate --label A --baseline "$BASELINE"
```

The validator finds the matching run by its recorded output directory, checks the offline command, cache receipt and log, and rechecks the frozen and working copies. It checks adapter names, completion flags and output types against the frozen HSA configuration. Each node and edge CSV is parsed once with the Neo4j writer's delimiter and quoting rules while the validator records SHA-256. This can take time on a full graph. Files stay in place.

The command compares the saved CSV row counts with the pipeline log, `graph_info.json` and adapter counts, including totals grouped by output directory and row type. This can detect missing rows when adapters share output paths. An error in a particular CSV leaves its row count unavailable. The optional `--baseline` also rechecks all shared inputs. Without it, `input_files_matched` is null.

Reports go under `$WORK/reports/validate-<label>-*/`. Review `summary.json` first. Use `directories.json` to see each folder's contributing adapters and count differences, `files.json` for per-file counts and hashes, and `log-review.json` for error, fallback and skipped-record line numbers. Input checks have their own `input-check/` directory. Exit codes are 0 for matching integrity checks, 1 for discrepancies and 2 for a stopped validation. Inspect any errors, fallback activity and zero outputs even when the counts match. These checks do not verify every edge endpoint against the node set, establish biological correctness or prove reproducibility.

Once both runs have been validated, compare the two exports.

```bash
OUT="$WORK/caches/hsa-01/builds"
python3 -m kg_repro compare "$OUT/A" "$OUT/B" --expected-adapters 146
```

## Preserve evidence of an export discrepancy

Keep the original export in place and use a different build label for every experiment. To preserve the original human Build A with the observed shortfall of 179,135 edges, run this command from the helper checkout with `WORK` set.

```bash
python3 -m kg_repro.preserve --label A --missing-edges 179135
```

The command selects the validation report matching the job, export, graph metadata checksum and requested edge shortfall. If several match, use `--report` with the intended validation directory. It checks the file list and sizes against the report and reuses the original SHA-256 values for the whole export. It copies and rechecks the CSV files in the affected output groups, along with their Cypher files when present. It also saves the validation reports, job logs, command, graph metadata, frozen configuration, dependency files and manifests. The shared dataset and unaffected graph CSVs stay in place.

The read-only evidence directory is `$WORK/evidence/hsa-01/A`. Its `evidence.json` records the original failure and the affected adapter counts. The command checks every copied file before publishing the directory and refuses to replace it. A true `evidence_verified` and a false `validation_passed` mean the failed result was preserved. Keep the printed `manifest_sha256` with the run record. The bundle contains local logs and data and should stay on the build host.

For a later integrity check, run `sha256sum --check --quiet SHA256SUMS` from the evidence directory. The separate `export.sha256` manifest is relative to the original build directory. Checking that manifest reads the full graph. The evidence directory alone cannot restore the entire graph.

## Test the UniProt fix against the preserved human Build A

Run from the helper checkout with `KG` and `WORK` set to the same directories used for Build A.

```bash
"$KG/.venv/bin/python" -m kg_repro.replay_uniprot
```

This checks the evidence bundle, original checkout revision, frozen files and UniProt input checksum. It applies [the four-directory configuration patch](patches/hsa-uniprot-xrefs.patch) to a private copy of the full human configuration under `$WORK/replays/hsa-01/uniprot/job-*`. It runs seven selected adapters through the original entry point with one worker and networking disabled. Each run uses a new output directory. No database is loaded.

Three existing file paths stay unchanged. The four previously overwritten adapters get separate output folders for BGEE gene, Ensembl protein, catalytic activity and cofactor. The test compares the three surviving files to Build A row by row with order ignored, checks the recorded counts for all seven adapters, and checks each generated Cypher file's CSV reference. The four lost outputs can only be compared by count because Build A did not preserve those rows.

The expected result for this baseline is 74,052 retained edges plus 179,135 recovered edges, or 253,187 edges in seven CSVs. The job contains the patch, command, log and new export. A successful check also saves `files.json` and `summary.json`. This test covers the identified HSA collisions. It leaves the production checkout and Build A untouched and does not establish full-build reproducibility.

## Run the corrected full human build

Run this in the helper repository on the build host with `KG` and `WORK` set as for Build A. Use the job ID from the successful UniProt replay. Omit `--build B` to stage only.

```bash
"$KG/.venv/bin/python" -m kg_repro.candidate --replay job-44guvcgv --build B
```

The launcher verifies Build A's evidence, checkout revision, frozen files and replay record. It copies the frozen dependencies to `$WORK/caches/hsa-02`, applies the tested patch there and checks the resulting configuration against the replay. Only the human adapter configuration may differ. The launcher records the replay in `candidate.json` and refuses to replace a build. The original inputs and export stay in place.

Before starting a build it checks the shared file list and sizes against A's verified inventory. It hashes UniProt and files with modification or status changes since A started. If the original command timestamp is unavailable, it hashes every file. Keep the shared inputs, KG checkout and virtual environment unchanged during the run. Use a separate checkout for PR work.

All 146 adapters run offline with the same settings as A. The launcher prints the log path and writes the export to `$WORK/caches/hsa-02/builds/B`. After the build finishes, validate the export and rehash all shared inputs against the original inventory from section 6.

```bash
"$KG/.venv/bin/python" -m kg_repro.validate --name hsa-02 --label B --baseline "$BASELINE"
```

Build B is the first full run of the corrected configuration. Use A and the seven-adapter replay to assess the fix. To test full reproducibility, run the same candidate again with a new label such as `C`, validate it and compare B with C under `hsa-02/builds`.

## Check exactly what changed in B

After validating B against the same input inventory, run this command with `WORK` set.

```bash
python3 -m kg_repro.reconcile
```

The command compares the saved row counts and SHA-256 values for every CSV in A with the same paths in B. It separately checks all seven UniProt outputs against the replay recorded in `hsa-02/candidate.json`. Three files belong to both comparisons. Only the four new paths should account for the original shortfall. The command also compares the recorded adapter counts and verifies the evidence bundle and replay files. It uses the full exports' saved validation results, so changes on disk after validation require revalidation.

See `summary.json` and `files.json` in the new `$WORK/reports/reconcile-B-*` folder. If multiple B reports match, specify `--report` with the directory from the intended validation. A `different_sha256` result can mean row order alone changed. Add `--normalize` to recheck and sort only those differing CSVs with equal row counts. This ignores row and column order while retaining all fields and duplicate counts. Large files may take time and temporary disk space.

Exit code 0 means B agrees with the expected correction, 1 indicates differences to review, and 2 indicates an incomplete check. The command never starts a build. A and B used different configurations, so this check alone cannot establish full reproducibility.
