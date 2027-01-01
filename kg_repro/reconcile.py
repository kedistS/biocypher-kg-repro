"""Compare validated human Build B with preserved A and the seven-adapter replay."""

import argparse
import csv
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

from . import cache, compare, inputs, preserve, replay_uniprot as replay, validate
from .replay_uniprot import read


def manifest(folder, summary):
    rows = read(folder / "files.json")
    totals = Counter()
    for rel, item in rows.items():
        if not inputs.HASH.fullmatch(item["sha256"]) or item["rows"] <= 0:
            raise ValueError(f"Invalid CSV record for {rel}")
        kind = Path(rel).name.split("_", 1)[0]
        totals[kind] += item["rows"]
    if len(rows) != summary["csv_files"] or totals != {
        "nodes": summary["csv_nodes"],
        "edges": summary["csv_edges"],
    }:
        raise ValueError(f"CSV manifest disagrees with validation in {folder}")
    return rows


def compare_reference(reference, actual, left, right, report, normalize):
    """Compare recorded hashes first. Only open graph data for optional normalization."""
    details = {}
    for rel, old in sorted(reference.items()):
        new = actual.get(rel)
        if not new:
            status = "missing"
        elif old["rows"] != new["rows"]:
            status = "row_count_changed"
        elif old["sha256"] == new["sha256"]:
            status = "identical"
        elif not normalize:
            status = "different_sha256"
        else:
            print(f"Comparing unordered rows: {rel}", flush=True)
            kind = "node" if Path(rel).name.startswith("nodes_") else "edge"
            signatures = []
            for root, record in ((left, old), (right, new)):
                path = inputs.safe_path(root, rel)
                before = inputs.identity(path.stat())
                if inputs.read_stable(path) != record["sha256"]:
                    raise ValueError(f"File changed since validation: {path}")
                signatures.append(compare.normalized(path, kind, report))
                if before != inputs.identity(path.stat()):
                    raise ValueError(f"File changed during comparison: {path}")
            status = (
                "reordered_or_reformatted"
                if signatures[0] == signatures[1]
                else "changed"
            )
        details[rel] = {"status": status, "reference": old, "build_b": new}
    return details


def run(work, report, normalize=False, selected=None):
    csv.field_size_limit(128 * 1024 * 1024)
    evidence = work / "evidence/hsa-01/A"
    root = work / "caches/hsa-02"
    output = root / "builds/B"
    job = validate.find_job(root, output)
    folder, b = preserve.find_report(work, output, job, 0, selected)
    a = read(evidence / "validation/summary.json")
    candidate = read(root / "candidate.json")
    record = candidate["replay"]
    source = Path(record["job"]).resolve(strict=True)
    if (
        source.parent != work / "replays/hsa-01/uniprot"
        or read(source / "summary.json") != record
        or record["ok"] is not True
        or replay.verify_evidence(evidence) != record["evidence_sha256"]
        or record["patch_sha256"] != candidate["patch_sha256"]
        or inputs.read_stable(job / cache.CFG) != candidate["config_sha256"]
        or inputs.read_stable(source / cache.CFG) != candidate["config_sha256"]
    ):
        raise ValueError("A, the replay and B do not belong to the same tested fix")
    if (
        b["ok"] is not True
        or not a["cache_check"]
        or not b["cache_check"]
        or not a["input_inventory_sha256"]
        or a["input_inventory_sha256"] != b["input_inventory_sha256"]
        or not a["input_files_matched"]
        or a["input_files_matched"] != b["input_files_matched"]
    ):
        raise ValueError(
            "Require successful B validation and matching verified inputs and caches"
        )
    old = manifest(evidence / "validation", a)
    new = manifest(folder, b)
    files = read(source / "files.json")
    if files.keys() != replay.TARGETS.keys():
        raise ValueError("Unexpected replay adapter set")
    expected, additions = {}, set()
    for name, (subdir, target) in replay.TARGETS.items():
        rel = (
            Path(replay.PREFIX) / subdir / f"edges_protein_has_xref_{target}.csv"
        ).as_posix()
        item = files[name]
        if (
            item["csv"] != rel
            or item["rows"] <= 0
            or (subdir and rel in old)
            or (not subdir and rel not in old)
            or inputs.read_stable(source / "export" / rel) != item["sha256"]
        ):
            raise ValueError(f"Invalid replay reference for {name}")
        expected[rel] = item
        if subdir:
            additions.add(rel)
    lost = a["logged_rows"]["edges"] - a["csv_edges"]
    if (
        lost != record["recovered_edges"]
        or sum(expected[p]["rows"] for p in additions) != lost
    ):
        raise ValueError("The replay does not account for the original shortfall")

    checks = {
        "original": compare_reference(
            old, new, Path(a["output"]), output, report, normalize
        ),
        "replay": compare_reference(
            expected, new, source / "export", output, report, normalize
        ),
    }
    cache.save(report / "files.json", checks)
    issues = sorted(
        {
            p
            for group in checks.values()
            for p, row in group.items()
            if row["status"] not in {"identical", "reordered_or_reformatted"}
        }
    )
    unexpected = sorted(new.keys() - old.keys() - additions)
    added = sorted(new.keys() - old.keys())
    before, after = (
        read(evidence / "validation/adapters.json"),
        read(folder / "adapters.json"),
    )
    changed = sorted(
        k for k in before.keys() | after.keys() if before.get(k) != after.get(k)
    )
    delta = b["csv_edges"] - a["csv_edges"]
    return {
        "ok": not (issues or unexpected or changed)
        and delta == lost
        and set(added) == additions,
        "scope": "Build B vs saved Build A and UniProt replay CSV records",
        "validation_b": str(folder),
        "replay_job": source.name,
        "input_inventory_sha256": b["input_inventory_sha256"],
        "edge_delta": delta,
        "expected_edge_delta": lost,
        "added_files": added,
        "unexpected_files": unexpected,
        "changed_adapters": changed,
        "file_counts": {
            label: Counter(row["status"] for row in group.values())
            for label, group in checks.items()
        },
        "files_for_review": issues,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=os.getenv("WORK"))
    parser.add_argument(
        "--report", type=Path, help="Select one validate-B-* directory if several match"
    )
    parser.add_argument(
        "--normalize",
        action="store_true",
        help="Check row equality in files with differing hashes",
    )
    args = parser.parse_args(argv)
    if not args.work:
        parser.error("Set WORK or pass --work")
    try:
        work = args.work.resolve(strict=True)
        reports = work / "reports"
        if reports.is_symlink():
            raise ValueError("Use a local reports directory")
        report = Path(tempfile.mkdtemp(prefix="reconcile-B-", dir=reports))
        print(f"Report directory: {report}", flush=True)
        result = run(
            work,
            report,
            args.normalize,
            args.report / "summary.json" if args.report else None,
        )
        cache.save(report / "summary.json", result)
        print(json.dumps(result, indent=2))
        return 0 if result["ok"] else 1
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
