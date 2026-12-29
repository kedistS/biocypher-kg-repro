"""Stage small HSA dependencies once, then validate and run offline on Linux."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from .inputs import read_stable, tree

OWL = "ontology_dataset_cache"
AUX = "aux_files"
CFG = "config/hsa/hsa_adapters_config.yaml"
CATLAS = "hsa/catlas/catlas_ccre_label_map.pkl"
GO_FILES = {
    "hsa/go_subontology/go_subontology_mapping.pkl",
    "hsa/go_subontology/go_subontology_version.json",
}
MAPPINGS = (
    "hsa/ensembl_uniprot/ensembl_uniprot",
    "hsa/entrez_ensembl/entrez_ensembl",
    "hsa/hgnc/hgnc",
    "mmu/biomart_ensembl/biomart_mmusculus",
    "rno/biomart_ensembl/biomart_rnorvegicus",
)


def config(base):
    try:
        import yaml
    except ImportError:
        raise ValueError(
            'Use "$KG/.venv/bin/python" to load the KG configuration'
        ) from None
    data = yaml.safe_load((base / CFG).read_text())
    return {key: block["adapter"] for key, block in data.items() if key != "input_dir"}


def requirements(adapters):
    ontologies = {}
    required = set()
    total = 0
    for label, adapter in adapters.items():
        args = adapter.get("args") or {}
        name = args.get("ontology")
        if name:
            if not re.fullmatch("[a-zA-Z0-9_-]+", name) or Path(
                args.get("cache_dir", "")
            ) != Path(OWL):
                raise ValueError(f"Unsupported ontology or cache path: {label}")
            total += 1
            ontologies.setdefault(name, adapter)
        for value in args.values():
            if isinstance(value, str) and value.startswith(
                ("./aux_files/", "aux_files/")
            ):
                p = Path(value).relative_to(AUX)
                if ".." in p.parts:
                    raise ValueError(f"Unsafe path: {value}")
                required.add(p.as_posix())
    if not ontologies:
        raise ValueError("No ontology adapters found in the full human configuration")
    for prefix in MAPPINGS:
        required.update([prefix + "_mapping.pkl", prefix + "_version.json"])
    return ontologies, total, required


def pair(cache, name):
    return cache / f"{name}.owl", cache / f"{name}_meta.json"


def validate_pair(cache, name):
    owl, meta = pair(cache, name)
    if not owl.is_file() or not meta.is_file() or not owl.stat().st_size:
        raise ValueError(f"Missing or incomplete cache for {name} in {cache}")
    record = json.loads(meta.read_text())
    if not isinstance(record, dict) or not isinstance(record.get("date"), str):
        raise ValueError(f"Missing metadata date: {meta}")
    datetime.fromisoformat(record["date"])
    # Check the existing upstream cache field. The seal separately records SHA-256.
    digest = hashlib.md5(usedforsecurity=False)
    with owl.open("rb") as f:
        while chunk := f.read(4 * 1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != record.get("hash"):
        raise ValueError(f"Cache content does not match {meta.name}")
    return record


def small_files(kg, folder):
    for rel in tree(kg / folder):
        p = Path(rel)
        if p.name.endswith((".tmp", ".lock", ".pyc")) or "__pycache__" in p.parts:
            continue
        if folder == AUX and (
            "dbsnp" in rel.lower() or p.suffix in {".db", ".sqlite", ".sqlite3"}
        ):
            continue
        yield rel


def copy_small(kg, base):
    base.mkdir(mode=0o700, parents=True)
    for folder in ("config", AUX):
        for p in small_files(kg, folder):
            read_stable(kg / folder / p, base / folder / p)
    (base / OWL).mkdir()
    for file in ("pyproject.toml", "uv.lock"):
        read_stable(kg / file, base / file)


def import_cached(base, source, names):
    """Reuse complete pairs. Never overwrite a staged version."""
    if not source.is_dir():
        return
    for name in names:
        a, b = pair(source, name)
        if any(p.exists() for p in pair(base / OWL, name)):
            continue
        if a.is_file() and b.is_file():
            validate_pair(source, name)
            for p in (a, b):
                read_stable(p, base / OWL / p.name)


def missing_mappings(base, required):
    return [
        rel
        for rel in sorted(required)
        if not (base / AUX / rel).is_file() or not (base / AUX / rel).stat().st_size
    ]


def status(base):
    ontologies, total, required = requirements(config(base))
    complete = []
    missing = []
    partial = []
    for name in sorted(ontologies):
        files = pair(base / OWL, name)
        if all(p.is_file() for p in files):
            validate_pair(base / OWL, name)
            complete.append(name)
        elif any(p.exists() for p in files):
            partial.append(name)
        else:
            missing.append(name)
    return {
        "directory": str(base),
        "ontology_adapters": total,
        "required_ontologies": len(ontologies),
        "cached": complete,
        "missing_ontologies": missing,
        "incomplete_pairs": partial,
        "missing_mappings": missing_mappings(base, required),
    }


def isolation():
    tool = shutil.which("bwrap")
    if not tool:
        raise ValueError(
            "Offline validation needs bubblewrap (bwrap) on the Linux build host"
        )
    flags = [
        tool,
        "--die-with-parent",
        "--unshare-net",
        "--unshare-pid",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
    ]
    result = subprocess.run(flags + ["--", "/bin/true"], capture_output=True, text=True)
    if result.returncode:
        raise ValueError("Cannot isolate network: " + result.stderr.strip())
    return flags


def offline_prefix(job, base):
    """The writable scratch directory contains config, logs and lock files only during probes."""
    flags = isolation() + [
        "--bind",
        str(job),
        str(job),
        "--chdir",
        str(job),
        "--ro-bind",
        str(base / OWL),
        str(job / OWL),
    ]
    for key in ("HOME", "TMPDIR", "XDG_CACHE_HOME"):
        flags += ["--setenv", key, str(job / "tmp")]
    return flags


def new_job(parent, base, *, derive_go=False):
    parent.mkdir(parents=True, exist_ok=True)
    job = Path(tempfile.mkdtemp(prefix="job-", dir=parent))
    (job / "tmp").mkdir()
    (job / OWL).mkdir()
    for folder in (AUX, "config"):
        # The offline probe must generate a fresh GO mapping, never fall back
        # to read-only files from a different ontology release.
        ignore = (
            shutil.ignore_patterns(*(Path(p).name for p in GO_FILES))
            if folder == AUX and derive_go
            else None
        )
        shutil.copytree(base / folder, job / folder, ignore=ignore)
        # Make only private working directories writable for lock files and temporary schemas.
        for path in [job / folder, *(job / folder).rglob("*")]:
            if path.is_dir():
                path.chmod(0o700)
    return job


def readonly_mappings(job):
    """Bind data read-only, with empty, writable files just for processor locks."""
    aux = job / AUX
    flags = ["--ro-bind", str(aux), str(aux)]
    locks = job / "locks"
    locks.mkdir()
    for number, mapping in enumerate(sorted(aux.rglob("*_mapping.pkl"))):
        private = locks / str(number)
        target = mapping.with_suffix(".lock")
        private.touch(exist_ok=False)
        target.touch(exist_ok=False)
        flags.extend(["--bind", str(private), str(target)])
    return flags


def inventory(base):
    return {rel: read_stable(base / rel) for rel in sorted(tree(base))}


def save(path, data):
    with path.open("x") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")


def check_auxiliary(root):
    manifest = root / "auxiliary.json"
    data = json.loads(manifest.read_text())
    actual = inventory(root / "inputs" / AUX)
    expected = data["sha256"]
    changed = sorted(
        rel
        for rel in (actual.keys() | expected.keys()) - set(data["deferred"])
        if actual.get(rel) != expected.get(rel)
    )
    if changed:
        raise ValueError(f"Frozen auxiliary files changed: {changed}")
    return data


def freeze_auxiliary(root, kg, inputs):
    """Pin independent mappings without loading or downloading any ontology."""
    base = root / "inputs"
    aux = base / AUX
    manifest = root / "auxiliary.json"
    if not manifest.exists():
        ontologies, _, required = requirements(config(base))
        deferred = GO_FILES.copy() if "go" in ontologies else set()
        if CATLAS in required and not (aux / CATLAS).exists():
            deferred.add(CATLAS)
        missing = missing_mappings(base, required - deferred)
        if missing:
            raise ValueError(f"Missing or empty mapping files: {missing}")
        for prefix in MAPPINGS:
            metadata = json.loads((aux / (prefix + "_version.json")).read_text())
            if (
                not isinstance(metadata, dict)
                or metadata.get("processor") != Path(prefix).name
                or not isinstance(metadata.get("entries"), int)
                or metadata["entries"] <= 0
            ):
                raise ValueError(f"Invalid or empty mapping metadata: {prefix}")
        digests = {k: v for k, v in inventory(aux).items() if k not in deferred}
        source = {
            p: read_stable(kg / AUX / p)
            for p in small_files(kg, AUX)
            if p not in deferred
        }
        if not digests or digests != source:
            raise ValueError(
                "Mapping source differs from staged copy. Use a new --name."
            )
        # Only the two derived maps need writable parent directories until
        # the final offline freeze. All existing files are read-only.
        parents = {(aux / rel).parent for rel in deferred}
        for folder in parents:
            folder.mkdir(parents=True, exist_ok=True)
        for path in [*aux.rglob("*"), aux]:
            if path.is_dir():
                path.chmod(0o700 if path in parents else 0o500)
            else:
                if path.stat().st_nlink != 1:
                    raise ValueError(f"Refuse a shared hard link in the cache: {path}")
                path.chmod(0o400)
        save(manifest, {"sha256": digests, "deferred": sorted(deferred)})
        manifest.chmod(0o400)
    data = check_auxiliary(root)
    result = {
        "directory": str(aux),
        "manifest": str(manifest),
        "frozen_files": len(data["sha256"]),
        "deferred": data["deferred"],
        "ok": True,
    }
    if CATLAS in data["deferred"]:
        result["catlas_master_available"] = (
            inputs / "catlasv1/cCRE_hg38.tsv.gz"
        ).is_file()
    return result


def execute(command, job, log):
    """Keep full logs local. Print no potentially sensitive adapter URLs."""
    print(f"Log: {log}", flush=True)
    with log.open("xb") as output:
        result = subprocess.run(
            command, cwd=job, stdout=output, stderr=subprocess.STDOUT
        )
    if result.returncode:
        raise ValueError(f"Command exited {result.returncode}. Inspect {log}")


def worker(kg, adapter):
    return [
        str(kg / ".venv/bin/python"),
        "-IBu",
        str(Path(__file__).with_name("_ontology.py").resolve()),
        str(kg),
        json.dumps(adapter),
    ]


def prepare_missing(kg, base, root):
    summary = status(base)
    if summary["incomplete_pairs"]:
        raise ValueError(
            f"Review incomplete cache pairs: {summary['incomplete_pairs']}"
        )
    adapters, _, _ = requirements(config(base))
    # A fresh Python process per ontology releases the parsed graph promptly.
    failed = []
    for name in summary["missing_ontologies"]:
        print(f"Fetching missing ontology {name}", flush=True)
        scratch = Path(tempfile.mkdtemp(prefix=f"fetch-{name}-", dir=root))
        try:
            execute(worker(kg, adapters[name]), scratch, scratch / "fetch.log")
            validate_pair(scratch / OWL, name)
        except (OSError, ValueError) as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            failed.append(name)
            continue
        for src in pair(scratch / OWL, name):
            # Keep existing files if a concurrent request populated the cache.
            read_stable(src, base / OWL / src.name)
            src.unlink()
    if failed:
        raise ValueError(
            f"Missing ontologies after preparation: {failed}. See the individual fetch logs."
        )


def ensure_loaded(log, names):
    used = set()
    with log.open(errors="replace") as f:
        for line in f:
            if any(
                msg in line
                for msg in (
                    "Downloading ontology from ",
                    "No cached mapping available",
                    "Caching ontology to ",
                )
            ):
                raise ValueError(f"Cache miss or refresh in {log}")
            marker = "Using cached ontology from "
            if marker in line:
                used.add(Path(line.split(marker, 1)[1].strip()).stem)
    if set(names) - used:
        raise ValueError(
            f"No cache load evidence in {log} for {sorted(set(names) - used)}"
        )


def freeze(root, kg, inputs):
    base = root / "inputs"
    summary = status(base)
    if summary["missing_ontologies"] or summary["incomplete_pairs"]:
        raise ValueError(
            "Incomplete ontology cache. Run status and supply the missing pairs first."
        )
    if set(summary["missing_mappings"]) - {CATLAS}:
        raise ValueError(f"Missing required mappings: {summary['missing_mappings']}")
    adapters, _, _ = requirements(config(base))
    job = new_job(root / "probes", base, derive_go="go" in adapters)
    prefix = offline_prefix(job, base) + ["--"]
    if CATLAS in summary["missing_mappings"]:
        master = inputs / "catlasv1/cCRE_hg38.tsv.gz"
        if not master.is_file():
            raise ValueError(
                f"No CATlas mapping or local source at {master}. Supply the mapping in {base / AUX / CATLAS} first."
            )
        execute(
            prefix
            + [
                str(kg / ".venv/bin/python"),
                "-B",
                str(kg / "scripts/create_catlas_ccre_label_map.py"),
                str(master),
                str(job / AUX / CATLAS),
            ],
            job,
            job / "catlas.log",
        )
        read_stable(job / AUX / CATLAS, base / AUX / CATLAS)
    for name, adapter in adapters.items():
        print(f"Testing {name} offline", flush=True)
        log = job / (name + ".log")
        execute(prefix + worker(kg, adapter) + ["--derive-go"], job, log)
        ensure_loaded(log, [name])
    if "go" in adapters:
        for suffix in ("mapping.pkl", "version.json"):
            rel = f"hsa/go_subontology/go_subontology_{suffix}"
            dest = base / AUX / rel
            temp = job / ("go_" + suffix)
            read_stable(job / AUX / rel, temp)
            dest.parent.mkdir(exist_ok=True, parents=True)
            temp.replace(dest)
    if status(base)["missing_mappings"]:
        raise ValueError("Incomplete mappings after preparation.")
    if (root / "auxiliary.json").exists():
        check_auxiliary(root)
    contents = inventory(base)
    for path in base.rglob("*"):
        if path.is_file() and path.stat().st_nlink != 1:
            raise ValueError(f"Refuse a shared hard link in the cache: {path}")
    for path in base.rglob("*"):
        path.chmod(0o500 if path.is_dir() else 0o400)
    base.chmod(0o500)
    save(root / "frozen.json", contents)
    (root / "frozen.json").chmod(0o400)
    print(f"Frozen {len(contents)} files. No measured build was started.")


def check_frozen(root):
    if not (root / "frozen.json").is_file():
        raise ValueError("Run freeze first")
    if inventory(root / "inputs") != json.loads((root / "frozen.json").read_text()):
        raise ValueError(
            "The frozen cache or configuration changed. Do not use this snapshot."
        )


def check_aux(base, job):
    master = inventory(base / AUX)
    observed = inventory(job / AUX)
    extra_lock_files = {
        p
        for p in observed.keys() - master.keys()
        if p.endswith("_mapping.lock") and (job / AUX / p).stat().st_size == 0
    }
    changed = {
        p for p in master.keys() | observed.keys() if master.get(p) != observed.get(p)
    } - extra_lock_files
    if changed:
        raise ValueError(f"Working mapping inputs changed: {sorted(changed)}")


def build(root, kg, inputs, label):
    """One fresh KG process, with the staged ontology tree and a private mapping copy."""
    check_frozen(root)
    base = root / "inputs"
    dataset = inputs / "dbsnp/rsids_map"
    if not (dataset / "common/dbsnp_mapping.db").is_file():
        raise ValueError(f"Missing common dbSNP database in {dataset}")
    target = root / "builds" / label
    if target.exists():
        raise ValueError(f"Existing output: {target}. Use a fresh run label.")
    job = new_job(root / "runs", base)
    prefix = offline_prefix(job, base)
    check_aux(base, job)
    target.mkdir(mode=0o700, parents=True)
    command = (
        prefix
        + readonly_mappings(job)
        + [
            "--ro-bind",
            str(inputs),
            str(inputs),
            "--bind",
            str(target),
            str(target),
            "--",
            str(kg / ".venv/bin/python"),
            "-Bu",
            str(kg / "create_knowledge_graph.py"),
            "--species",
            "hsa",
            "--dataset",
            "full",
            "--input-dir",
            str(inputs),
            "--dbsnp-cache-root",
            str(dataset),
            "--dbsnp-variant",
            "common",
            "--writer-type",
            "neo4j",
            "--max-workers",
            "1",
            "--no-checkpoint",
            "--no-generate-data-source-schemas",
            "--output-dir",
            str(target),
        ]
    )
    log = job / "build.log"
    save(job / "command.json", command)
    execute(command, job, log)
    ensure_loaded(log, requirements(config(base))[0])
    check_aux(base, job)
    check_frozen(root)
    if not (target / "graph_info.json").is_file():
        raise ValueError(f"No graph_info.json in {target}")
    save(job / "cache-check.json", {"ok": True, "output": str(target)})
    print(f"Cache checks passed for {target}")


def revision(kg):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(kg), *args], text=True).strip()

    if git(
        "status",
        "--porcelain",
        "--",
        "create_knowledge_graph.py",
        "biocypher_metta",
        "biocypher_dataset_downloader",
        "config",
        "scripts/create_catlas_ccre_label_map.py",
        "uv.lock",
        "pyproject.toml",
    ):
        raise ValueError("Use a clean KG code and config checkout.")
    return git("rev-parse", "HEAD")


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m kg_repro.cache", description=__doc__
    )
    parser.add_argument(
        "action",
        choices=("freeze-aux", "prepare", "status", "fetch", "freeze", "build"),
    )
    parser.add_argument("--name", default="hsa-01")
    parser.add_argument(
        "--ontology-dir",
        type=Path,
        help="Existing trusted cache to reuse during preparation",
    )
    parser.add_argument(
        "--label",
        help="New output label for the explicit build action, for example A or B",
    )
    args = parser.parse_args(argv)
    if args.action == "build" and not args.label:
        parser.error("A build requires --label")
    if args.ontology_dir and args.action != "prepare":
        parser.error("--ontology-dir applies to prepare only")
    for value in [args.name, args.label or "x"]:
        if not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", value):
            parser.error("Use simple names, without path separators")
    try:
        for key in ("WORK", "KG", "INPUT"):
            if not os.getenv(key):
                parser.error(f"Set {key} first")
        work, kg, inputs = [
            Path(os.environ[k]).resolve(strict=True) for k in ("WORK", "KG", "INPUT")
        ]
        if not (kg / ".venv/bin/python").is_file() or not (kg / CFG).is_file():
            raise ValueError(
                "Expected the BioCypher KG checkout with uv sync --locked completed"
            )
        root = (work / "caches" / args.name).resolve()
        if not root.is_relative_to(work) or any(
            root.is_relative_to(p) or p.is_relative_to(root) for p in (inputs, kg)
        ):
            raise ValueError("Keep caches outside the KG checkout and shared inputs")
        base = root / "inputs"
        print(f"Workspace: {root}", flush=True)
        info = {"kg": str(kg), "commit": revision(kg), "shared_input": str(inputs)}
        if args.action in ("freeze-aux", "prepare") and not root.exists():
            root.mkdir(mode=0o700, parents=True)
            copy_small(kg, base)
            save(root / "origin.json", info)
        if base.is_symlink() or not base.is_dir():
            raise ValueError("Prepare a fresh cache directory first")
        tree(base)
        if json.loads((root / "origin.json").read_text()) != info:
            raise ValueError(
                "Checkout, revision or shared input changed. Use a new --name."
            )
        sealed = (root / "frozen.json").exists()
        if args.action in ("freeze-aux", "prepare", "fetch", "freeze") and sealed:
            raise ValueError("Already frozen. Use status or choose a new --name.")
        if args.action == "freeze-aux":
            print(json.dumps(freeze_auxiliary(root, kg, inputs), indent=2))
            return 0
        if (root / "auxiliary.json").exists():
            check_auxiliary(root)
        if args.action == "prepare":
            source = args.ontology_dir or kg / OWL
            if args.ontology_dir and not source.is_dir():
                raise ValueError(f"No cache directory at {source}")
            import_cached(base, source, requirements(config(base))[0])
        if args.action == "fetch":
            prepare_missing(kg, base, root)
        if args.action == "freeze":
            freeze(root, kg, inputs)
        if args.action == "build":
            build(root, kg, inputs, args.label)
        if args.action in ("prepare", "fetch", "status"):
            if sealed:
                check_frozen(root)
            summary = status(base)
            summary["frozen"] = sealed
            summary["catlas_master_available"] = (
                inputs / "catlasv1/cCRE_hg38.tsv.gz"
            ).is_file()
            try:
                isolation()
                summary["offline_support"] = "ready"
            except ValueError as exc:
                summary["offline_support"] = str(exc)
            print(json.dumps(summary, indent=2))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
