"""Test the one-time A + replay vs B comparison without large graph inputs."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kg_repro import cache, inputs, preserve, reconcile, replay_uniprot as replay


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))
    return inputs.read_stable(path)


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        evidence = self.work / "evidence/hsa-01/A"
        source = self.work / "replays/hsa-01/uniprot/job-test"
        self.original = self.work / "caches/hsa-01/builds/A"
        root = self.work / "caches/hsa-02"
        job = root / "runs/job-b"
        self.output = root / "builds/B"
        self.validation = self.work / "reports/validate-B-example"
        self.report = self.work / "reports/reconcile"
        self.report.mkdir(parents=True)
        write(
            job / "command.json",
            ["bwrap", "--unshare-net", "--output-dir", str(self.output)],
        )
        config = write(job / cache.CFG, "config")
        write(source / cache.CFG, "config")
        meta = write(self.output / "graph_info.json", {})
        old, self.new, files = {}, {}, {}
        for name, (sub, target) in replay.TARGETS.items():
            path = (
                Path(replay.PREFIX) / sub / f"edges_protein_has_xref_{target}.csv"
            ).as_posix()
            digest = write(source / "export" / path, name)
            self.new[path] = {"sha256": digest, "rows": 1}
            files[name] = {**self.new[path], "csv": path}
            if not sub:
                old[path] = self.new[path]
        self.extra = files["uniprot_has_xref_cofactor"]["csv"]
        write(source / "files.json", files)
        data = "id|name\nA|a\nA|a\nB|b\n"
        old["nodes_gene.csv"] = {
            "rows": 3,
            "sha256": write(self.original / "nodes_gene.csv", data),
        }
        self.new["nodes_gene.csv"] = {
            "rows": 3,
            "sha256": write(self.output / "nodes_gene.csv", data),
        }
        for folder, entries, output in (
            (evidence / "validation", old, self.original),
            (self.validation, self.new, self.output),
        ):
            write(folder / "files.json", entries)
            write(folder / "adapters.json", {k: {"edges": 1} for k in replay.TARGETS})
            write(
                folder / "summary.json",
                {
                    "ok": output == self.output,
                    "output": str(output),
                    "job": str(job),
                    "logged_rows": {"edges": 7, "nodes": 3},
                    "csv_edges": len(entries) - 1,
                    "csv_nodes": 3,
                    "csv_files": len(entries),
                    "graph_info_sha256": meta,
                    "input_inventory_sha256": "a" * 64,
                    "input_files_matched": 4,
                    "cache_check": True,
                },
            )
        sums = "".join(preserve.checksum_lines(cache.inventory(evidence)))
        record = {
            "ok": True,
            "job": str(source),
            "recovered_edges": 4,
            "patch_sha256": "b" * 64,
            "evidence_sha256": write(evidence / "SHA256SUMS", sums),
        }
        write(source / "summary.json", record)
        write(
            root / "candidate.json",
            {"replay": record, "config_sha256": config, "patch_sha256": "b" * 64},
        )

    def check(self, normalize=False):
        write(self.validation / "files.json", self.new)
        return reconcile.run(self.work, self.report, normalize)

    def test_compare_validated_hashes_without_scanning_graphs(self):
        with patch("kg_repro.compare.normalized", side_effect=AssertionError):
            summary = self.check()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["file_counts"]["original"]["identical"], 4)
        self.assertEqual(summary["file_counts"]["replay"]["identical"], 7)
        self.assertEqual(summary["edge_delta"], 4)
        self.assertEqual(len(summary["added_files"]), 4)

    def test_matching_counts_can_hide_changed_recovered_edges(self):
        self.new[self.extra]["sha256"] = "c" * 64
        summary = self.check()
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["files_for_review"], [self.extra])

    def test_reports_replaced_path(self):
        self.new["other/edges_unrelated.csv"] = self.new.pop(self.extra)
        summary = self.check()
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["unexpected_files"], ["other/edges_unrelated.csv"])
        self.assertEqual(summary["files_for_review"], [self.extra])

    def test_reordered_rows(self):
        self.new["nodes_gene.csv"]["sha256"] = write(
            self.output / "nodes_gene.csv", "name|id\nb|B\na|A\na|A\n"
        )
        summary = self.check(True)
        self.assertTrue(summary["ok"])
        self.assertEqual(
            summary["file_counts"]["original"]["reordered_or_reformatted"], 1
        )

    def test_duplicate_counts_matter(self):
        self.new["nodes_gene.csv"]["sha256"] = write(
            self.output / "nodes_gene.csv", "id|name\nB|b\nA|a\nB|b\n"
        )
        summary = self.check(True)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["files_for_review"], ["nodes_gene.csv"])

    def test_mismatched_inventory(self):
        file = self.validation / "summary.json"
        write(file, {**replay.read(file), "input_inventory_sha256": "d" * 64})
        with self.assertRaisesRegex(ValueError, "verified inputs"):
            self.check()

    def test_do_not_normalize_changed_files(self):
        self.new["nodes_gene.csv"]["sha256"] = "d" * 64
        with self.assertRaisesRegex(ValueError, "changed since validation"):
            self.check(True)

    def test_different_adapter_counts(self):
        write(self.validation / "adapters.json", {})
        summary = self.check()
        self.assertFalse(summary["ok"])
        self.assertEqual(set(summary["changed_adapters"]), set(replay.TARGETS))
