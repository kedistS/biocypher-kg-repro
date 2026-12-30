"""Validate one completed full HSA Neo4j export without starting a build."""

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from . import cache, compare, inputs


def plan(base):
    try:
        import yaml
    except ImportError:
        raise ValueError(
            'Use "$KG/.venv/bin/python" for the frozen YAML config'
        ) from None
    config = yaml.safe_load((base / cache.CFG).read_text())
    config.pop("input_dir", None)
    return config


def find_job(root, output):
    matches = []
    for command in sorted((root / "runs").glob("job-*/command.json")):
        argv = json.loads(command.read_text())
        if isinstance(argv, list) and argv[-2:] == ["--output-dir", str(output)]:
            matches.append((command.parent, argv))
    if len(matches) != 1:
        raise ValueError(
            f"Expected one recorded job for {output}, found {len(matches)}"
        )
    job, argv = matches[0]
    if "--unshare-net" not in argv:
        raise ValueError(f"No offline isolation recorded for {job}")
    return job


def check_job(root, output, spec):
    base = root / "inputs"
    job = find_job(root, output)
    cache.check_frozen(root)
    cache.check_aux(base, job)
    if cache.inventory(job / "config") != cache.inventory(base / "config"):
        raise ValueError(f"Job config differs from frozen config in {job}")
    names, _, _ = cache.requirements({k: v["adapter"] for k, v in spec.items()})
    cache.ensure_loaded(job / "build.log", names)
    receipt = job / "cache-check.json"
    if not receipt.is_file():
        raise ValueError(
            f"Missing {receipt}. Check the original build terminal for the wrapper result."
        )
    result = json.loads(receipt.read_text())
    if result.get("ok") is not True or result.get("output") != str(output):
        raise ValueError(f"No successful cache check for {output} in {receipt}")
    return job


def review_log(log):
    """Keep counts and line numbers for review without copying log contents or URLs."""
    completed = False
    totals, examples = {}, defaultdict(list)
    counts = Counter()
    with log.open(errors="replace") as stream:
        for number, line in enumerate(stream, 1):
            if "PIPELINE COMPLETE" in line:
                completed = True
            if completed and (
                match := re.search(r"Total (nodes|edges)\s*:\s*([\d,]+)", line)
            ):
                totals[match[1]] = int(match[2].replace(",", ""))
            for key, marker in (
                ("reported_errors", "ERROR --"),
                ("cached_mapping_fallbacks", "Falling back to cached mapping"),
                ("unprocessed_record_reports", "Not processed records:"),
                ("empty_outputs", " produced 0 "),
            ):
                if marker in line:
                    counts[key] += 1
                    if len(examples[key]) < 10:
                        examples[key].append(number)
    if not completed or set(totals) != {"nodes", "edges"}:
        raise ValueError(f"Missing pipeline completion or final totals in {log}")
    return totals, {"counts": counts, "first_line_numbers": examples}


class DigestReader(io.FileIO):
    """Compute the raw file SHA-256, including quoting and line endings, in one pass."""

    def __init__(self, path):
        super().__init__(path, "rb")
        self.digest = hashlib.sha256()

    def readinto(self, buffer):
        n = super().readinto(buffer)
        self.digest.update(memoryview(buffer)[:n])
        return n


def scan(path, kind):
    with DigestReader(path) as raw:
        with io.TextIOWrapper(
            io.BufferedReader(raw, 1024 * 1024), encoding="utf-8-sig", newline=""
        ) as text:
            stream = compare.records(path, kind, False, source=text)
            next(stream)  # Header, never counted as a data row.
            rows = sum(1 for _ in stream)
        return rows, raw.digest.hexdigest()


def expectations(spec, adapters, issues):
    missing = sorted(spec.keys() - adapters.keys())
    extra = sorted(adapters.keys() - spec.keys())
    if missing or extra:
        issues.append(f"Adapter names differ. Missing {missing}, unexpected {extra}")
    by_dir, zero = defaultdict(dict), []
    for name in sorted(spec.keys() & adapters.keys()):
        block, counts = spec[name], adapters[name]
        directory = Path(block["outdir"]).as_posix()
        for kind in ("nodes", "edges"):
            n = counts.get(kind)
            if bool(block[kind]) != (n is not None):
                issues.append(f"Unexpected {kind} count for {name}: {n}")
            if n is not None:
                by_dir[(directory, kind)][name] = n
                if n == 0:
                    zero.append(f"{name}/{kind}")
    return by_dir, zero


def validate_export(output, spec, logged, report, issues):
    csv.field_size_limit(128 * 1024 * 1024)
    info = output / "graph_info.json"
    original = inputs.read_stable(info)
    totals = Counter({k[:-1]: v for k, v in logged.items()})
    adapters, _ = compare.inspect(
        output, totals, len(spec), issues, count_source="build log"
    )
    by_dir, zero = expectations(spec, adapters, issues)
    cache.save(report / "adapters.json", adapters)
    paths = compare.files(output)
    before = {rel: inputs.identity(p.stat()) for rel, p in paths.items()}
    observed, actual = Counter(), Counter()
    incomplete = set()
    files, folders = {}, []
    print(
        f"Checking {len(paths)} CSVs against {len(spec)} configured adapters.",
        flush=True,
    )
    for index, (rel, path) in enumerate(sorted(paths.items()), 1):
        print(f"[{index}/{len(paths)}] {rel}", flush=True)
        kind = "node" if path.name.startswith("nodes_") else "edge"
        group = (Path(rel).parent.as_posix(), kind + "s")
        try:
            n, sha = scan(path, kind)
        except ValueError as exc:
            issues.append(f"Invalid CSV {rel}: {exc}")
            files[rel] = {"error": str(exc)}
            incomplete.add(group)
            continue
        observed[group] += n
        actual[kind] += n
        files[rel] = {"rows": n, "sha256": sha, "bytes": before[rel][2]}
        if not n:
            issues.append(f"No data rows in {rel}")
    if {
        rel: inputs.identity(p.stat()) for rel, p in compare.files(output).items()
    } != before or inputs.read_stable(info) != original:
        raise ValueError(
            "Export changed during validation. Repeat after writes finish."
        )
    for group in sorted(by_dir.keys() | observed.keys()):
        directory, kind = group
        expected = sum(by_dir[group].values())
        found = None if group in incomplete else observed[group]
        folders.append(
            {
                "directory": directory,
                "kind": kind,
                "adapters": by_dir[group],
                "expected": expected,
                "found": found,
                "difference": None if found is None else found - expected,
            }
        )
        if found is not None and expected != found:
            issues.append(
                f"{directory}/{kind}: adapters emitted {expected}, CSV rows {found} (difference {found - expected:+d})"
            )
    if not incomplete and totals != actual:
        issues.append(f"CSV totals {dict(actual)} differ from log {dict(totals)}")
    cache.save(report / "files.json", files)
    cache.save(report / "directories.json", folders)
    return {
        "adapters": len(adapters),
        "completed": sum(a.get("complete") is True for a in adapters.values()),
        "zero_outputs_for_review": zero,
        "csv_files": len(files),
        "graph_info_sha256": original,
        "csv_nodes": None
        if any(g[1] == "nodes" for g in incomplete)
        else actual["node"],
        "csv_edges": None
        if any(g[1] == "edges" for g in incomplete)
        else actual["edge"],
    }


def run(root, label, report, baseline=None):
    output = root / "builds" / label
    spec = plan(root / "inputs")
    job = check_job(root, output, spec)
    logged, review = review_log(job / "build.log")
    cache.save(report / "log-review.json", review)
    print(
        f"Cache checks passed for {job.name}. Pipeline reported {logged}.", flush=True
    )
    issues = []
    result = validate_export(output, spec, logged, report, issues)
    shared = None
    if baseline:
        print("Checking shared inputs against the saved inventory.", flush=True)
        folder = report / "input-check"
        folder.mkdir()
        source = Path(json.loads((root / "origin.json").read_text())["shared_input"])
        shared = inputs.run(
            argparse.Namespace(command="check", inventory=baseline, input=source),
            folder,
        )
        cache.save(folder / "summary.json", shared)
        if not shared["ok"]:
            issues.append(f"Shared input mismatch. See {folder / 'issues.json'}")
    cache.save(report / "issues.json", issues)
    return {
        "ok": not issues,
        "output": str(output),
        "job": str(job),
        "logged_rows": logged,
        "cache_check": True,
        **result,
        "log_review": review["counts"],
        "input_files_matched": shared["matched"] if shared else None,
        "input_inventory_sha256": shared["source_manifest_sha256"] if shared else None,
        "issue_count": len(issues),
        "first_issues": issues[:10],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=os.getenv("WORK"))
    parser.add_argument("--name", default="hsa-01")
    parser.add_argument("--label", required=True)
    parser.add_argument(
        "--baseline",
        type=Path,
        help="Also recheck the shared input files against this inventory.json",
    )
    args = parser.parse_args(argv)
    if not args.work:
        parser.error("Set WORK or pass --work")
    for value in (args.name, args.label):
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", value):
            parser.error("Use a simple cache name and build label")
    report = None
    try:
        work = args.work.resolve(strict=True)
        root = (work / "caches" / args.name).resolve(strict=True)
        reports = (work / "reports").resolve()
        if (
            not root.is_relative_to(work)
            or not reports.is_relative_to(work)
            or reports.is_relative_to(root)
        ):
            raise ValueError("Keep the report directory separate from the build")
        if args.baseline and not args.baseline.is_file():
            raise ValueError(f"Missing baseline inventory {args.baseline}")
        reports.mkdir(exist_ok=True)
        report = Path(tempfile.mkdtemp(prefix=f"validate-{args.label}-", dir=reports))
        print(f"Report directory: {report}", flush=True)
        summary = run(root, args.label, report, args.baseline)
        cache.save(report / "summary.json", summary)
        print(json.dumps(summary, indent=2))
        return 0 if summary["ok"] else 1
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
        if report:
            cache.save(report / "summary.json", {"ok": False, "stopped": str(exc)})
        print(f"Stopped: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
