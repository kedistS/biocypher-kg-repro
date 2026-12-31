"""Preserve a failed build using only the already recorded validation evidence."""

import io
import json
import shutil
from contextlib import redirect_stdout
from unittest.mock import patch

from kg_repro import cache, inputs, preserve
from tests.test_validate import ExportFixture


class PreservationTests(ExportFixture):
    def setUp(self):
        super().setUp()
        self.edges.write_text(self.header + self.row)
        self.edges.with_suffix(".cypher").write_text("match (n) return n")
        self.invoke(code=1)
        initial = self.work / "reports/previous-inventory-01"
        initial.mkdir()
        shutil.copyfile(self.inventory, initial / "inventory.json")
        self.dest = self.work / "evidence/hsa-01/A"
        self.addCleanup(self.restore)

    def restore(self):
        if self.dest.is_dir():
            self.dest.chmod(0o700)
            for p in self.dest.rglob("*"):
                if p.is_dir():
                    p.chmod(0o700)

    def test_preserves_failure_and_only_copies_affected_csv(self):
        sources = cache.inventory(self.root)
        real = inputs.read_stable

        def small_only(path, *args, **kwargs):
            self.assertNotEqual(path, self.nodes)
            self.assertNotEqual(path, self.shared / "file")
            return real(path, *args, **kwargs)

        log = io.StringIO()
        with patch.object(inputs, "read_stable", small_only), redirect_stdout(log):
            self.assertEqual(
                preserve.main(
                    ["--work", str(self.work), "--label", "A", "--missing-edges", "1"]
                ),
                0,
            )
        self.assertIn('"evidence_verified": true', log.getvalue())
        self.assertEqual(cache.inventory(self.root), sources)
        record = preserve.read(self.dest / "evidence.json")
        self.assertIs(record["validation_passed"], False)
        self.assertEqual(record["missing_edges"], 1)
        self.assertEqual(record["validation_csv_hashes"], 2)
        self.assertEqual(
            record["copied_and_verified_csvs"], ["links/edges_gene_links_gene.csv"]
        )
        self.assertFalse(
            (self.dest / "export" / self.nodes.relative_to(self.output)).exists()
        )
        self.assertEqual(
            (self.dest / "baseline/inventory.json").read_bytes(),
            self.inventory.read_bytes(),
        )
        self.assertTrue(
            (self.dest / "export/links/edges_gene_links_gene.cypher").exists()
        )
        for p in [self.dest, *self.dest.rglob("*")]:
            self.assertEqual(p.stat().st_mode & 0o222, 0)
        for line in (self.dest / "SHA256SUMS").read_text().splitlines():
            digest, rel = line.split("  ", 1)
            self.assertEqual(inputs.read_stable(self.dest / rel), digest)
        self.edges.write_text(self.header)
        self.assertEqual(
            (self.dest / "export/links/edges_gene_links_gene.csv").read_text(),
            self.header + self.row,
        )
        with self.assertRaisesRegex(ValueError, "already exists"):
            preserve.preserve(self.work, "hsa-01", "A", 1)

    def test_no_bundle_when_shortfall_is_wrong(self):
        with self.assertRaisesRegex(ValueError, "Found 0"):
            preserve.preserve(self.work, "hsa-01", "A", 2)
        self.assertFalse(self.dest.exists())

    def test_no_bundle_when_affected_file_changed_without_size_change(self):
        self.edges.write_text(self.header + self.row.replace("links", "other"))
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            preserve.preserve(self.work, "hsa-01", "A", 1)
        self.assertFalse(self.dest.exists())
        self.assertEqual(list(self.dest.parent.iterdir()), [])

    def test_changed_configuration_stops_capture(self):
        (self.base / cache.CFG).write_text("changed")
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            preserve.preserve(self.work, "hsa-01", "A", 1)
        self.assertFalse(self.dest.exists())

    def test_reject_inconsistent_breakdown(self):
        (self.report / "directories.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, "Directory differences"):
            preserve.preserve(self.work, "hsa-01", "A", 1)

    def test_select_specific_report_only_when_needed(self):
        shutil.copytree(self.report, self.work / "reports/validate-A-extra")
        with self.assertRaisesRegex(ValueError, "Found 2"):
            preserve.preserve(self.work, "hsa-01", "A", 1)
        preserve.preserve(self.work, "hsa-01", "A", 1, self.report)
        self.assertEqual(
            json.loads((self.dest / "evidence.json").read_text())["validation_report"],
            str(self.report),
        )
