from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import duckdb
from fastapi import Response

from app import core, fee_snapshot, fulfillment_costs, winit, winit_analysis, winit_sync, yunexpress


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

    def test_outbound_count_tracks_orders_across_days_and_preserves_zero(self):
        client = winit_sync.WinitClient({})
        with patch.object(client, "get", side_effect=[
            {"total": 1, "list": [{"documentNo": "A", "packageList": [{"trackingNos": ["1", "2"]}]}]},
            {"total": 1, "list": [{"documentNo": "B"}]},
            {"total": 0, "list": []},
        ]) as get:
            self.assertEqual(winit_sync.sync_outbounds(client, [date(2026, 2, 13), date(2026, 3, 9)]), 2)
            self.assertEqual(get.call_args.args[1]["pageSize"], 50)
            self.assertEqual(winit_sync.sync_outbounds(client, [date(2026, 3, 10)]), 0)
        winit_sync.record_periodic_start("outbounds")
        winit_sync.record_periodic_finish("outbounds", "ok", 21600, 0)
        with core.ops() as db:
            self.assertEqual(db.execute("SELECT success_rows FROM winit_periodic_sync").fetchone()[0], 0)

    def test_periodic_store_migrates_without_losing_last_success(self):
        with core.ops() as db:
            db.execute("DROP TABLE winit_periodic_sync")
            db.execute("CREATE TABLE winit_periodic_sync(dataset PRIMARY KEY, started_at, succeeded_at, next_at, status)")
            db.execute("INSERT INTO winit_periodic_sync VALUES ('fees','a','b','c','ok')")
        winit.init_store()
        winit.init_store()
        with core.ops() as db:
            row = db.execute("SELECT succeeded_at,success_rows FROM winit_periodic_sync").fetchone()
            self.assertEqual(tuple(row), ("b", None))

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
        winit_sync.record_periodic_finish("fees", "ok", 900, 42)
        winit_sync.record_periodic_start("fees")
        winit_sync.record_periodic_finish("fees", "retrying", 120, None)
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
        self.assertEqual(fees["lastSuccessRows"], 42)
        self.assertEqual((history["completed"], history["rows"]), (1, 8))
        self.assertEqual(report["age"], {"date": "2026-12-05", "rows": 1, "warehouses": 1})
        self.assertEqual(response.headers["cache-control"], "private, no-store")

    def test_fee_analysis_uses_signed_amounts_and_a_single_currency(self):
        with core.ops() as db:
            for key, day, currency, amount in [
                ("1", "2026-11-08", "USD", "4.1234"),
                ("2", "2026-11-08", "USD", "-0.12"),
                ("3", "2026-11-09", "USD", "2.00"),
                ("4", "2026-11-09", "CAD", "100"),
            ]:
                db.execute("INSERT INTO winit_fee VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (key, "WO1", "P1", "T1", "1000010", "尾程费用", amount, currency, day + " 12:00:00", 0))
            winit_sync.record_day(db, "fees", "2026-11-08", 2)
            winit_sync.record_day(db, "fees", "2026-11-09", 2)
            winit_sync.mark_success(db, "fees", "2026-11-09")
        with patch.object(core, "require_reader", return_value={"openTest": True}):
            data = winit_analysis.fees(None, Response(), None, None, 30, "USD", "", "", 1, 40)
        self.assertEqual((data["net"], data["shipping"], data["total"], data["orders"]), ("6.0034", "6.0034", 3, 1))
        self.assertIsNone(data["schedule"]["week"][0]["change"])

    def test_age_trend_uses_latest_snapshot_instead_of_summing_daily_stock(self):
        client = Mock()
        client.pages.side_effect = [
            [{"warehouseCode":"US01", "merchandiseCode":"A", "chargeDate":day, "merchandiseAge":age,
              "totalQty":qty, "totalPrice":"0.125", "currency":"USD"}]
            for day, age, qty in [("2026-11-08", 29, 3), ("2026-11-09", 31, 5)]
        ]
        winit_sync.sync_age(client, ["US01"], [date(2026, 11, 8), date(2026, 11, 9)])
        with patch.object(core, "require_reader", return_value={"openTest": True}):
            report = winit_analysis.age(None, Response(), None, None, 90, "", "", "", None)
        week = report["schedule"]["week"][0]
        self.assertEqual((week["amount"], week["units"], week["bands"], week["snapshotDay"]),
                         ("0.250", 5, [0, 5, 0, 0, 0], "2026-11-09"))

    def test_age_daily_rollups_backfill_and_refresh_with_the_inventory_snapshot(self):
        old, current = date(2026, 12, 5), date(2026, 12, 6)
        with core.ops() as db:
            db.executemany("INSERT INTO winit_age VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", [
                (str(old), "USWC2", "", "A", "Product", "BAR-A", "", 30, 9, "0.019", "USD", 0),
                (str(old), "USWC2", "", "A", "Product", "BAR-A", "", 30, 1, "0.013", "USD", 0),
                (str(old), "USWC2", "", "A", "Product", "BAR-A", "", 30, -9, "-0.019", "USD", 1),
                (str(current), "USKY3", "", "B", "", "", "", 90, 50, "1.01", "USD", 0),
            ])
            winit_sync.mark_success(db, "age", current)
        winit.warm_age_daily()
        with patch.object(core, "require_reader", return_value={"openTest": True}):
            stock = winit.inventory(None, Response(), "age", "", "", None, 1, 40, days=90)
            self.assertEqual([(r["warehouse"], r["rows"], r["lastDate"]) for r in stock["warehouses"]],
                             [("USKY3", 1, str(current)), ("USWC2", 0, str(old))])
            selection = winit.inventory(None, Response(), "age", "", "USWC2", None, 1, 40, days=90)
            self.assertEqual((selection["date"], selection["distribution"]), (str(old), [10, 0, 0, 0, 0]))
            def trend(search):
                return winit_analysis.age(None, Response(), None, None, 90, "USWC2", search, "USD", 0)
            initial = trend("")
            self.assertEqual(initial, trend("BAR-A"))
            old_day, newest_day = initial["schedule"]["day"]
            self.assertEqual((old_day["amount"], old_day["units"]), ("0.032", 10))
            self.assertEqual((newest_day["amount"], newest_day["units"]), (None, None))

            client = Mock()
            client.pages.return_value = [{"warehouseCode":"USWC2", "merchandiseCode":"A", "chargeDate":str(old),
                                           "merchandiseAge":30, "totalQty":2, "totalPrice":"0.004", "currency":"USD"}]
            winit_sync.sync_age(client, ["USWC2"], [old])
            refreshed = trend("")["schedule"]["day"][0]
            self.assertEqual((refreshed["amount"], refreshed["units"]), ("0.004", 2))

    def test_channel_unit_price_compares_complete_adjacent_periods_with_billed_samples(self):
        counts = {date(2025, 1, 5): 10, date(2025, 2, 12): 20, date(2025, 4, 1): 30,
                  date(2025, 5, 1): 40}
        amounts = dict(zip(counts, map(Decimal, ("20", "60", "30", "90"))))
        billed = dict(zip(counts, (4, 10, 5, 9)))
        schedule = winit_analysis.period_series(min(counts), max(counts), amounts, set())
        fulfillment_costs.add_fee_prices(schedule, counts, billed, ("2025-01-01", "2025-05-15", "", ""))
        january, february, march, april, may = schedule["month"]
        self.assertEqual((january["orders"], january["billed"], january["average"]), (10, 4, "5"))
        self.assertEqual((february["average"], february["averageDelta"], february["averageChange"]), ("6", "1", 20.0))
        self.assertIsNone(march["average"])
        self.assertIsNone(april["averageChange"])
        self.assertTrue(may["pricePartial"])
        self.assertEqual(may["average"], "10")
        self.assertIsNone(may["averageChange"])

    def test_fee_item_average_counts_each_billed_order_once_across_currencies(self):
        with duckdb.connect() as con:
            con.execute("""CREATE TABLE scoped_orders AS SELECT order_no, 'GOFO' AS channel,
                DATE '2026-11-14' AS order_day FROM (VALUES ('F1'),('F2'),('F3'),('F4')) AS t(order_no)""")
            con.execute("""CREATE TABLE matched_fees AS SELECT *, DATE '2026-11-14' AS order_day FROM (VALUES
                ('F1','delivery','派送费','USD',10.00), ('F1','delivery','派送费','CNY',6.55),
                ('F1','delivery','派送费','USD',-2.00), ('F2','delivery','派送费','USD',7.00),
                ('F3','delivery','派送费','EUR',100.00), ('F2','handling','处理费','USD',3.00)
            ) AS t(order_no,charge,name,currency,amount)""")
            *_, trend = fulfillment_costs.fee_trends(con, "", [], "", ("", "", "", ""))
            *_, filtered = fulfillment_costs.fee_trends(con, " WHERE charge=?", ["handling"], "", ("", "", "", ""))

        rows = {entry["code"]: entry for entry in trend["breakdown"]}
        delivery = rows["delivery"]
        self.assertEqual((Decimal(delivery["amount"]), delivery["billed"], Decimal(delivery["average"])), (16, 2, 8))
        handling = rows["handling"]
        self.assertEqual((handling["billed"], Decimal(handling["average"])), (1, 3))
        self.assertEqual(filtered["breakdown"], [rows["handling"]])

    def test_channel_costs_count_unconnected_orders_and_join_both_fee_sources(self):
        facts = """(SELECT * FROM (VALUES
            ('F1','T1','T1','USKY3-WINIT','P1','WF5','GOFO','WINIT', TIMESTAMP '2026-11-14'),
            ('F2','T2','T2','XC01','P1','直邮','USPS','3PE', TIMESTAMP '2026-11-14'),
            ('F3','T3','T3','XC01','P1','DHL','DHL','DHL', TIMESTAMP '2026-11-14'),
            ('F4','T4','T4','XC01','P1','云途','YunExpress','Yun Express', TIMESTAMP '2026-11-14'))
            AS f(履约单号,单号归一,快递单号,仓库,平台,当前渠道,C端承运商,物流商,签出时间))"""
        with core.ops() as db:
            db.execute("INSERT INTO winit_fee VALUES (?,?,?,?,?,?,?,?,?,?)",
                       ("W1", "WO1", "", "T1", "1000010", "万邑通派送费", "3.12", "USD", "2026-11-15", 0))
            db.execute("""INSERT INTO fulfillment_fee_ledger(source,id,order_no,charge,name,amount,currency,charged_at)
                          VALUES ('3PE','R1','F2','last_mile','派送费','4.38','USD','2026-11-15')""")
            db.execute("""INSERT INTO fulfillment_fee_ledger(source,id,order_no,charge,name,amount,currency,charged_at)
                          VALUES ('yunexpress','Y1','F4','freight','速递运费','90.00','CNY','2026-11-15'),
                                 ('3PE','R2','F2','extra','杂费','20.00','CNY','2026-11-15')""")
        with (
            patch.object(core, "require_reader", return_value={"openTest": True}),
            patch.object(core, "duck", side_effect=duckdb.connect),
            patch.object(core, "order_facts", return_value=facts),
            patch.object(core, "active_facts", side_effect=lambda source: source),
        ):
            data = fulfillment_costs.analysis(None, Response(), currency="USD", charge="", q="", channel_key="", page=1, size=40)
            all_fees = fulfillment_costs.analysis(None, Response(), currency="all", charge="", q="", channel_key="", page=1, size=40)
            yun = fulfillment_costs.analysis(None, Response(), currency="all", charge="", q="", channel_key="YunExpress", page=1, size=40)
            drawer = winit.order_fees("F2", None, Response())
        self.assertEqual((data["orders"], data["billed"], Decimal(data["net"])), (4, 2, Decimal("7.50")))
        channels = {row["key"]: row for row in data["channels"]}
        self.assertEqual((channels["DHL"]["orders"], channels["DHL"]["billed"], channels["DHL"]["amount"]), (1, 0, None))
        self.assertEqual({row["order_no"] for row in data["rows"]}, {"F1", "F2"})
        self.assertEqual(drawer["totals"], {"CNY": "20.00", "USD": "4.38"})
        self.assertEqual((all_fees["billed"], all_fees["total"]), (3, 4))
        self.assertEqual({code: Decimal(value["net"]) for code, value in all_fees["byCurrency"].items()},
                         {"CNY": Decimal("110"), "USD": Decimal("7.50")})
        self.assertEqual(Decimal(all_fees["byCurrency"]["CNY"]["average"]), Decimal("55"))
        exact_usd = Decimal("7.50") + Decimal("110") / Decimal("6.55")
        self.assertEqual(Decimal(all_fees["usd"]["net"]), exact_usd)
        self.assertEqual(Decimal(all_fees["usd"]["average"]), exact_usd / 3)
        self.assertEqual(set(all_fees["trends"]), {"CNY", "USD"})
        self.assertEqual((yun["orders"], yun["billed"], yun["rows"][0]["source"]), (1, 1, "yunexpress"))

    def test_fee_paging_reuses_prefetch_only_for_the_same_scope_and_data(self):
        state = {"revision": 1}
        scopes = []

        def build(condition, args, basis, dimension, groups, currency, charge,
                  channel_key, price_filter, ledger_only, page, size):
            scopes.append((state["revision"], currency, ledger_only, page))
            rows = [{"id": number} for number in range(250)]
            result = {"status": "ready", "total": len(rows), "page": page, "currency": currency,
                      "rows": rows[(page - 1) * size:page * size]}
            if not ledger_only:
                offset = ((page - 1) * size // fulfillment_costs.LEDGER_PREFETCH) * fulfillment_costs.LEDGER_PREFETCH
                result.update(_prefetch=rows[offset:offset+fulfillment_costs.LEDGER_PREFETCH],
                              _prefetch_offset=offset, _ledger_version=f"{len(scopes):032x}")
            return result

        def request(page=1, currency="all", ledger_only=False, ledger_version=""):
            return fulfillment_costs.analysis(None, Response(), currency=currency, charge="", q="",
                                              channel_key="", page=page, size=40, ledger_only=ledger_only,
                                              ledger_version=ledger_version)

        with (
            patch.object(core, "require_reader", return_value={"openTest": True}),
            patch.object(fulfillment_costs, "fee_revision", side_effect=lambda: state["revision"]),
            patch.object(fulfillment_costs, "_report_cache", fulfillment_costs.FeeReportCache()),
            patch.object(fulfillment_costs, "_ledger_batches", fulfillment_costs.FeeReportCache()),
            patch.object(fulfillment_costs, "fee_report", side_effect=build),
        ):
            report = request()
            self.assertNotIn("_prefetch", report)
            self.assertEqual(request(page=2, ledger_only=True)["rows"][0]["id"], 40)
            request()
            self.assertEqual(scopes, [(1, "all", False, 1)])
            request(page=6, ledger_only=True)
            request(page=2, currency="USD", ledger_only=True)
            state["revision"] = 2
            request(page=2, ledger_only=True)
            self.assertEqual(request(page=2, ledger_only=True, ledger_version=report["ledgerVersion"])["rows"][0]["id"], 40)
            changed_batch = request(page=6, ledger_only=True, ledger_version=report["ledgerVersion"])
            self.assertNotEqual(changed_batch["ledgerVersion"], report["ledgerVersion"])
            self.assertEqual(changed_batch["rows"][0]["id"], 200)
            self.assertEqual(request(page=7, ledger_only=True, ledger_version=changed_batch["ledgerVersion"])["rows"][0]["id"], 240)
            changed_filter = request(page=2, currency="CAD", ledger_only=True, ledger_version=report["ledgerVersion"])
            self.assertNotEqual(changed_filter["ledgerVersion"], report["ledgerVersion"])
        self.assertEqual(scopes[1:], [(1, "all", True, 6), (1, "USD", True, 2), (2, "all", True, 2),
                                      (2, "all", False, 6), (2, "CAD", False, 2)])

    def test_fee_snapshot_uses_the_same_associations_and_ignores_a_previous_revision(self):
        facts = """(SELECT 'F1' AS 履约单号,'T1' AS 单号归一,'T1' AS 快递单号,
            'USKY3-WINIT' AS 仓库,'P1' AS 平台,'WF5' AS 当前渠道,'GOFO' AS C端承运商,
            'WINIT' AS 物流商,TIMESTAMP '2026-11-14' AS 签出时间)"""
        with core.ops() as db:
            db.execute("INSERT INTO winit_package VALUES ('WO1','P1','T1')")
            db.executemany("INSERT INTO winit_fee VALUES (?,?,?,?,?,?,?,?,?,?)", [
                ("one", "WO1", "P1", "T1", "1000010", "尾程费用", "3.12", "USD", "2026-11-15", 0),
                ("two", "WO1", "P1", "", "1000010", "尾程费用", "-0.12", "USD", "2026-11-15", 1),
            ])

        def report():
            result = fulfillment_costs.fee_report(
                "", [], "shipped", "lastmile", [], "all", "", "", ("", "", "", ""), False, 1, 40)
            result.pop("_ledger_version")
            return result

        with (
            patch.object(core, "duck", side_effect=duckdb.connect),
            patch.object(core, "order_facts", return_value=facts),
            patch.object(core, "active_facts", side_effect=lambda source: source),
            patch.object(fulfillment_costs, "materialize_matched_fees",
                         wraps=fulfillment_costs.materialize_matched_fees) as materialize,
        ):
            original = report()
            fee_snapshot.refresh()
            token = fee_snapshot.revisions()[0]
            self.assertTrue(fee_snapshot.snapshot_path(token).is_file())
            self.assertEqual(report(), original)
            self.assertEqual(len(materialize.call_args.args), 3)
            self.assertEqual(original["total"], 2)
            with core.ops() as db:
                db.execute("UPDATE winit_package SET tracking='T2' WHERE outbound='WO1'")
            self.assertNotEqual(fee_snapshot.revisions()[0], token)
            self.assertEqual(report()["total"], 1)
            self.assertEqual(len(materialize.call_args.args), 2)
            fee_snapshot.refresh()
            self.assertEqual(report()["total"], 1)
            self.assertEqual(len(materialize.call_args.args), 3)

    def test_fee_revision_changes_only_for_relevant_tables(self):
        fee_snapshot.refresh()
        with patch.object(core, "snapshot_key", return_value="orders"):
            original = fulfillment_costs.fee_revision()
            with core.ops() as db:
                db.execute("INSERT INTO winit_sync_state VALUES ('stock','2026-12-08',NULL,NULL)")
            self.assertEqual(fulfillment_costs.fee_revision(), original)
            with core.ops() as db:
                db.execute("""INSERT INTO fulfillment_fee_ledger(source,id,charge,name,amount,currency,charged_at)
                    VALUES ('yunexpress','one','freight','运费','4.50','USD','2026-12-08')""")
            billing = fulfillment_costs.fee_revision()
            self.assertNotEqual(billing, original)
            self.assertEqual(billing[2][0], original[2][0])
            with core.ops() as db:
                db.execute("INSERT INTO winit_package VALUES ('WO1','P1','T1')")
            self.assertNotEqual(fulfillment_costs.fee_revision(), billing)

    def test_yunexpress_refresh_replaces_fee_details_and_preserves_deduction_currency(self):
        tracking = "YT0123456789"
        shipped = date(2026, 12, 6)
        result = {"waybill_number": tracking, "transaction_date": "2026-12-06 15:00:00", "transaction_type": "N",
                  "fee_details": [{"fee_name": "速递运费", "amount": "3.00", "currency": "USD",
                                   "deduction_amount": "21.35", "deduction_currency": "RMB"},
                                  {"fee_name": "挂号费", "amount": "-1.25", "currency": "CNY"}]}
        yunexpress.save_check(tracking, shipped, yunexpress.ledger_entries(tracking, result), "paid")
        with core.ops() as db:
            entries = [tuple(row) for row in db.execute("SELECT amount,currency,adjustment FROM fulfillment_fee_ledger ORDER BY id")]
        self.assertEqual(entries, [("21.35", "CNY", 0), ("-1.25", "CNY", 1)])
        yunexpress.save_check(tracking, shipped, None, "pending")
        with core.ops() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM fulfillment_fee_ledger").fetchone()[0], 2)
        result["fee_details"].pop()
        for _ in range(2):
            yunexpress.save_check(tracking, shipped, yunexpress.ledger_entries(tracking, result), "paid")
        with core.ops() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM fulfillment_fee_ledger").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT status FROM yunexpress_fee_check").fetchone()[0], "paid")

    def test_yunexpress_does_not_treat_unbilled_waybills_as_a_batch_failure(self):
        client = yunexpress.Client({"appSecret": "test"})
        with patch.object(client, "access_token", return_value="test"), patch.object(
            client, "request", side_effect=yunexpress.YunResponseError(400, yunexpress.NOT_FOUND)
        ):
            self.assertIsNone(client.fees("YT0123456789"))


if __name__ == "__main__":
    unittest.main()
