"""The workflow tests substitute the Linux namespace runner and use no network."""

import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kg_repro import cache


class CacheTests(unittest.TestCase):
    def setUp(self):
        mute = patch("kg_repro.cache.print")
        mute.start()
        self.addCleanup(mute.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.top = Path(temp.name)
        self.kg = self.top / "repo"
        self.root = self.top / "work"
        self.base = self.root / "inputs"
        self.shared = self.top / "shared"
        self.shared.mkdir()
        self.kg.mkdir()
        (self.kg / "config").mkdir()
        for f in ("pyproject.toml", "uv.lock", "config/config.yaml"):
            (self.kg / f).write_text("demo")
        for name in cache.MAPPINGS:
            p = self.kg / cache.AUX / name
            p.parent.mkdir(parents=True, exist_ok=True)
            for suffix in ("_mapping.pkl", "_version.json"):
                p.with_name(p.name + suffix).write_bytes(b"sample")
        for name in (
            "hsa/sample_dbsnp/dbsnp_mapping.db",
            "hsa/dbsnp/rsids_map/common/dbsnp_mapping.db",
        ):
            p = self.kg / cache.AUX / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"skip")
        cache.copy_small(self.kg, self.base)
        self.source = self.top / "ontology_source"
        self.source.mkdir()
        self.owl, self.meta = cache.pair(self.source, "bto")
        self.owl.write_bytes(b"fake-ontology")
        self.meta.write_text(
            json.dumps(
                dict(
                    date="2024-01-01",
                    hash=hashlib.md5(
                        self.owl.read_bytes(), usedforsecurity=False
                    ).hexdigest(),
                )
            )
        )
        self.adapter = {
            "module": "fake",
            "args": {"cache_dir": "./ontology_dataset_cache", "ontology": "bto"},
        }
        self.plan = {"node": self.adapter, "edges": self.adapter}
        mock = patch.object(cache, "config", return_value=self.plan)
        mock.start()
        self.addCleanup(mock.stop)
        self.addCleanup(self.restore_modes)

    def restore_modes(self):
        self.base.chmod(0o700)
        for path in self.base.rglob("*"):
            if path.is_dir():
                path.chmod(0o700)

    def stage(self):
        cache.import_cached(self.base, self.source, ["bto"])

    def test_separate_files_and_no_dbsnp(self):
        self.assertFalse(any("dbsnp" in key for key in cache.tree(self.base)))
        self.assertTrue(
            (
                self.base
                / cache.AUX
                / "mmu/biomart_ensembl/biomart_mmusculus_mapping.pkl"
            ).is_file()
        )
        self.stage()
        self.assertFalse(self.owl.samefile(self.base / cache.OWL / "bto.owl"))
        self.owl.write_bytes(b"new ontology")
        self.stage()
        self.assertEqual(
            (self.base / cache.OWL / "bto.owl").read_bytes(), b"fake-ontology"
        )

    def test_deduplicates_and_detects_bad_pairs(self):
        report = cache.status(self.base)
        self.assertEqual(report["ontology_adapters"], 2)
        self.assertEqual(report["required_ontologies"], 1)
        self.assertEqual(report["missing_ontologies"], ["bto"])
        self.owl.write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.stage()

    def test_missing_cache_stops_offline_probe(self):
        with patch.object(cache, "execute") as execute:
            with self.assertRaisesRegex(ValueError, "Incomplete ontology"):
                cache.freeze(self.root, self.kg, self.shared)
            execute.assert_not_called()

    def test_reject_unexpected_cache_path(self):
        self.adapter["args"]["cache_dir"] = "../untracked"
        with self.assertRaisesRegex(ValueError, "cache path"):
            cache.status(self.base)

    def test_cached_ontology_never_fetched(self):
        self.stage()
        with patch.object(cache, "execute") as execute:
            cache.prepare_missing(self.kg, self.base, self.root)
            execute.assert_not_called()

    def test_missing_isolation_never_launches(self):
        self.stage()
        with (
            patch.object(cache.shutil, "which", return_value=None),
            patch.object(cache, "execute") as execute,
        ):
            with self.assertRaisesRegex(ValueError, "bubblewrap"):
                cache.freeze(self.root, self.kg, self.shared)
            execute.assert_not_called()
        self.assertFalse((self.root / "frozen.json").exists())

    def test_log_must_prove_cache_use(self):
        log = self.root / "test.log"
        for text in [
            "No cached mapping available.",
            "Downloading ontology from URL",
            "Loaded 42 nodes",
            "Caching ontology to file",
        ]:
            log.write_text(text)
            with self.assertRaises(ValueError):
                cache.ensure_loaded(log, {"bto"})

    def test_independent_copies_and_integrity(self):
        first = cache.new_job(self.root / "runs", self.base)
        second = cache.new_job(self.root / "runs", self.base)
        full = Path(cache.AUX) / "hsa/hgnc/hgnc_mapping.pkl"
        self.assertFalse((first / full).samefile(second / full))
        (first / full).chmod(0o600)
        (first / full).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            cache.check_aux(self.base, first)
        cache.check_aux(self.base, second)

    def test_freeze_and_offline_build_contract(self):
        self.stage()
        db = self.shared / "dbsnp/rsids_map/common/dbsnp_mapping.db"
        db.parent.mkdir(parents=True)
        db.touch()
        commands = []

        def fake(command, cwd, log):
            commands.append(command)
            self.assertIn("--unshare-net", command)
            self.assertIn(str(self.base / cache.OWL), command)
            self.assertEqual(log.parent, cwd)
            log.write_text(
                "Using cached ontology from ./ontology_dataset_cache/bto.owl\n"
            )
            if "--output-dir" in command:
                self.assertIn(str(db.parent.parent), command)
                self.assertIn(str(self.shared), command)
                self.assertIn(str(cwd / cache.AUX), command)
                Path(command[-1], "graph_info.json").write_text("{}")

        with (
            patch.object(cache, "isolation", return_value=["bwrap", "--unshare-net"]),
            patch.object(cache, "execute", side_effect=fake),
        ):
            cache.freeze(self.root, self.kg, self.shared)
            cache.check_frozen(self.root)
            self.assertFalse(self.base.stat().st_mode & stat.S_IWUSR)
            for label in ["A", "B"]:
                cache.build(self.root, self.kg, self.shared, label)
            with self.assertRaisesRegex(ValueError, "Existing output"):
                cache.build(self.root, self.kg, self.shared, "A")
        self.assertEqual(len(commands), 3)
        file = self.base / cache.OWL / "bto.owl"
        os.chmod(file, 0o600)
        file.write_bytes(b"bad")
        with self.assertRaisesRegex(ValueError, "changed"):
            cache.check_frozen(self.root)
