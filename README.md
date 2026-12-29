# BioCypher KG reproducibility checks

Use BioCypher for preflight and graph generation. Use this small Python CLI to verify a download manifest, keep a separate input copy if needed, and compare two completed Neo4j CSV exports. The original verification commands use only the Python 3.10 standard library. The separate [cache workflow](CACHE.md) uses the KG virtual environment to prepare and freeze mappings and ontologies. Only its explicit `fetch` and `build` actions request downloads and start a measured build, respectively.

## First run on the build host

These examples use Bash. Set the paths to the existing full input directory and the separate working directory. Keep both paths outside this repository. If the terminal already has INPUT and WORK exported, skip the two export lines.

```bash
export INPUT=/path/to/input/hsa
export WORK=/path/to/biocypher-kg-work
python3 -m unittest discover
python3 -m kg_repro audit
```

The default manifest is `$WORK/manifests/download_manifest.json`, the previously saved copy. To use a different manifest, pass `--manifest /path/to/download_manifest.json`. The audit checks paths, file sizes and SHA-256 field syntax. It also reports the total size of the listed files in bytes. Check free space on the destination before copying large files.

### Verify file contents

To read the files without making a dataset copy, run

```bash
python3 -m kg_repro verify
```

The command prints its own report directory under `$WORK/reports/`. Each run gets a new directory. Use a persistent terminal for long jobs. If you prefer to save a private copy in the same pass, use the snapshot option below instead.

| Result | Meaning |
| --- | --- |
| `matched` | File content matched a SHA-256 already present in the manifest. |
| `baseline_only` | A new digest was recorded without a previous checksum for comparison. Review these paths in `sources.json`. |
| `files_with_issues` | Files that failed a check. See `issues.json` for paths and reasons. |
| `empty_sources` | Sources with no listed files. Check whether the selected adapters use them. |
| `ok` | The requested checks completed without errors. A new baseline can still require review. |

The historical human manifest has six dbSNP entries without checksums. Their new hashes can detect future changes. They cannot establish the original download version. Check dbSNP assembly, variant scope and cache provenance separately. A source release and a database built from a later URL can differ.

### Optional snapshot

Choose a new destination for each attempt. Arrange for writers to be idle during capture. A sequential copy cannot provide a storage-level point-in-time snapshot.

```bash
SNAP="$WORK/snapshots/hsa-01"
python3 -m kg_repro verify --snapshot "$SNAP"
```

This copies only manifest-listed files with their relative paths. It refuses an existing destination, writes files with owner-read permissions and leaves a `.incomplete` marker on failure. If a run fails or is interrupted, keep its evidence and start with a new path. Only use a successful run with an `inventory.json` file. Use the path printed by **that** verify run to check the copied bytes.

```bash
VERIFY_REPORT=/path/to/the/verify-report
python3 -m kg_repro check "$VERIFY_REPORT/inventory.json" --input "$SNAP"
```

Check compares the entire directory with the saved inventory. Extra, missing or altered files fail. Pass the saved download manifest separately to the build with `--manifest "$VERIFY_REPORT/download_manifest.json"` if BioCypher needs it. Do not put reports inside the checked directory.

## Before the two builds

1. Use the same Git commit, environment, resolved configurations, adapter selection, dbSNP variant and worker count. Record them with the two output paths. Run the upstream path check again against the snapshot. Resolve missing derived files and paths outside the snapshot before building.
2. The download manifest can include helper files and omit runtime inputs. Preserve auxiliary mappings for all species used by orthology, the dbSNP database and metadata, transformed files, and the ontology cache. Check that each required dataset exists. The inventory command below can record the full contents of an already prepared cache directory. Repeat it for each independent input directory. It rejects symlinks.
3. Use separate copies of the same caches and a fresh output directory per run. Prevent refreshes and external lookups through the build environment. For the human build, the optional [cache workflow](CACHE.md) isolates the network and binds the frozen data read-only during each build. Recheck the input copy and cache inventories before and after each build. Investigate any drift or missing adapters before accepting the result.

```bash
python3 -m kg_repro inventory --input /path/to/prepared/cache
python3 -m kg_repro check /path/to/report/inventory.json --input /path/to/cache/copy
```

## Compare two completed builds

For human builds at BioCypher KG commit `f1821d2` with all 146 adapters selected, use

```bash
python3 -m kg_repro compare "$WORK/builds/A" "$WORK/builds/B" --expected-adapters 146
```

Each directory should contain its own `graph_info.json` with `adapter_counts` and its own output CSVs. Choose the expected adapter count for the actual configuration. Comparisons require completed, uncapped exports containing nodes and edges.

- Relative paths identify the dataset and output type. The comparator parses quoted pipe-delimited `nodes_*.csv` and `edges_*.csv`. It checks every field including evidence, endpoint types, direction and IDs. It preserves duplicate rows. Column order, row order and CSV quoting differences are ignored. Values inside a cell, including arrays and dates, are compared exactly.
- Byte-identical files are counted once. Differing files use sorted SHA-256 row digests. Large sorts use temporary workspace space, one file at a time. Allow about 64 bytes per row of the largest differing file for the sort.
- `files.json` records per-file status, row counts and hashes. `summary.json` lists changed adapter counts, source version, URL, date or checksum differences, and discrepancies between CSV counts, adapter counts and graph totals. Import timestamps are ignored.
- Matching exports establish agreement for these artifacts. Inspect shared omissions, skipped records, cache refreshes and adapter warnings in the build logs separately. A comparison cannot prove both builds used identical inputs.

## Status and privacy

Exit code 0 means the requested check passed, 1 means mismatches were recorded, and 2 indicates invalid input or a run that could not complete. Review the summary, especially new baseline hashes and empty sources. Keep reports, input copies, data and logs on the build host. The tools require no GitHub credentials once cloned.
