import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from app.complaints import import_exports, read_exports, report


class ComplaintReportTest(unittest.TestCase):
    def connection(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        return db

    def test_import_uses_both_month_formats_and_rejects_mismatched_counts(self):
        with TemporaryDirectory() as path:
            summary = Path(path) / "summary.csv"
            tags = Path(path) / "tags.csv"
            summary.write_text("最终渠道,年月,发货单量,咨询量,负向反馈量\nA,2026-11,100,9,4\nB,2026-11,200,-,-\n",
                               encoding="utf-8-sig")
            header = "最终渠道,年月,问题标签,咨询量\n"
            tags.write_text(header + "A,Nov 2026,签收未收到,9\n", encoding="utf-8-sig")
            totals, labels = read_exports(summary, tags)
            self.assertEqual(totals[("2026-11", "B")], (200, None, None))
            self.assertEqual(labels[("2026-11", "A", "签收未收到")], 9)
            tags.write_text(header + "A,Nov 2026,签收未收到,8\n", encoding="utf-8-sig")
            with self.assertRaisesRegex(ValueError, "数量不一致"):
                read_exports(summary, tags)

    def test_rates_use_valid_cohorts_and_current_month_is_excluded_from_comparison(self):
        db = self.connection()
        with db:
            import_exports(db, {
                ("2026-10", "A"): (100, 10, 4),
                ("2026-11", "A"): (200, 10, 8),
                ("2026-11", "B"): (800, 8, None),
                ("2026-11", "C"): (100, None, None),
                ("2026-12", "A"): (50, 10, 10),
            }, {("2026-11", "A", "签收未收到"): 3, ("2026-11", "A", "查轨迹"): 7,
                ("2026-11", "B", "查轨迹"): 8})
            db.execute("UPDATE complaint_month SET imported_at='2026-12-08T00:00:00+00:00'")
        data = report(db, current_month="2026-12")
        november = data["monthly"][1]
        self.assertEqual((november["shipped"], november["consultationsRate"], november["negativeRate"]), (1100, 1.8, 4))
        self.assertEqual(data["comparison"], {"month": "2026-11", "consultationsRate": -8.2, "negativeRate": 0})
        self.assertTrue(data["monthly"][-1]["partial"])
        later = report(db, current_month="2027-01")
        self.assertTrue(later["monthly"][-1]["partial"])
        self.assertEqual(later["comparison"], data["comparison"])
        filtered = report(db, {"2026-11"}, {"A"}, "签收未收到", current_month="2026-12")
        self.assertEqual(filtered["summary"]["consultations"], 10)
        self.assertEqual(filtered["problems"]["rows"][0]["share"], 30)
        self.assertEqual(filtered["problems"]["trend"][0]["consultations"], 3)

    def test_reimport_replaces_only_the_included_month(self):
        db = self.connection()
        with db:
            import_exports(db, {("2026-10", "A"): (100, 4, 1), ("2026-11", "A"): (100, 7, 2)},
                           {("2026-10", "A", "原标签"): 4, ("2026-11", "A", "原标签"): 7})
        with db:
            import_exports(db, {("2026-11", "B"): (200, 8, 3)}, {("2026-11", "B", "新标签"): 8})
        data = report(db, current_month="2026-12")
        self.assertEqual(data["summary"]["consultations"], 12)
        self.assertEqual(data["problems"]["total"], 12)
        self.assertEqual([point["key"] for point in data["monthly"]], ["2026-10", "2026-11"])
        self.assertEqual(report(db, {"2026-11"})["problems"]["options"], ["新标签"])

    def test_channel_mom_uses_preceding_complete_month_even_when_unselected(self):
        db = self.connection()
        with db:
            import_exports(db, {
                ("2026-10", "A"): (100, 10, 2),
                ("2026-11", "A"): (200, 10, 6),
                ("2026-12", "A"): (100, 10, 10),
                ("2026-10", "B"): (50, 0, 0),
                ("2026-11", "B"): (50, None, None),
                ("2026-10", "C"): (60, 6, 2),
            }, {})
            db.execute("UPDATE complaint_month SET imported_at='2026-12-08T00:00:00+00:00'")
        compare = report(db, {"2026-11", "2026-12"}, current_month="2027-01")["negativeComparison"]
        self.assertEqual((compare["previousMonth"], compare["month"]), ("2026-10", "2026-11"))
        a, b, c = compare["rows"]
        self.assertEqual(a["before"], {"rate": 2, "shipped": 100, "negative": 2})
        self.assertEqual(a["after"], {"rate": 3, "shipped": 200, "negative": 6})
        self.assertEqual(a["change"], 1)
        self.assertEqual(b["before"]["rate"], 0)
        self.assertIsNone(b["change"])
        self.assertIsNone(c["after"]["shipped"])
        single_month = report(db, {"2026-11"}, {"A"}, current_month="2027-01")["negativeComparison"]
        self.assertEqual(single_month["rows"], [a])
        self.assertFalse(report(db, {"2026-10"}, current_month="2027-01")["negativeComparison"]["previousReady"])
        self.assertIsNone(report(db, {"2026-12"}, current_month="2027-01")["negativeComparison"]["month"])
