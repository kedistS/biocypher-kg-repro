import csv
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from kg_repro.__main__ import main


class Workspace(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.work = self.folder / "work"
        self.source = self.folder / "source"
        self.source.mkdir()
        env = patch.dict(os.environ, WORK=str(self.work), INPUT=str(self.source))
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, *argv, code=0):
        reports = self.work / "reports"
        old = set(reports.iterdir()) if reports.exists() else set()
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            status = main(list(map(str, argv)))
        self.assertEqual(code, status, log.getvalue())
        (self.report,) = set(reports.iterdir()) - old
        if code != 2:
            return json.loads((self.report / "summary.json").read_text())
        return log.getvalue()


class InputTests(Workspace):
    def setUp(self):
        super().setUp()
        self.manifest = self.work / "manifests" / "download_manifest.json"
        self.manifest.parent.mkdir(parents=True)
        self.data = self.source / "abc.txt"
        self.data.write_bytes(b"ABC")
        self.db = self.source / "cache.db"
        self.db.write_bytes(b"other")
        self.first = {
            "rel_path": "abc.txt",
            "sha256": hashlib.sha256(b"ABC").hexdigest(),
            "size_bytes": 3,
        }
        self.second = {"rel_path": "cache.db", "sha256": None, "size_bytes": 5}
        self.write()

    def write(self):
        self.manifest.write_text(
            json.dumps(
                {
                    "sources": {
                        "abc": {"files": [self.first]},
                        "dbsnp": {"files": [self.second]},
                        "empty": {"files": []},
                    }
                }
            )
        )

    def test_audit_separates_metadata_from_content(self):
        s = self.invoke("audit")
        self.assertEqual(
            [s[k] for k in ("unique_files", "hash_fields", "no_prior_hash")], [2, 1, 1]
        )
        self.assertFalse(s["content_checked"])
        self.assertEqual(s["empty_sources"], ["empty"])

    def test_verify_copy_then_recheck(self):
        dest = self.work / "snapshot"
        original = self.manifest.read_bytes()
        s = self.invoke("verify", "--snapshot", dest)
        self.assertEqual((s["matched"], s["baseline_only"]), (1, 1))
        self.assertEqual(original, self.manifest.read_bytes())
        inventory = self.report / "inventory.json"
        self.data.write_bytes(b"XYZ")
        self.assertTrue(self.invoke("check", inventory, "--input", dest)["ok"])
        self.assertIn("exists", self.invoke("verify", "--snapshot", dest, code=2))
        self.assertEqual((dest / "abc.txt").read_bytes(), b"ABC")

    def test_changed_bytes_with_same_size(self):
        self.data.write_bytes(b"XYZ")
        self.assertTrue(self.invoke("audit")["ok"])
        dest = self.work / "new"
        self.assertFalse(self.invoke("verify", "--snapshot", dest, code=1)["ok"])
        self.assertTrue((dest / ".incomplete").exists())
        self.assertFalse((self.report / "inventory.json").exists())

    def test_metadata_errors(self):
        self.db.unlink()
        self.data.write_bytes(b"X")
        self.assertEqual(self.invoke("audit", code=1)["files_with_issues"], 2)

    def test_bad_hash(self):
        self.second["sha256"] = "broken"
        self.write()
        self.assertEqual(self.invoke("verify", code=1)["files_with_issues"], 1)

    def test_mutating_input(self):
        from kg_repro.inputs import read_stable

        def replace(path, target):
            digest = read_stable(path, target)
            path.write_bytes(b"modified")
            return digest

        with patch("kg_repro.inputs.read_stable", replace):
            self.assertEqual(self.invoke("verify", code=1)["files_with_issues"], 2)

    def test_conflicting_records(self):
        self.second.update(self.first, size_bytes=13)
        self.write()
        self.assertIn("Conflicting", self.invoke("verify", code=2))

    def test_unsafe_paths(self):
        for rel in ("../no", "/tmp/no"):
            self.first["rel_path"] = rel
            self.write()
            self.assertIn("Unsafe", self.invoke("verify", code=2))
        self.first["rel_path"] = "abc.txt"
        self.write()
        self.db.unlink()
        self.db.symlink_to(self.manifest)
        self.assertIn("leaves", self.invoke("audit", code=2))

    def test_directory_inventory(self):
        self.invoke("inventory", "--input", self.source)
        inv = self.report / "inventory.json"
        self.invoke("check", inv, "--input", self.source)
        self.db.write_bytes(b"OTHER")
        (self.source / "new").touch()
        self.assertEqual(
            self.invoke("check", inv, "--input", self.source, code=1)[
                "files_with_issues"
            ],
            2,
        )


class GraphTests(Workspace):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.folder / "A", self.folder / "B"
        self.a.mkdir()
        self.nodes = "nodes_gene.csv"
        self.edges = "edges_gene_targets_gene.csv"
        self.rows = [["id", "name"], ["g1", "two|parts"], ["g2", "one\ntwo"]]
        self.links = [
            [
                "source_type",
                "source_id",
                "label",
                "target_type",
                "target_id",
                "evidence",
            ],
            ["gene", "g1", "targets", "gene", "g2", "p1"],
            ["gene", "g1", "targets", "gene", "g2", "p2"],
        ]
        self.write(self.a / self.nodes, self.rows)
        self.write(self.a / self.edges, self.links)
        self.meta = {
            "node_count": 2,
            "edge_count": 2,
            "adapter_counts": {
                "genes": {"nodes": 2, "edges": None, "complete": True},
                "targets": {"nodes": None, "edges": 2, "complete": True},
            },
        }
        (self.a / "graph_info.json").write_text(json.dumps(self.meta))
        shutil.copytree(self.a, self.b)

    @staticmethod
    def write(path, rows):
        with path.open("w", newline="") as fh:
            csv.writer(fh, delimiter="|").writerows(rows)

    def compare(self, *args, code=0):
        return self.invoke("compare", self.a, self.b, *args, code=code)

    def test_equal_files(self):
        self.assertEqual(
            self.compare("--expected-adapters", 2)["file_counts"], {"identical": 2}
        )

    def test_reorder(self):
        self.write(
            self.b / self.nodes,
            [row[::-1] for row in [self.rows[0], *self.rows[:0:-1]]],
        )
        self.assertEqual(self.compare()["file_counts"]["reordered_or_reformatted"], 1)

    def test_external_sort(self):
        rows = [self.rows[0]] + self.rows[1:] * 8
        for d, values in [(self.a, rows), (self.b, [rows[0], *rows[:0:-1]])]:
            self.write(d / self.nodes, values)
            self.meta["node_count"] = 16
            self.meta["adapter_counts"]["genes"]["nodes"] = 16
            (d / "graph_info.json").write_text(json.dumps(self.meta))
        with patch("kg_repro.compare.CHUNK", 2), patch("kg_repro.compare.FAN_IN", 2):
            self.assertTrue(self.compare()["ok"])

    def test_duplicate_substitution_with_equal_counts(self):
        self.write(self.b / self.edges, [self.links[0], self.links[1], self.links[1]])
        self.assertEqual(self.compare(code=1)["file_counts"]["changed"], 1)

    def test_endpoint_type_direction_and_property(self):
        for col in (0, 1, 2, 3, 4, 5):
            orig = self.links[1][col]
            self.links[1][col] = "new"
            self.write(self.b / self.edges, self.links)
            self.assertEqual(self.compare(code=1)["file_counts"]["changed"], 1)
            self.links[1][col] = orig

    def test_missing_file(self):
        (self.b / self.edges).unlink()
        self.assertEqual(self.compare(code=1)["file_counts"]["missing_b"], 1)

    def test_identical_loss_in_both_runs(self):
        for d in (self.a, self.b):
            self.write(d / self.nodes, self.rows[:2])
        self.assertEqual(len(self.compare(code=1)["integrity_issues"]), 2)

    def test_truncation_and_expected_adapters(self):
        self.compare("--expected-adapters", 3, code=1)
        self.meta["adapter_counts"]["genes"]["complete"] = False
        (self.b / "graph_info.json").write_text(json.dumps(self.meta))
        self.assertEqual(self.compare(code=1)["changed_adapters"], ["genes"])

    def test_dataset_version_change(self):
        self.meta["datasets"] = [{"name": "source1", "version": "v1"}]
        (self.a / "graph_info.json").write_text(json.dumps(self.meta))
        self.meta["datasets"][0]["imported_on"] = "tomorrow"
        (self.b / "graph_info.json").write_text(json.dumps(self.meta))
        self.compare()
        self.meta["datasets"][0]["version"] = "v2"
        (self.b / "graph_info.json").write_text(json.dumps(self.meta))
        self.assertEqual(self.compare(code=1)["changed_sources"], ["source1"])

    def test_bad_export_and_same_folder(self):
        self.invoke("compare", self.a, self.a, code=2)
        self.write(self.b / self.nodes, [["id", "name"], ["short"]])
        self.assertIn("malformed record", self.compare(code=2))
