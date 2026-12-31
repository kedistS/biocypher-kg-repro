"""The full candidate must be bound to a successful replay and a separate output."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kg_repro import cache, candidate, inputs, replay_uniprot as replay


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    cache.save(path, value)


class CandidateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.kg = self.work / "kg"
        self.kg.mkdir()
        self.shared = self.work / "data"
        self.source = self.work / "caches/hsa-01"
        self.target = self.work / "caches/hsa-02"
        self.job = self.work / "replays/hsa-01/uniprot/job-example"
        self.evidence = self.work / "evidence/hsa-01/A"
        self.check = self.evidence / "validation/input-check"
        for folder in (self.source / "inputs", self.job):
            path = folder / cache.CFG
            path.parent.mkdir(parents=True)
            path.write_text("new" if folder == self.job else "old")
        save(self.source / "inputs/aux_files/mapping.json", {"id": 1})
        origin = {
            "commit": "pinned",
            "kg": str(self.kg),
            "shared_input": str(self.shared),
        }
        for folder in (self.source, self.evidence / "baseline"):
            save(folder / "origin.json", origin)
            save(folder / "frozen.json", cache.inventory(self.source / "inputs"))
        save(self.shared / replay.DATA, [1])
        save(self.shared / "other", [2])
        records = {
            rel: {"size_bytes": (self.shared / rel).stat().st_size, "sha256": sha}
            for rel, sha in cache.inventory(self.shared).items()
        }
        save(self.check / "inventory.json", {"files": records})
        save(
            self.check / "summary.json",
            {
                "input": str(self.shared),
                "matched": len(records),
                "all_hashes_previously_known_and_matched": True,
            },
        )
        save(self.evidence / "validation/files.json", {"a.csv": {"bytes": 500}})
        save(
            self.evidence / "evidence.json",
            {"missing_edges": 4, "original_job": str(self.source / "runs/a")},
        )
        sums = self.evidence / "SHA256SUMS"
        sums.write_text(
            "".join(
                f"{sha}  {rel}\n" for rel, sha in cache.inventory(self.evidence).items()
            )
        )
        shutil.copyfile(replay.PATCH, self.job / replay.PATCH.name)
        save(
            self.job / "summary.json",
            {
                "ok": True,
                "commit": "pinned",
                "job": str(self.job),
                "adapters": 7,
                "csv_files": 7,
                "recovered_edges": 4,
                "patch_sha256": inputs.read_stable(replay.PATCH),
                "evidence_sha256": inputs.read_stable(sums),
                "input_sha256": records[replay.DATA]["sha256"],
            },
        )
        for obj, name, kwargs in (
            (cache, "revision", {"return_value": "pinned"}),
            (cache, "config", {"return_value": range(146)}),
            (cache, "isolation", {}),
            (replay, "apply_candidate", {"side_effect": self.apply}),
            (cache, "build", {}),
        ):
            mocked = patch.object(obj, name, **kwargs)
            self.addCleanup(mocked.stop)
            setattr(self, name, mocked.start())

    @staticmethod
    def apply(base):
        path = base / cache.CFG
        path.chmod(0o600)
        path.write_text("new")
        shutil.copyfile(replay.PATCH, base / replay.PATCH.name)

    def start(self, label="B"):
        candidate.run(self.kg, self.work, self.job.name, label)

    def test_stage_and_launch_from_identical_snapshot(self):
        before = cache.inventory(self.source)
        self.start(None)
        self.build.assert_not_called()
        self.start()
        self.apply_candidate.assert_called_once()
        self.build.assert_called_once_with(self.target, self.kg, self.shared, "B")
        self.assertEqual(cache.inventory(self.source), before)
        frozen = replay.read(self.target / "frozen.json")
        expected = replay.read(self.source / "frozen.json")
        expected[cache.CFG] = inputs.read_stable(self.job / cache.CFG)
        self.assertEqual(frozen, expected)
        self.assertFalse((self.target / "inputs" / cache.CFG).stat().st_mode & 0o222)

    def test_refuse_to_overwrite(self):
        (self.target / "builds/B").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.start()
        self.build.assert_not_called()

    def test_failed_replay(self):
        path = self.job / "summary.json"
        path.write_text(json.dumps({**replay.read(path), "ok": False}))
        with self.assertRaisesRegex(ValueError, "Replay does not match"):
            self.start()
        self.build.assert_not_called()

    def test_wrong_replayed_config_is_never_published(self):
        (self.job / cache.CFG).write_text("different")
        with self.assertRaisesRegex(ValueError, "Candidate differs"):
            self.start()
        self.assertFalse(self.target.exists())
        self.build.assert_not_called()

    def test_changed_snapshot_is_not_reused(self):
        self.start(None)
        config = self.target / "inputs" / cache.CFG
        config.chmod(0o600)
        config.write_text("changed")
        with self.assertRaisesRegex(ValueError, "frozen cache"):
            self.start()
        self.build.assert_not_called()

    def test_same_size_edit_with_no_prior_timestamp(self):
        data = self.shared / "other"
        data.write_text(data.read_text().replace("2", "3"))
        with self.assertRaisesRegex(ValueError, "Shared input changed"):
            self.start()
        self.build.assert_not_called()

    def test_uniprot_always_rehashed(self):
        data = self.shared / replay.DATA
        data.write_text(data.read_text().replace("1", "3"))
        with self.assertRaisesRegex(ValueError, "Shared input changed"):
            candidate.check_shared(self.shared, self.evidence, 2**63)

    def test_input_preflight_detects_size_change_and_added_file(self):
        (self.shared / "other").write_text("different size")
        with self.assertRaisesRegex(ValueError, "size changed"):
            candidate.check_shared(self.shared, self.evidence, 2**63)
        (self.shared / "extra").touch()
        with self.assertRaisesRegex(ValueError, "file list changed"):
            self.start()
        self.build.assert_not_called()
