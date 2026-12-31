"""Exercise the focused replay on small local files, without a build host."""

import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kg_repro import cache, replay_uniprot as replay


class ReplayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.job = self.work / "job"
        self.job.mkdir()
        self.evidence = self.work / "evidence"
        self.evidence.mkdir()
        graph = {"node_count": 0, "edge_count": 7, "adapter_counts": {}}
        self.files = {}
        for adapter, (folder, target) in replay.TARGETS.items():
            rel = Path(replay.PREFIX) / folder / f"edges_protein_has_xref_{target}.csv"
            path = self.job / "export" / rel
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(
                "label|source_type|source_id|target_type|target_id\n"
                f"has_xref|protein|a|{target}|b\n"
            )
            path.with_suffix(".cypher").write_text(
                f"LOAD CSV FROM 'file:///{rel.as_posix()}'"
            )
            self.files[adapter] = path
            graph["adapter_counts"][adapter] = {
                "complete": True,
                "nodes": None,
                "edges": 1,
            }
            if not folder:
                old = self.evidence / "export" / rel
                old.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(path, old)
        cache.save(self.job / "export/graph_info.json", graph)
        cache.save(self.evidence / "export/graph_info.json", graph)
        cache.save(self.evidence / "evidence.json", {"missing_edges": 4})

    def test_expected_counts(self):
        result = replay.audit(self.job, self.evidence)
        self.assertEqual(
            (
                result["retained_edges"],
                result["recovered_edges"],
                result["total_edges"],
            ),
            (3, 4, 7),
        )

    def test_lost_file(self):
        self.files["uniprot_dbxref_bgee_gene"].unlink()
        with self.assertRaisesRegex(ValueError, "seven distinct"):
            replay.audit(self.job, self.evidence)

    def test_bad_import(self):
        self.files["uniprot_has_xref_cofactor"].with_suffix(".cypher").write_text(
            "wrong"
        )
        with self.assertRaisesRegex(ValueError, "Import script"):
            replay.audit(self.job, self.evidence)

    def test_changed_survivor_with_same_counts(self):
        path = self.files["uniprot_dbxref_ensembl_gene"]
        path.write_text(path.read_text().replace("|a|", "|c|"))
        with self.assertRaisesRegex(ValueError, "surviving Build A"):
            replay.audit(self.job, self.evidence)

    def test_extra_row(self):
        path = self.files["uniprot_has_xref_cofactor"]
        with path.open("a") as f:
            f.write("has_xref|protein|a|small_molecule|b\n")
        with self.assertRaisesRegex(ValueError, "CSV row count"):
            replay.audit(self.job, self.evidence)

    def test_evidence_digest(self):
        manifest = self.evidence / "SHA256SUMS"
        manifest.write_text(
            "".join(f"{v}  {k}\n" for k, v in cache.inventory(self.evidence).items())
        )
        self.assertEqual(
            replay.verify_evidence(self.evidence),
            hashlib.sha256(manifest.read_bytes()).hexdigest(),
        )
        (self.evidence / "evidence.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "preserved evidence"):
            replay.verify_evidence(self.evidence)

    def test_isolation_and_exact_selection(self):
        with (
            patch.object(
                cache, "offline_prefix", return_value=["bwrap", "--unshare-net"]
            ),
            patch.object(cache, "readonly_mappings", return_value=[]),
        ):
            args = replay.command(
                self.work / "kg", self.work / "data", self.work / "base", self.job
            )
        selected = [
            args[i + 1] for i, item in enumerate(args) if item == "--include-adapters"
        ]
        self.assertEqual(selected, list(replay.TARGETS))
        self.assertIn("--unshare-net", args)
        self.assertIn("--ro-bind", args)
        self.assertIn("--no-checkpoint", args)
        self.assertEqual(args[-1], str(self.job / "export"))
