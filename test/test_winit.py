from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi import Response

from app import core, winit, winit_sync


class WinitTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        storage = patch.object(core, "OPS_DB", Path(workspace.name) / "ops.db")
        storage.start()
        self.addCleanup(storage.stop)
        winit.init_store()

    def inventory(self, mode="stock", bucket=None):
        return winit.inventory(None, Response(), mode, "", "", bucket, 1, 40)

    def test_repeated_charges_are_deduplicated_and_shared_costs_stay_separate(self):
        client = Mock()
        client.pages.return_value = [{
            "id": str(key), "businessDocumentNo": "WO1", "trackingNo": tracking,
            "packageNo": package, "sourceAmt": amount, "sourceCurrency": currency,
            "docType": "1000810", "chargeCode": charge,
        } for key, tracking, package, amount, currency, charge in [
            (1, "A-1", "P1", "8.36", "USD", "1000010"),
            (2, "", "P1", "-0.25", "USD", "1000010"),
            (3, "", "P1", "2.50", "CAD", "1000914"),
            (4, "", "", "1.50", "USD", "1000914"),
            (5, "A2", "P2", "4.00", "USD", "1000010"),
            (6, "A1", "P1", "0.50", "USD", "1063247"),
        ]]
        with core.ops() as db:
            db.executemany("INSERT INTO winit_package VALUES (?,?,?)",
                           [("WO1", "P1", "A1"), ("WO1", "P2", "A2")])
        for _ in range(2):
            winit_sync.sync_fees(client, [date(2026, 12, 6)])
        with core.ops() as db:
            fees = winit.fees_for_tracking(db, "A1")
            self.assertEqual(fees["shipping"], {"USD": "8.61"})
            self.assertEqual(fees["totals"], {"USD": "8.61", "CAD": "2.50"})
            self.assertEqual(len(fees["rows"]), 5)
            self.assertEqual([r["amount"] for r in fees["rows"] if r["shared"]], ["1.50"])
            self.assertEqual(winit.fees_for_tracking(db, "A2")["totals"], {"USD": "4.00"})
            db.execute("INSERT INTO winit_package VALUES ('WO2','P3','A1')")
            self.assertEqual(winit.fees_for_tracking(db, "A1"), {"status": "ambiguous"})

    def test_preview_is_restricted_and_open_test_can_read_without_caching(self):
        with patch.object(core, "require_reader", return_value={"preview": True}), patch.object(core, "ops") as db:
            response = Response()
            self.assertEqual(winit.order_fees("TEST", None, response), {"status": "restricted"})
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertEqual(self.inventory(), {"status": "restricted"})
            self.assertEqual(self.inventory("age"), {"status": "restricted"})
            db.assert_not_called()
        with patch.object(core, "require_reader", return_value={"openTest": True}), patch.object(winit, "configured", return_value=True):
            response = Response()
            self.assertEqual(winit.inventory(None, response, "stock", "", "", None, 1, 40)["status"], "waiting")
            self.assertEqual(response.headers["cache-control"], "private, no-store")

    def test_empty_stock_refresh_is_distinct_from_previous_snapshot(self):
        client = Mock()
        client.pages.return_value = [{"productCode": "A", "warehouseCode": "US01", "inStockQty": "10"}]
        winit_sync.sync_stock(client, ["US01"], date(2026, 12, 5))
        client.pages.return_value = []
        winit_sync.sync_stock(client, ["US01"], date(2026, 12, 6))
        with patch.object(core, "require_reader", return_value={"username": "team"}):
            report = self.inventory()
        self.assertEqual((report["date"], report["total"]), ("2026-12-06", 0))

    def test_pagination_accepts_empty_stock_but_refuses_truncated_pages(self):
        client = winit_sync.WinitClient({})
        with patch.object(client, "get", return_value={"page": {"TotalRows": 0}, "list": None}):
            self.assertEqual(list(client.pages("stock", {}, "stock")), [])
        with patch.object(client, "get", side_effect=[
            {"page": {"TotalRows": 2, "NumRows": 1}, "list": [{"name": "one"}]},
            {"page": {"TotalRows": 0}, "list": None},
        ]):
            with self.assertRaisesRegex(ValueError, "分页记录不完整"):
                list(client.pages("stock", {}, "stock"))

    def test_age_bucket_and_totals_exclude_recalculations(self):
        client = Mock()
        client.pages.return_value = [
            {"warehouseCode": "US01", "merchandiseCode": "" if age == 75 else "A",
             "merchandiseBarcode": "TEST-BARCODE", "chargeDate": "2026-12-06",
             "merchandiseAge": age, "totalQty": units, "totalPrice": "0.0135",
             "currency": "USD", "recalcCompleteDate": recalc}
            for age, units, recalc in [(75, 9, None), (30, 3, None), (75, 9, "2026-12-06")]
        ]
        winit_sync.sync_age(client, ["US01"], [date(2026, 12, 6)])
        with patch.object(core, "require_reader", return_value={"username": "team"}):
            report = self.inventory("age", bucket=2)
        self.assertEqual(report["distribution"], [3, 0, 9, 0, 0])
        self.assertEqual(report["total"], 1)
        self.assertEqual(report["rows"][0]["barcode"], "TEST-BARCODE")
        self.assertEqual(report["rows"][0]["amount"], "0.0135")

    def test_history_resumes_by_day_and_counts_empty_success(self):
        winit_sync.queue_history(date(2026, 1, 1), date(2026, 6, 6))
        latest, second, *_ = winit_sync.pending_dates("fees")
        with core.ops() as db:
            winit_sync.record_day(db, "fees", latest, 0)
            winit_sync.record_day(db, "fees", second, None)
            winit_sync.record_day(db, "fees", latest, None)
        pending = winit_sync.pending_dates("fees")
        self.assertNotIn(latest, pending)
        self.assertNotIn(second, pending)
        state = next(row for row in winit_sync.history_progress() if row["dataset"] == "fees")
        self.assertEqual((state["completed"], state["retrying"], state["rows"]), (1, 1, 0))

    def test_sync_status_keeps_backfill_separate_from_periodic_success(self):
        winit_sync.queue_history(date(2026, 1, 1), date(2026, 6, 6))
        day = winit_sync.pending_dates("fees")[0]
        winit_sync.record_periodic_start("fees")
        winit_sync.record_periodic_finish("fees", "ok", 900)
        winit_sync.record_periodic_start("fees")
        with core.ops() as db:
            winit_sync.record_day(db, "fees", day, 8)
            db.execute("INSERT INTO winit_age VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                       ("2026-12-05", "US01", "", "A", "", "", "", 10, 3, "1", "USD", 0))
            winit_sync.mark_success(db, "age", "2026-12-05")
        with patch.object(core, "require_reader", return_value={"openTest": True}), patch.object(winit, "configured", return_value=True):
            response = Response()
            report = winit.sync_status(None, response)
        fees = next(row for row in report["schedule"] if row["dataset"] == "fees")
        history = next(row for row in report["history"] if row["dataset"] == "fees")
        self.assertEqual((fees["status"], fees["intervalMinutes"], fees["nextAt"]), ("running", 15, None))
        self.assertIsNotNone(fees["lastSuccessAt"])
        self.assertEqual((history["completed"], history["rows"]), (1, 8))
        self.assertEqual(report["age"], {"date": "2026-12-05", "rows": 1, "warehouses": 1})
        self.assertEqual(response.headers["cache-control"], "private, no-store")


if __name__ == "__main__":
    unittest.main()
