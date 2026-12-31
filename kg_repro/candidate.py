"""Freeze the successful UniProt replay as hsa-02 and optionally run a full build."""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import cache, inputs, replay_uniprot as replay
from .replay_uniprot import read


def check_shared(shared, evidence, cutoff):
    """Reuse A's full verification, rehashing files touched since A started."""
    check = evidence / "validation/input-check"
    info = read(check / "summary.json")
    records = read(check / "inventory.json")["files"]
    if (
        not records
        or info.get("all_hashes_previously_known_and_matched") is not True
        or info["matched"] != len(records)
        or info["input"] != str(shared)
    ):
        raise ValueError("Expected the successful shared-input check for Build A")
    observed = inputs.tree(shared)
    if observed.keys() != records.keys():
        changed = sorted(observed.keys() ^ records.keys())
        raise ValueError(f"Input file list changed: {changed[:10]}")
    rehashed = 0
    for rel, record in records.items():
        path = shared / rel
        stat = path.stat()
        if stat.st_size != record["size_bytes"]:
            raise ValueError(f"Input size changed: {rel}")
        if rel == replay.DATA or max(stat.st_ctime_ns, stat.st_mtime_ns) >= cutoff:
            if inputs.read_stable(path) != record["sha256"]:
                raise ValueError(f"Shared input changed: {rel}")
            rehashed += 1
    print(
        f"Input preflight: {len(records)} paths and sizes match, {rehashed} files rehashed.",
        flush=True,
    )
    return records[replay.DATA]["sha256"]


def freeze_candidate(source, target, job, patch_sha):
    """Publish a separate snapshot. Change only the tested adapter configuration."""
    original = read(source / "frozen.json")
    tested = inputs.read_stable(job / cache.CFG)
    if tested == original[cache.CFG]:
        raise ValueError("Replay configuration is unchanged")
    expected = {**original, cache.CFG: tested}
    record = {
        "source": str(source),
        "config_sha256": tested,
        "patch_sha256": patch_sha,
        "replay": read(job / "summary.json"),
    }
    if target.exists():
        if (
            read(target / "candidate.json") != record
            or read(target / "frozen.json") != expected
            or read(target / "origin.json") != read(source / "origin.json")
            or inputs.read_stable(target / replay.PATCH.name) != patch_sha
        ):
            raise ValueError("Existing hsa-02 does not match this replay")
        cache.check_frozen(target)
        return

    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".candidate-") as tmp:
        stage = Path(tmp) / "snapshot"
        base = stage / "inputs"
        for rel, digest in original.items():
            if (
                inputs.read_stable(inputs.safe_path(source / "inputs", rel), base / rel)
                != digest
            ):
                raise ValueError(f"Frozen source changed: {rel}")
        # Reproduce the patch from the clean snapshot and require an exact
        # match with the replay's complete config, including adapter order.
        replay.apply_candidate(base)
        (base / replay.PATCH.name).rename(stage / replay.PATCH.name)
        if (
            inputs.read_stable(stage / replay.PATCH.name) != patch_sha
            or cache.inventory(base) != expected
        ):
            raise ValueError("Candidate differs from the tested patch or frozen inputs")
        for name in ("origin.json", "auxiliary.json"):
            if (source / name).exists():
                inputs.read_stable(source / name, stage / name)
        cache.save(stage / "frozen.json", expected)
        cache.save(stage / "candidate.json", record)
        for path in stage.rglob("*"):
            path.chmod(0o500 if path.is_dir() else 0o400)
        stage.rename(target)


def run(kg, work, job_id, label):
    source = work / "caches/hsa-01"
    target = work / "caches/hsa-02"
    evidence = work / "evidence/hsa-01/A"
    job = work / "replays/hsa-01/uniprot" / job_id
    if not re.fullmatch(r"job-[A-Za-z0-9_-]+", job_id) or (
        label is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", label)
    ):
        raise ValueError("Invalid job ID or label")
    for folder in (source, target, evidence, job):
        if folder.resolve() != folder:
            raise ValueError(f"Unexpected link: {folder}")
    if label and (target / "builds" / label).exists():
        raise ValueError(f"Output {label} already exists. Nothing was overwritten.")
    manifest = replay.verify_evidence(evidence)
    origin = read(evidence / "baseline/origin.json")
    shared = Path(origin["shared_input"]).resolve(strict=True)
    if any(target.is_relative_to(p) or p.is_relative_to(target) for p in (kg, shared)):
        raise ValueError("Keep the candidate outside code and shared inputs")
    if (
        origin["kg"] != str(kg)
        or cache.revision(kg) != origin["commit"]
        or read(source / "origin.json") != origin
        or read(source / "frozen.json") != read(evidence / "baseline/frozen.json")
    ):
        raise ValueError("Use the pinned Build A checkout and baseline")
    result = read(job / "summary.json")
    patch_sha = inputs.read_stable(replay.PATCH)
    if (
        result.get("ok") is not True
        or result["job"] != str(job)
        or result["commit"] != origin["commit"]
        or result["evidence_sha256"] != manifest
        or result["patch_sha256"] != patch_sha
        or inputs.read_stable(job / replay.PATCH.name) != patch_sha
        or result["adapters"] != len(replay.TARGETS)
        or result["csv_files"] != len(replay.TARGETS)
        or result["recovered_edges"]
        != read(evidence / "evidence.json")["missing_edges"]
    ):
        raise ValueError("Replay does not match Build A and the tested patch")
    cache.check_frozen(source)
    if label:
        cache.isolation()
        prior = read(evidence / "validation/files.json")
        size = sum(row["bytes"] for row in prior.values())
        free = shutil.disk_usage(work).free
        print(
            f"Disk: {free / 2**30:.1f} GiB free. Build A CSVs: {size / 2**30:.1f} GiB.",
            flush=True,
        )
        if free <= size:
            raise ValueError("Insufficient space even for Build A's CSV size")
        # A's original command predates its full post-build inventory check.
        job_a = Path(read(evidence / "evidence.json")["original_job"])
        command_a = job_a / "command.json"
        cutoff = 0
        if command_a.is_file() and inputs.read_stable(command_a) == inputs.read_stable(
            evidence / "job/command.json"
        ):
            cutoff = command_a.stat().st_mtime_ns
        if check_shared(shared, evidence, cutoff) != result["input_sha256"]:
            raise ValueError("Replay input does not match the shared inventory")
    freeze_candidate(source, target, job, patch_sha)
    count = len(cache.config(target / "inputs"))
    if count != 146:
        raise ValueError(f"Expected all 146 human adapters, found {count}")
    print(f"Frozen: {target}. {count} adapters. Patch SHA-256 {patch_sha}", flush=True)
    if label:
        print(
            f"Starting full human Build {label} at {target / 'builds' / label}",
            flush=True,
        )
        cache.build(target, kg, shared, label)
        if cache.revision(kg) != origin["commit"]:
            raise ValueError("KG checkout changed during the build")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--replay", required=True, help="Successful job ID under replays/hsa-01/uniprot"
    )
    parser.add_argument(
        "--build",
        metavar="LABEL",
        help="Start a new full graph after staging (for example B)",
    )
    args = parser.parse_args(argv)
    if not os.environ.get("WORK") or not os.environ.get("KG"):
        parser.error("Set WORK and KG first")
    try:
        run(
            Path(os.environ["KG"]).resolve(strict=True),
            Path(os.environ["WORK"]).resolve(strict=True),
            args.replay,
            args.build,
        )
        return 0
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
