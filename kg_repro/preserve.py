"""Keep the evidence for a validated export without copying the entire graph."""

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import cache, compare, inputs, validate


def read(path):
    return json.loads(path.read_text())


def find_report(work, output, job, missing_edges, selected=None):
    """Bind the evidence to the recorded run, including a failed validation."""
    info_hash = inputs.read_stable(output / "graph_info.json")
    candidates = (
        [selected]
        if selected
        else (work / "reports").glob(f"validate-{output.name}-*/summary.json")
    )
    found = []
    for path in candidates:
        summary = read(path)
        if (
            summary.get("output") != str(output)
            or summary.get("job") != str(job)
            or summary.get("graph_info_sha256") != info_hash
        ):
            continue
        if missing_edges is not None and (
            summary.get("csv_edges") is None
            or summary["logged_rows"]["edges"] - summary["csv_edges"] != missing_edges
        ):
            continue
        found.append((path.parent, summary))
    if len(found) != 1:
        raise ValueError(
            f"Found {len(found)} matching validation reports. Check the build and specify --report with the correct validation directory."
        )
    return found[0]


def checksum_lines(files):
    for rel, digest in sorted(files.items()):
        if any(c in rel for c in "\r\n\\") or not inputs.HASH.fullmatch(digest):
            raise ValueError(f"Invalid checksum entry {rel!r}")
        yield f"{digest}  {rel}\n"


def collect(stage, root, output, job, report, summary):
    digests = {}

    def copy(src, rel, expected=None):
        if not src.is_file() or src.is_symlink():
            raise ValueError(f"Expected a regular file: {src}")
        digest = inputs.read_stable(src, stage / rel)
        if expected is not None and digest != expected:
            raise ValueError(f"Checksum mismatch: {src}")
        digests[rel] = digest

    for rel in inputs.tree(report):
        copy(report / rel, "validation/" + rel)
    validation = stage / "validation"
    if read(validation / "summary.json") != summary:
        raise ValueError("Validation report changed during capture")
    for rel in ("issues.json", "adapters.json", "log-review.json"):
        if not (validation / rel).is_file():
            raise ValueError(f"Missing validation file {rel}")
    baseline = summary.get("input_inventory_sha256")
    if baseline:
        checked = read(validation / "input-check/summary.json")
        if checked["source_manifest_sha256"] != baseline:
            raise ValueError("Input check refers to a different baseline")
        if checked["ok"] and "validation/input-check/inventory.json" not in digests:
            raise ValueError("Missing inventory from the completed input check")
        # Use the digest, never a timestamp, to select the original inventory.
        for source in report.parent.glob("*-inventory-*/inventory.json"):
            if inputs.read_stable(source) == baseline:
                copy(source, "baseline/inventory.json", baseline)
                break
    for rel in ["build.log", "cache-check.json", "command.json"]:
        copy(job / rel, "job/" + rel)
    for rel in ["origin.json", "frozen.json", "auxiliary.json"]:
        if rel != "auxiliary.json" or (root / rel).exists():
            copy(root / rel, "baseline/" + rel)
    frozen = read(stage / "baseline/frozen.json")
    for rel, sha in frozen.items():
        if rel.startswith("config/") or rel in ("uv.lock", "pyproject.toml"):
            copy(inputs.safe_path(root / "inputs", rel), "baseline/" + rel, sha)
    copy(
        output / "graph_info.json",
        "export/graph_info.json",
        summary["graph_info_sha256"],
    )
    if (output / "kg_pipeline.log").is_file():
        copy(output / "kg_pipeline.log", "export/kg_pipeline.log")

    # Preserve the original validation manifest. Only re-read CSVs belonging
    # to groups with a discrepancy, including the surviving overwritten files.
    files = read(validation / "files.json")
    paths = compare.files(output)
    if paths.keys() != files.keys() or len(files) != summary["csv_files"]:
        raise ValueError("Export file list differs from validation")
    shortfall = summary["logged_rows"]["edges"] - summary["csv_edges"]
    groups = [
        item
        for item in read(validation / "directories.json")
        if item["difference"] != 0
    ]
    if sum(row["difference"] for row in groups if row["kind"] == "edges") != -shortfall:
        raise ValueError("Directory differences disagree with the edge shortfall")
    affected = {(item["directory"], item["kind"]) for item in groups}
    retained = []
    for rel, path in paths.items():
        entry = files[rel]
        if path.stat().st_size != entry["bytes"]:
            raise ValueError(f"File size changed since validation: {rel}")
        key = (Path(rel).parent.as_posix(), path.name.split("_", 1)[0])
        if key in affected:
            copy(path, "export/" + rel, entry["sha256"])
            retained.append(rel)
            script = path.with_suffix(".cypher")
            if script.exists():
                copy(script, "export/" + Path(rel).with_suffix(".cypher").as_posix())
    export_hashes = {rel: item["sha256"] for rel, item in files.items()}
    (stage / "export.sha256").write_text("".join(checksum_lines(export_hashes)))
    digests["export.sha256"] = inputs.read_stable(stage / "export.sha256")
    record = {
        "saved_at_utc": datetime.now(timezone.utc).isoformat(),
        "original_export": str(output),
        "original_job": str(job),
        "validation_report": str(report),
        "validation_passed": summary["ok"],
        "build_commit": read(stage / "baseline/origin.json").get("commit"),
        "logged_edges": summary["logged_rows"]["edges"],
        "csv_edges": summary["csv_edges"],
        "missing_edges": shortfall,
        "validation_csv_hashes": len(files),
        "copied_and_verified_csvs": sorted(retained),
        "affected_groups": groups,
    }
    cache.save(stage / "evidence.json", record)
    digests["evidence.json"] = inputs.read_stable(stage / "evidence.json")
    if cache.inventory(stage) != digests:
        raise ValueError("The evidence copy failed checksum verification")
    (stage / "SHA256SUMS").write_text("".join(checksum_lines(digests)))
    return record


def preserve(work, name, label, missing_edges=None, report=None):
    root = work / "caches" / name
    output = root / "builds" / label
    target = work / "evidence" / name / label
    for folder in [root, output, target]:
        if folder.resolve() != folder:
            raise ValueError(f"Refusing a linked directory: {folder}")
    if target.exists():
        raise ValueError(f"Evidence already exists at {target}. Nothing was replaced.")
    job = validate.find_job(root, output)
    selected = report.resolve() / "summary.json" if report else None
    if selected and not selected.is_relative_to((work / "reports").resolve()):
        raise ValueError("Select a report from the workspace reports directory")
    source, summary = find_report(work, output, job, missing_edges, selected)
    print(f"Validation report: {source}", flush=True)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".staging-") as temp:
        stage = Path(temp) / "bundle"
        stage.mkdir(mode=0o700)
        record = collect(stage, root, output, job, source, summary)
        for p in stage.rglob("*"):
            p.chmod(0o500 if p.is_dir() else 0o400)
        # Moving a directory between parents can require write access to it.
        stage.rename(target)
        target.chmod(0o500)
    return {
        "evidence_verified": True,
        "directory": str(target),
        "validation_passed": record["validation_passed"],
        "missing_edges": record["missing_edges"],
        "csv_checksums_from_validation": record["validation_csv_hashes"],
        "csv_files_copied": len(record["copied_and_verified_csvs"]),
        "manifest_sha256": inputs.read_stable(target / "SHA256SUMS"),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=os.environ.get("WORK"))
    parser.add_argument("--name", default="hsa-01")
    parser.add_argument("--label", required=True)
    parser.add_argument(
        "--missing-edges", type=int, help="Require this exact edge shortfall"
    )
    parser.add_argument(
        "--report", type=Path, help="Select a specific validation directory"
    )
    args = parser.parse_args(argv)
    if not args.work:
        parser.error("Set WORK or pass --work")
    for value in (args.name, args.label):
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", value):
            parser.error("Use a simple cache name and label")
    try:
        result = preserve(
            args.work.resolve(strict=True),
            args.name,
            args.label,
            args.missing_edges,
            args.report,
        )
        print(json.dumps(result, indent=2))
        return 0
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
