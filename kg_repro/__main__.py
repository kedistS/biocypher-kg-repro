"""Run with python3 -m kg_repro from the tools repository."""

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import compare, inputs


def parser():
    root = argparse.ArgumentParser(prog="python3 -m kg_repro", description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    for name, description in [
        ("audit", "Inspect a download manifest and check paths and sizes"),
        ("verify", "Recompute manifest file hashes, optionally saving a private copy"),
        ("inventory", "Record hashes for every file in one directory tree"),
        ("check", "Recheck a saved inventory against the specified directory"),
        ("compare", "Compare the Neo4j CSV exports of two builds"),
    ]:
        cmd = commands.add_parser(name, help=description, description=description)
        cmd.add_argument(
            "--work",
            type=Path,
            default=os.getenv("WORK"),
            help="External workspace (default: $WORK)",
        )
        if name == "compare":
            cmd.add_argument("a", type=Path)
            cmd.add_argument("b", type=Path)
            cmd.add_argument(
                "--expected-adapters",
                type=int,
                help="Require this many completed adapters per build",
            )
        else:
            cmd.add_argument(
                "--input",
                type=Path,
                default=os.getenv("INPUT") if name in ("audit", "verify") else None,
                required=name in ("inventory", "check"),
                help="Input folder (audit and verify default to $INPUT)",
            )
            if name in ("audit", "verify"):
                cmd.add_argument(
                    "--manifest",
                    type=Path,
                    help="Defaults to $WORK/manifests/download_manifest.json",
                )
            if name == "verify":
                cmd.add_argument(
                    "--snapshot",
                    type=Path,
                    help="Copy listed files into a NEW directory while verifying",
                )
            if name == "check":
                cmd.add_argument("inventory", type=Path)
    return root


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if args.work is None:
        cli.error("Set WORK or pass --work")
    if args.command != "compare" and not args.input:
        cli.error("Set INPUT or pass --input")
    work = args.work.resolve()
    if hasattr(args, "manifest") and args.manifest is None:
        args.manifest = work / "manifests" / "download_manifest.json"
    reports = (work / "reports").resolve()
    roots = [args.a, args.b] if args.command == "compare" else [args.input]
    if any(reports.is_relative_to(p.resolve()) for p in roots):
        cli.error("Use a workspace with reports outside the input and graph folders")
    reports.mkdir(parents=True, exist_ok=True)
    prefix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + args.command + "-"
    report = Path(tempfile.mkdtemp(prefix=prefix, dir=reports))
    print(f"Report directory: {report}", flush=True)
    try:
        summary = (compare.run if args.command == "compare" else inputs.run)(
            args, report
        )
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        (report / "error.txt").write_text(str(exc) + "\n")
        return 2
    summary["command"] = args.command
    result = json.dumps(summary, indent=2, sort_keys=True, ensure_ascii=False)
    (report / "summary.json").write_text(result + "\n")
    print(result)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
