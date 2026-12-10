from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing

from deploy.inspect_report_coverage import OPS_TABLES, inspect_database


class ReportCoverageTest(unittest.TestCase):
    def test_missing_file_is_not_created(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ops.db"
            self.assertEqual(inspect_database(path, OPS_TABLES), {"status": "missing_database"})
            self.assertFalse(path.exists())

    def test_distinguishes_missing_empty_and_populated_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ops.db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE complaint_month (month TEXT);
                    INSERT INTO complaint_month VALUES ('2026-10'), ('2026-11');
                    CREATE TABLE winit_stock (day TEXT);
                    CREATE TABLE winit_age (legacy_day TEXT);
                    CREATE TABLE winit_package (tracking TEXT);
                    INSERT INTO winit_package VALUES ('private-example');
                """)
            report = inspect_database(path, OPS_TABLES)["tables"]
            self.assertEqual(report["complaint_month"], {
                "status": "present", "rows": 2, "column": "month", "first": "2026-10", "last": "2026-11",
            })
            self.assertEqual(report["winit_stock"]["status"], "empty")
            self.assertEqual(report["winit_age"]["status"], "missing_column")
            self.assertEqual(report["winit_fee"]["status"], "missing_table")
            self.assertEqual(report["winit_package"], {"status": "present", "rows": 1})
