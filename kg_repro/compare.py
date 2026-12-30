"""Compare BioCypher Neo4j CSVs without loading either graph into memory."""

import csv
import hashlib
import json
import os
import tempfile
from collections import Counter
from contextlib import nullcontext
from heapq import merge
from itertools import islice
from operator import itemgetter
from pathlib import Path

from .inputs import identity, read_stable

# A large export is sorted as fixed-length row digests, one file at a time.
CHUNK = 250_000
FAN_IN = 48
REQUIRED = {
    "node": {"id"},
    "edge": {"source_type", "source_id", "label", "target_type", "target_id"},
}


def encode(values):
    return json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()


def records(path, kind, canonical, *, source=None):
    # A validator can supply a stream that hashes the bytes as the CSV is parsed.
    with (
        path.open(encoding="utf-8-sig", newline="")
        if source is None
        else nullcontext(source)
    ) as stream:
        rd = csv.reader(stream, delimiter="|", strict=True)
        try:
            columns = next(rd, [])
            if len(columns) != len(set(columns)) or not REQUIRED[kind].issubset(
                columns
            ):
                raise ValueError(f"{path}: invalid {kind} columns {columns!r}")
            keys = [columns.index(c) for c in REQUIRED[kind]]
            names = sorted(columns)
            reorder = itemgetter(*(columns.index(c) for c in names))
            # Schema participates even if the CSV has no data rows.
            yield hashlib.sha256(encode(names)).digest()
            for row in rd:
                if len(row) != len(columns) or not all(row[i] for i in keys):
                    raise ValueError(
                        f"{path}: malformed record ending at line {rd.line_num}"
                    )
                yield (
                    hashlib.sha256(encode(reorder(row))).digest() if canonical else None
                )
        except csv.Error as exc:
            raise ValueError(f"{path}:{rd.line_num}: {exc}") from exc


def read_run(path):
    with path.open("rb") as stream:
        while data := stream.read(32):
            if len(data) != 32:
                raise ValueError("Truncated temporary sort file")
            yield data


def ordered(rows, scratch):
    runs = []

    def spill(values):
        with tempfile.NamedTemporaryFile(dir=scratch, delete=False) as f:
            f.writelines(values)
            return Path(f.name)

    while block := list(islice(rows, CHUNK)):
        block.sort()
        runs.append(spill(block))
    while len(runs) > FAN_IN:
        group = runs[:FAN_IN]
        runs = runs[FAN_IN:] + [spill(merge(*map(read_run, group)))]
        for tmp in group:
            tmp.unlink()
    yield from merge(*map(read_run, runs))


def normalized(path, kind, report):
    with tempfile.TemporaryDirectory(dir=report) as scratch:
        rows = records(path, kind, True)
        signature = hashlib.sha256(next(rows))
        count = 0
        for digest in ordered(rows, scratch):
            signature.update(digest)
            count += 1
        return count, signature.digest()


def files(root):
    if not root.is_dir():
        raise ValueError(f"Missing export directory {root}")
    result = {}

    def fail(exc):
        raise exc

    for base, dirs, names in os.walk(root, onerror=fail):
        folder = Path(base)
        if any((folder / d).is_symlink() for d in dirs):
            raise ValueError(f"Unexpected linked directory under {folder}")
        for name in names:
            if name.startswith(("nodes_", "edges_")) and name.endswith(".csv"):
                path = folder / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"Expected a regular CSV: {path}")
                result[path.relative_to(root).as_posix()] = path
    if not result:
        raise ValueError(f"No Neo4j CSV files in {root}")
    return result


def inspect(root, totals, expected, issues, *, count_source="CSV rows"):
    meta = json.loads((root / "graph_info.json").read_text())
    if not isinstance(meta, dict):
        raise ValueError(f"{root}: invalid graph_info.json")
    adapters = meta.get("adapter_counts")
    if not isinstance(adapters, dict) or not adapters:
        raise ValueError(f"{root}: missing adapter_counts in graph_info.json")
    if expected is not None and len(adapters) != expected:
        issues.append(f"{root}: expected {expected} adapters, got {len(adapters)}")
    for name, a in adapters.items():
        if not isinstance(a, dict) or a.get("complete") is not True:
            issues.append(f"{root}: incomplete adapter {name}")
    for kind in REQUIRED:
        count = totals[kind]
        reported = meta.get(kind + "_count")
        emitted = 0
        for name, adapter in adapters.items():
            if not isinstance(adapter, dict):
                raise ValueError(f"{root}: invalid counts for {name}")
            n = adapter.get(kind + "s")
            if n is not None:
                if type(n) is not int or n < 0:
                    raise ValueError(f"{root}: invalid count for {name}")
                emitted += n
        if not count or count != reported or count != emitted:
            issues.append(
                f"{root}: {kind} {count_source}={count}, graph_info={reported}, adapters={emitted}"
            )
    provenance = {}
    for entry in meta.get("datasets", []):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise ValueError(f"{root}: missing dataset name")
        name = entry["name"]
        if name in provenance:
            issues.append(f"{root}: duplicate dataset name {name}")
        provenance[name] = {
            k: entry.get(k) for k in ("version", "url", "date", "checksums")
        }
    return adapters, provenance


def run(args, report):
    csv.field_size_limit(128 * 1024 * 1024)
    a, b = args.a.resolve(), args.b.resolve()
    if a == b or a.is_relative_to(b) or b.is_relative_to(a):
        raise ValueError("Choose two independent, non-nested export directories")
    left, right = files(a), files(b)
    totals = [Counter(), Counter()]
    different = False
    cases = Counter()
    detail = {}
    paths = sorted(set(left) | set(right))
    for index, rel in enumerate(paths, 1):
        print(f"[{index}/{len(paths)}] {rel}", flush=True)
        kind = "node" if Path(rel).name.startswith("nodes_") else "edge"
        left_file, right_file = left.get(rel), right.get(rel)
        if left_file and right_file and left_file.samefile(right_file):
            raise ValueError(f"{rel}: same physical file on both sides")
        inputs = [p for p in (left_file, right_file) if p is not None]
        original = [identity(p.stat()) for p in inputs]
        lh = read_stable(left_file) if left_file else None
        rh = read_stable(right_file) if right_file else None
        if lh == rh:
            n = m = sum(1 for _ in records(left_file, kind, False)) - 1
            result = "identical"
        elif not left_file or not right_file:
            n = sum(1 for _ in records(left_file, kind, False)) - 1 if left_file else 0
            m = (
                sum(1 for _ in records(right_file, kind, False)) - 1
                if right_file
                else 0
            )
            result = "missing_a" if not left_file else "missing_b"
        else:
            n, first = normalized(left_file, kind, report)
            m, second = normalized(right_file, kind, report)
            result = (
                "reordered_or_reformatted" if (n, first) == (m, second) else "changed"
            )
        if [identity(p.stat()) for p in inputs] != original:
            raise ValueError(f"Export changed while comparing {rel}")
        totals[0][kind] += n
        totals[1][kind] += m
        cases[result] += 1
        detail[rel] = {
            "status": result,
            "rows_a": n,
            "rows_b": m,
            "sha256_a": lh,
            "sha256_b": rh,
        }
        if result not in {"identical", "reordered_or_reformatted"}:
            different = True
            print(f"{result}: {rel} (A={n}, B={m})", flush=True)
    (report / "files.json").write_text(json.dumps(detail, indent=2) + "\n")
    issues = []
    (x, sources_a), (y, sources_b) = [
        inspect(folder, counts, args.expected_adapters, issues)
        for folder, counts in zip((a, b), totals)
    ]
    source_changes = [
        name
        for name in sorted(set(sources_a) | set(sources_b))
        if sources_a.get(name) != sources_b.get(name)
    ]
    changed = [key for key in sorted(set(x) | set(y)) if x.get(key) != y.get(key)]
    return {
        "ok": not (different or issues or changed or source_changes),
        "changed_sources": source_changes,
        "a": str(a),
        "b": str(b),
        "file_counts": cases,
        "changed_adapters": changed,
        "integrity_issues": issues,
        "rows_a": totals[0],
        "rows_b": totals[1],
        "adapter_count_a": len(x),
        "adapter_count_b": len(y),
    }
