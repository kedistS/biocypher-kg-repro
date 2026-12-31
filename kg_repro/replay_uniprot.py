"""Test the HSA UniProt output paths against Build A, in a new offline job."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from . import cache, compare, inputs, validate

PATCH = Path(__file__).resolve().parent.parent / "patches/hsa-uniprot-xrefs.patch"
DATA = "uniprot/uniprot_sprot_human.dat.gz"
PREFIX = "uniprot/has_xref"
# Adapter -> (extra folder, target type). Retain the three paths present in A.
TARGETS = {
    "uniprot_dbxref_bgee_gene": ("bgee_gene", "gene"),
    "uniprot_dbxref_ensembl_gene": ("", "gene"),
    "uniprot_dbxref_ensembl_protein": ("ensembl_protein", "protein"),
    "uniprot_dbxref_string_protein": ("", "protein"),
    "uniprot_has_xref_catalytic_activity": ("catalytic_activity", "small_molecule"),
    "uniprot_has_xref_cofactor": ("cofactor", "small_molecule"),
    "uniprot_has_xref_binding_site_ligand": ("", "small_molecule"),
}


def read(path):
    return json.loads(path.read_text())


def verify_evidence(evidence):
    manifest = evidence / "SHA256SUMS"
    expected = {}
    for line in manifest.read_text().splitlines():
        digest, rel = line.split("  ", 1)
        expected[rel] = digest
    observed = cache.inventory(evidence)
    if (
        observed.pop("SHA256SUMS") != inputs.read_stable(manifest)
        or observed != expected
    ):
        raise ValueError("The preserved evidence no longer matches SHA256SUMS")
    return inputs.read_stable(manifest)


def apply_candidate(job):
    # Only operate on a new job's private configuration.
    original = validate.plan(job)
    for name, (subdir, _) in TARGETS.items():
        block = original[name]
        if (
            block["outdir"] != PREFIX
            or block["nodes"]
            or not block["edges"]
            or block["adapter"]["args"]["filepath"] != DATA
        ):
            raise ValueError(f"Unexpected Build A configuration for {name}")
        if subdir:
            block["outdir"] = f"{PREFIX}/{subdir}"
    shutil.copyfile(PATCH, job / PATCH.name)
    subprocess.run(
        ["git", "apply", "--include=" + cache.CFG, PATCH.name], cwd=job, check=True
    )
    if validate.plan(job) != original:
        raise ValueError("Candidate must change exactly four output directories")


def command(kg, shared, base, job):
    args = (
        cache.offline_prefix(job, base)
        + cache.readonly_mappings(job)
        + [
            "--ro-bind",
            str(shared),
            str(shared),
            "--",
            str(kg / ".venv/bin/python"),
            "-Bu",
            str(kg / "create_knowledge_graph.py"),
            "--species",
            "hsa",
            "--dataset",
            "full",
            "--input-dir",
            str(shared),
            "--writer-type",
            "neo4j",
            "--max-workers",
            "1",
            "--no-checkpoint",
            "--no-generate-data-source-schemas",
        ]
    )
    for name in TARGETS:
        args.extend(["--include-adapters", name])
    return args + ["--output-dir", str(job / "export")]


def audit(job, evidence):
    export = job / "export"
    graph = read(export / "graph_info.json")
    prior = read(evidence / "export/graph_info.json")["adapter_counts"]
    expected = {k: prior[k] for k in TARGETS}
    if graph["adapter_counts"] != expected or graph["node_count"] != 0:
        raise ValueError(
            "The replay's adapter selection, completion or totals differ from A"
        )
    paths = compare.files(export)
    if len(paths) != len(TARGETS):
        raise ValueError(f"Expected seven distinct CSV files, found {len(paths)}")
    rows = {}
    retained = recovered = 0
    for name, (subdir, target) in TARGETS.items():
        rel = (
            Path(PREFIX) / subdir / f"edges_protein_has_xref_{target}.csv"
        ).as_posix()
        csv_path = paths[rel]
        count, digest = validate.scan(csv_path, "edge")
        if (
            not count
            or expected[name]["complete"] is not True
            or count != expected[name]["edges"]
        ):
            raise ValueError(f"Unexpected CSV row count or incomplete adapter: {name}")
        if f"'file:///{rel}'" not in csv_path.with_suffix(".cypher").read_text():
            raise ValueError(f"Import script does not reference {rel}")
        if subdir:
            recovered += count
        else:
            old = evidence / "export" / rel
            if inputs.read_stable(old) != digest and (
                compare.normalized(old, "edge", job)
                != compare.normalized(csv_path, "edge", job)
            ):
                raise ValueError(f"The surviving Build A rows changed: {rel}")
            retained += count
        rows[name] = {"csv": rel, "rows": count, "sha256": digest}
    if (
        graph["edge_count"] != retained + recovered
        or recovered != read(evidence / "evidence.json")["missing_edges"]
    ):
        raise ValueError(
            "The seven CSVs do not reconcile with the original edge shortfall"
        )
    cache.save(job / "files.json", rows)
    return {
        "ok": True,
        "adapters": len(rows),
        "csv_files": len(paths),
        "retained_edges": retained,
        "recovered_edges": recovered,
        "total_edges": retained + recovered,
    }


def replay(kg, work):
    root = work / "caches/hsa-01"
    base = root / "inputs"
    evidence = work / "evidence/hsa-01/A"
    manifest = verify_evidence(evidence)
    origin = read(evidence / "baseline/origin.json")
    if origin["kg"] != str(kg) or cache.revision(kg) != origin["commit"]:
        raise ValueError("Use the original clean Build A checkout")
    if read(evidence / "baseline/frozen.json") != read(root / "frozen.json"):
        raise ValueError("The HSA baseline changed")
    cache.check_frozen(root)
    shared = Path(origin["shared_input"]).resolve(strict=True)
    data = inputs.safe_path(shared, DATA)
    original_sha = read(evidence / "validation/input-check/inventory.json")["files"][
        DATA
    ]["sha256"]
    if inputs.read_stable(data) != original_sha:
        raise ValueError("UniProt dataset differs from Build A")
    parent = (work / "replays/hsa-01/uniprot").resolve()
    if not parent.is_relative_to(work) or any(
        parent.is_relative_to(p) for p in (root, evidence, kg, shared)
    ):
        raise ValueError(
            "Keep replay jobs separate from Build A, code and shared inputs"
        )
    job = cache.new_job(parent, base)
    print(f"New replay: {job}", flush=True)
    apply_candidate(job)
    args = command(kg, shared, base, job)
    cache.save(job / "command.json", args)
    cache.execute(args, job, job / "build.log")
    if inputs.read_stable(data) != original_sha:
        raise ValueError("UniProt input changed during replay")
    result = audit(job, evidence)
    result.update(
        job=str(job),
        commit=origin["commit"],
        input_sha256=original_sha,
        patch_sha256=inputs.read_stable(job / PATCH.name),
        evidence_sha256=manifest,
    )
    cache.save(job / "summary.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    if not all(os.getenv(key) for key in ("KG", "WORK")):
        parser.error("Set KG and WORK first")
    try:
        result = replay(
            Path(os.environ["KG"]).resolve(strict=True),
            Path(os.environ["WORK"]).resolve(strict=True),
        )
        print(json.dumps(result, indent=2))
        return 0
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
