"""One small offline export. No adapter runs or external datasets needed."""

import hashlib
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from kg_repro import cache, validate


class ExportFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.root = self.work / "caches/hsa-01"
        self.job = self.root / "runs/job-xyz"
        self.output = self.root / "builds/A"
        self.base = self.root / "inputs"
        self.shared = self.work / "shared"
        for folder in (self.job, self.output, self.shared, self.base / cache.AUX):
            folder.mkdir(parents=True)
        (self.shared / "file").write_bytes(b"abcd")
        cache.save(self.root / "origin.json", {"shared_input": str(self.shared)})
        self.inventory = self.work / "inventory.json"
        cache.save(
            self.inventory,
            {
                "schema": "kg-repro/1",
                "files": {
                    "file": {
                        "sha256": hashlib.sha256(b"abcd").hexdigest(),
                        "size_bytes": 4,
                    }
                },
            },
        )
        self.spec = {
            name: {
                "adapter": {"args": {"cache_dir": cache.OWL, "ontology": "go"}},
                "outdir": "nested/genes" if name == "genes" else "links",
                "nodes": name == "genes",
                "edges": name != "genes",
            }
            for name in ("genes", "a", "b")
        }
        config = self.base / cache.CFG
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps(self.spec))
        mock = patch.object(validate, "plan", return_value=self.spec)
        mock.start()
        self.addCleanup(mock.stop)
        (self.base / cache.AUX / "example").write_text("good")
        cache.save(self.root / "frozen.json", cache.inventory(self.base))
        for sub in (cache.AUX, "config"):
            shutil.copytree(self.base / sub, self.job / sub)
        cache.save(
            self.job / "command.json",
            ["bwrap", "--unshare-net", "--output-dir", str(self.output)],
        )
        cache.save(
            self.job / "cache-check.json", {"ok": True, "output": str(self.output)}
        )
        self.log = self.job / "build.log"
        self.log.write_text(
            "Using cached ontology from ./ontology_dataset_cache/go.owl\n"
            "ERROR -- hgnc: Error during update\nWARNING -- hgnc: Falling back to cached mapping.\n"
            "Not processed records: 3 out of 5 records\n"
            "INFO --   PIPELINE COMPLETE\nINFO --   Total nodes : 2\nINFO --   Total edges : 2\n"
        )
        self.nodes = self.output / "nested/genes/nodes_gene.csv"
        self.edges = self.output / "links/edges_gene_links_gene.csv"
        self.nodes.parent.mkdir(parents=True)
        self.edges.parent.mkdir()
        self.nodes.write_bytes(b'id|name\r\na|"two\nlines"\r\nb|"a|b"\r\n')
        self.header = "source_type|source_id|label|target_type|target_id\n"
        self.row = "gene|a|links|gene|b\n"
        self.edges.write_text(self.header + self.row * 2)
        self.meta = self.output / "graph_info.json"
        self.data = {
            "node_count": 2,
            "edge_count": 2,
            "adapter_counts": {
                "genes": {"nodes": 2, "edges": None, "complete": True},
                "a": {"nodes": None, "edges": 1, "complete": True},
                "b": {"nodes": None, "edges": 1, "complete": True},
            },
        }
        cache.save(self.meta, self.data)

    def invoke(self, code=0):
        reports = self.work / "reports"
        before = set(reports.glob("*"))
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            result = validate.main(
                [
                    "--work",
                    str(self.work),
                    "--label",
                    "A",
                    "--baseline",
                    str(self.inventory),
                ]
            )
        self.assertEqual(result, code, log.getvalue())
        (self.report,) = set(reports.glob("*")) - before
        return json.loads((self.report / "summary.json").read_text())


class ValidationTests(ExportFixture):
    def test_complete_build_with_fallback(self):
        before = cache.inventory(self.root)
        summary = self.invoke()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["log_review"]["cached_mapping_fallbacks"], 1)
        self.assertEqual(summary["log_review"]["unprocessed_record_reports"], 1)
        self.assertEqual(summary["completed"], 3)
        self.assertEqual(summary["csv_nodes"], 2)
        self.assertEqual(summary["csv_edges"], 2)
        self.assertEqual(summary["input_files_matched"], 1)
        self.assertEqual(cache.inventory(self.root), before)
        details = json.loads((self.report / "files.json").read_text())
        for rel, entry in details.items():
            self.assertEqual(
                entry["sha256"],
                hashlib.sha256((self.output / rel).read_bytes()).hexdigest(),
            )

    def test_digest_spanning_buffers(self):
        self.nodes.write_bytes(b"\xef\xbb\xbfid|name\r\n" + b"a|sample\r\n" * 200000)
        self.assertEqual(
            validate.scan(self.nodes, "node"),
            (200000, hashlib.sha256(self.nodes.read_bytes()).hexdigest()),
        )

    def test_overwritten_adapter_output(self):
        self.edges.write_text(self.header + self.row)
        result = self.invoke(1)
        self.assertIn(
            "links/edges: adapters emitted 2, CSV rows 1", str(result["first_issues"])
        )
        details = json.loads((self.report / "directories.json").read_text())
        links = next(row for row in details if row["kind"] == "edges")
        self.assertEqual(links["difference"], -1)
        self.assertEqual(links["adapters"], {"a": 1, "b": 1})

    def test_wrong_directory_preserves_global_count(self):
        self.edges.rename(self.output / "edges_gene_links_gene.csv")
        summary = self.invoke(1)
        self.assertEqual(summary["csv_edges"], 2)
        self.assertEqual(summary["issue_count"], 2)

    def test_wrong_names_or_incomplete_flags(self):
        counts = self.data["adapter_counts"]
        counts["wrong"] = counts.pop("a")
        counts["b"]["complete"] = False
        self.meta.write_text(json.dumps(self.data))
        errors = str(self.invoke(1)["first_issues"])
        self.assertIn("incomplete adapter b", errors)
        self.assertIn("unexpected ['wrong']", errors)

    def test_empty_adapter_for_review(self):
        counts = self.data["adapter_counts"]
        counts["a"]["edges"] = 0
        counts["b"]["edges"] = 2
        self.meta.write_text(json.dumps(self.data))
        self.assertEqual(self.invoke()["zero_outputs_for_review"], ["a/edges"])

    def test_bad_endpoint(self):
        self.edges.write_text(self.header + "gene||links|gene|b\n" + self.row)
        self.assertIn("malformed record", str(self.invoke(1)["first_issues"]))

    def test_changed_input(self):
        (self.shared / "file").write_bytes(b"efgh")
        result = self.invoke(1)
        self.assertEqual(result["input_files_matched"], 0)
        self.assertIn("Shared input mismatch", str(result["first_issues"]))

    def test_missing_receipt(self):
        (self.job / "cache-check.json").unlink()
        self.assertIn("cache-check.json", self.invoke(2)["stopped"])

    def test_cache_evidence_required(self):
        original = self.log.read_text()
        self.log.write_text(original.replace("Using cached", "Unrelated"))
        self.assertIn("cache load evidence", self.invoke(2)["stopped"])
        self.log.write_text(original.replace("Using cached", "Downloading"))
        self.assertIn("Cache miss or refresh", self.invoke(2)["stopped"])

    def test_changed_job_and_frozen_inputs(self):
        (self.job / cache.CFG).write_text("changed")
        self.assertIn("Job config", self.invoke(2)["stopped"])
        (self.base / cache.AUX / "example").write_text("bad")
        self.assertIn("frozen cache", self.invoke(2)["stopped"])

    def test_counts_compared_to_log(self):
        self.log.write_text(self.log.read_text().replace("edges : 2", "edges : 1,002"))
        self.assertIn("1002", str(self.invoke(1)["first_issues"]))
