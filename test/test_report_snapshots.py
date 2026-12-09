from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import core, report_snapshots


class ReportSnapshotsTest(unittest.TestCase):
    def test_published_artifact_requires_the_same_facts_generation(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            stage = folder / "stage.duckdb"
            live = folder / "live.duckdb"
            with patch.object(core, "DUCK_DB", live):
                report_snapshots.directory().mkdir()
                report = report_snapshots.TRACK
                target = report_snapshots._staged(stage, report)
                target.write_bytes(b"derived")
                stage.write_bytes(b"facts")
                generation = core.snapshot_key(stage)
                stage.replace(live)
                report_snapshots.publish(stage, {report: "rules-v1"}, generation)
                current = core.snapshot_key()
                self.assertEqual(report_snapshots.path_for(current, report, "rules-v1").read_bytes(), b"derived")
                self.assertFalse(report_snapshots.path_for(current, report, "rules-v2").exists())

                target.write_bytes(b"stale")
                live.write_bytes(b"facts changed")
                report_snapshots.publish(stage, {report: "rules-v1"}, generation)
                self.assertFalse(report_snapshots.path_for(core.snapshot_key(), report, "rules-v1").exists())


if __name__ == "__main__":
    unittest.main()
