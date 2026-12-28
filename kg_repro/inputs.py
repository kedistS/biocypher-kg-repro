"""Inspect manifests and preserve evidence separately from build inputs."""

import hashlib
import json
import os
import re
import stat
from collections import Counter, defaultdict
from contextlib import nullcontext
from pathlib import Path

HASH = re.compile(r"[a-fA-F0-9]{64}")


def identity(s):
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def read_stable(path, target=None):
    """Hash once in chunks. Reject mutations during a read, including replacements."""
    digest = hashlib.sha256()

    if target is not None:
        target.parent.mkdir(exist_ok=True, parents=True)
    with path.open("rb") as src, target.open("xb") if target else nullcontext() as dst:
        before = identity(os.fstat(src.fileno()))
        while data := src.read(4 * 1024 * 1024):
            digest.update(data)
            if dst:
                dst.write(data)
        if (
            identity(os.fstat(src.fileno())) != before
            or identity(path.stat()) != before
        ):
            raise ValueError(f"File changed while reading {path}")
    if target is not None:
        target.chmod(0o400)
    return digest.hexdigest()


def safe_path(root, rel):
    if not isinstance(rel, str) or not rel or rel == ".":
        raise ValueError(f"Invalid path {rel!r}")
    path = Path(rel)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != rel:
        raise ValueError(f"Unsafe or non-canonical path {rel!r}")
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Path leaves the input root: {rel}")
    return resolved


def tree(root):
    """Inventory local, regular files only. Refuse to silently omit symlinks."""

    def fail(err):
        raise err

    files = {}
    for base, folders, names in os.walk(root, onerror=fail):
        for name in folders + names:
            path = Path(base, name)
            if path.is_symlink():
                raise ValueError(
                    f"Archive symlink targets explicitly before inventory: {path}"
                )
        for name in names:
            path = Path(base, name)
            if not path.is_file():
                raise ValueError(f"Not a regular file: {path}")
            files[path.relative_to(root).as_posix()] = {}
    return files


def entries(args, root, report):
    if args.command == "inventory":
        return tree(root), {}, None
    source = args.inventory if args.command == "check" else args.manifest
    raw = source.read_bytes()
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        raise ValueError("Expected a JSON object")
    fingerprint = hashlib.sha256(raw).hexdigest()
    if args.command == "check":
        if doc.get("schema") != "kg-repro/1" or not isinstance(doc.get("files"), dict):
            raise ValueError("Expected an inventory.json from kg_repro")
        return doc["files"], {}, fingerprint

    if not isinstance(doc.get("sources"), dict):
        raise ValueError("Expected download_manifest.json with a sources object")
    (report / "download_manifest.json").write_bytes(raw)
    records = {}
    sources = {}
    for name, src in doc["sources"].items():
        rows = src.get("files") if isinstance(src, dict) else None
        if not isinstance(rows, list):
            raise ValueError(f"Expected a files list for {name}")
        sources[name] = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"Invalid file record in {name}")
            rel = row.get("rel_path")
            safe_path(root, rel)
            entry = {"size_bytes": row.get("size_bytes"), "sha256": row.get("sha256")}
            if rel in records and records[rel] != entry:
                raise ValueError(f"Conflicting manifest records for {rel}")
            records[rel] = entry
            sources[name].append(rel)
    return records, sources, fingerprint


def run(args, report):
    root = args.input.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Expected an input directory")
    records, sources, manifest_hash = entries(args, root, report)
    if not records:
        raise ValueError("Empty file list")
    dest = getattr(args, "snapshot", None)
    if dest:
        dest = dest.resolve()
        if (
            dest.is_relative_to(root)
            or root.is_relative_to(dest)
            or dest.is_relative_to(report)
        ):
            raise ValueError(
                "Use a new snapshot directory outside the input and report"
            )
        dest.mkdir(mode=0o700, parents=True, exist_ok=False)
        (dest / ".incomplete").touch()
    counts = Counter(hash_fields=0, no_prior_hash=0, matched=0, baseline_only=0)
    observations = {}
    issues = defaultdict(list)
    strict = args.command == "check"
    hashing = args.command != "audit"
    if strict:
        for rel in sorted(tree(root).keys() - records.keys()):
            issues[rel].append("unexpected file")
    for i, (rel, record) in enumerate(sorted(records.items()), start=1):
        if not isinstance(record, dict):
            raise ValueError(f"Invalid inventory entry for {rel}")
        path = safe_path(root, rel)
        if i == 1 or i % 500 == 0 or i == len(records):
            print(f"[{i}/{len(records)}] {rel}", flush=True)
        expected = record.get("sha256")
        size = record.get("size_bytes")
        if args.command != "inventory":
            if expected in (None, "") and not strict:
                counts["no_prior_hash"] += 1
            elif not isinstance(expected, str) or not HASH.fullmatch(expected):
                issues[rel].append("invalid or missing SHA-256")
                continue
            else:
                counts["hash_fields"] += 1
            if type(size) is not int or size < 0:
                issues[rel].append("invalid expected size")
                continue
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("not a regular file")
            if size is not None and size != info.st_size:
                issues[rel].append(f"size {info.st_size}, expected {size}")
                continue
            counts["bytes"] += info.st_size
            if not hashing:
                continue
            observed = read_stable(path, dest / rel if dest else None)
            if identity(path.stat()) != identity(info):
                raise ValueError("file changed between inspection and hash")
            observations[rel] = {"size_bytes": info.st_size, "sha256": observed}
            if expected and observed != expected.lower():
                issues[rel].append(
                    f"SHA-256 mismatch: expected {expected}, got {observed}"
                )
            else:
                counts["matched" if expected else "baseline_only"] += 1
        except (OSError, ValueError) as exc:
            issues[rel].append(str(exc))
    if (
        args.command in ("inventory", "check")
        and not issues
        and set(tree(root)) != set(records)
    ):
        raise ValueError("Directory contents changed during inventory")
    if sources:
        breakdown = {}
        original = json.loads((report / "download_manifest.json").read_bytes())[
            "sources"
        ]
        for name, paths in sources.items():
            breakdown[name] = {
                "records": len(paths),
                "version": original[name].get("version"),
                "missing_hash": [p for p in paths if not records[p].get("sha256")],
                "issues": [p for p in paths if p in issues],
            }
        (report / "sources.json").write_text(json.dumps(breakdown, indent=2) + "\n")
    (report / "issues.json").write_text(json.dumps(issues, indent=2) + "\n")
    if hashing:
        filename = "observed-incomplete.json" if issues else "inventory.json"
        (report / filename).write_text(
            json.dumps({"schema": "kg-repro/1", "files": observations}, indent=2) + "\n"
        )
    if dest and not issues:
        (dest / ".incomplete").unlink()
    return {
        "ok": not issues,
        "input": str(root),
        "snapshot": str(dest) if dest else None,
        "source_manifest_sha256": manifest_hash,
        "unique_files": len(records),
        "source_count": len(sources) if sources else None,
        "manifest_entries": sum(map(len, sources.values())) if sources else None,
        "empty_sources": [name for name, paths in sources.items() if not paths],
        "files_with_issues": len(issues),
        "all_hashes_previously_known_and_matched": hashing
        and counts["matched"] == len(records)
        and not issues,
        "content_checked": hashing,
        **counts,
    }
