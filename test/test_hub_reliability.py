"""Regression cases use synthetic order numbers and temporary databases only."""
import asyncio
from datetime import date, datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

import duckdb
from fastapi import Response

from app import core, fulfillment_costs as costs, hub_fees, hub_reconcile
from app import tracking_freshness, trajectory_export, winit, winit_sync, yunexpress, wms_fulfillment as wms
from app import wms_fulfillment_api as api
from app.ops_gateway import GatewayError


class Pages:
    def __init__(self, fault=""):
        self.fault = fault
        self.calls = 0

    async def call_tool(self, tool, query):
        page = query["pageNo"]
        self.calls += 1
        total = 2201 + int(self.fault == "growth" and page > 1)
        start = (page-1)*20
        rows = [dict(performOrderNo=str(i), platCode="shop", warehouseCode="X",
                     performOrderStateRemark="在途", createTime=1700000000000, signOffTime=1700000000100,
                     performDetails=[dict(skuCode="test", amount=1)])
                for i in range(start, min(total, start+20))]
        if self.fault == "duplicate" and page == 2:
            rows[0]["performOrderNo"] = "1"
        if self.fault == "drift" and page == 1 and self.calls > 1:
            rows.reverse()
        if self.fault == "missing" and page == 3:
            rows.pop()
        data = dict(totalCount=total, pageNo=page, records=rows)
        return SimpleNamespace(isError=False, structuredContent=dict(code="SUCCESS", data=data))


class HubReliabilityTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(core, "OPS_DB", Path(tmp.name)/"test.db"))
        winit.init_store()

    def dense(self, fault=""):
        return asyncio.run(wms.read_window(Pages(fault), 1700000000100, 1700000000100, "shipped", dense=True))

    def test_dense_same_instant(self):
        data = self.dense()
        def write(batch, **kwargs):
            self.assertLessEqual(len(batch), 200)
            return dict(read=len(batch), new=len(batch), verified=len(batch), updated=0)
        with patch.object(api, "apply", side_effect=write) as apply:
            self.assertEqual(api.commit_window(data, "test")["verified"], 2201)
            self.assertEqual(apply.call_count, 12)
        for fault in ("growth", "duplicate", "missing", "drift"):
            with self.subTest(fault=fault), self.assertRaises((GatewayError, ValueError)):
                self.dense(fault)

    def test_interrupted_chunk_keeps_cursor(self):
        batch = self.dense()
        previous = {"cursor_ms": 1700000000000}
        first = dict(read=200, new=200, updated=0, verified=200)
        with (patch.object(api, "progress_for", return_value=previous),
              patch.object(api, "event_window", AsyncMock(return_value=batch)),
              patch.object(api, "apply", side_effect=[first, RuntimeError()]),
              patch.object(api.hub_progress, "record") as record, self.assertRaises(RuntimeError)):
            asyncio.run(api.step("shipped", "test", 1700000600))
        record.assert_not_called()

    def test_winit_retry_is_per_day_and_atomic(self):
        def charge(key):
            return dict(id=key, docType="1000810", sourceAmt="-1.25", sourceCurrency="USD", isRebate="Y")
        first, second = date(2025, 4, 2), date(2025, 4, 3)
        client = Mock()
        client.pages.side_effect = [[charge("a"), charge("a")], [charge("b")]]
        with self.assertRaises(ValueError):
            winit_sync.sync_fees(client, [first, second], row_limit=100000)
        with core.ops() as db:
            self.assertEqual([tuple(r) for r in db.execute("SELECT id,amount,adjustment FROM winit_fee")],
                             [("b", "-1.25", 1)])
            self.assertEqual(db.execute("SELECT day FROM hub_fee_retry").fetchone()[0], str(first))
        client.pages.side_effect = [[charge("a"), dict(charge("b"), isDelete="Y")]]
        winit_sync.sync_fees(client, [], row_limit=100000)
        with core.ops() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM hub_fee_retry").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT id FROM winit_fee").fetchone()[0], "a")

    def test_yun_history_priority(self):
        db = duckdb.connect()
        db.execute("""CREATE TABLE fct_order AS SELECT 'YT'||i 单号归一,'YunExpress' 物流商,
                   '' 当前渠道,'' C端承运商,'完成' 状态,
                   current_date - IF(i=4,1,50) AS 签出时间 FROM range(5) t(i)""")
        with core.ops() as ops:
            ops.executemany("INSERT INTO yunexpress_fee_check VALUES(?,0,?,'paid')", [("YT2", 10), ("YT3", 300)])
            ops.execute("""INSERT INTO fulfillment_fee_ledger(source,id,tracking,charge,name,amount,currency,charged_at)
                           VALUES('yunexpress','a','YT1','','','1','USD','')""")
        with patch.object(core, "duck", return_value=db):
            rows = yunexpress.due_waybills(200, 10, recent_days=30, historical=True)
        self.assertEqual([r[0] for r in rows], ["YT0","YT2","YT1"])

    def test_home_scope(self):
        home = dict(status="ready", total=3, billingRanges=[])
        with (patch.object(core, "managed_hub_site", return_value=True),
              patch.object(core, "require_reader", return_value={}),
              patch.object(costs, "fee_revision", return_value=None),
              patch.object(hub_fees, "read", return_value=home),
              patch.object(costs, "fee_report", return_value={"total":1}) as compute):
            for q, expected in [("", 3), ("test", 1)]:
                result = costs.analysis(None, Response(), q=q, charge="", channel_key="", currency="all",
                                        page=1, size=40)
                self.assertEqual(result["total"], expected)
            compute.assert_called_once()

    def test_archived_duplicate_and_formula_protection(self):
        event = ("A", "B", datetime(2025, 4, 1), None, None, None, "InTransit", "", "=formula", "", "", "")
        rows = trajectory_export.track_rows([(*event,1), (*event,0)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][-1],"近期轨迹")
        from openpyxl import load_workbook
        from io import BytesIO
        sheet = load_workbook(BytesIO(trajectory_export.workbook(trajectory_export.HEADERS, rows))).active
        self.assertEqual((sheet["H2"].value, sheet["H2"].data_type), ("=formula", "s"))
        self.assertEqual(hub_reconcile.gaps(["2025-01-31","2025-02-02"]), ["2025-02-01"])

    def test_rotation_prioritises_a_missing_day_then_waits(self):
        with core.ops() as db:
            db.execute("""INSERT INTO winit_fee VALUES ('1','','','','a','a','1','USD','2025-03-01',0)""")
            winit_sync.record_day(db, "fees", date(2025,3,3), 1)
        self.assertEqual(winit_sync.historical_fee_day(date(2025,3,5)), [date(2025,3,2)])
        self.assertEqual(winit_sync.historical_fee_day(date(2025,3,5)), [])

    def test_historical_tracking_excludes_recent_terminal_and_recently_checked(self):
        with duckdb.connect() as db:
            db.execute("""CREATE TABLE fct_order AS SELECT i 履约单号,'NUMBER000'||i 单号归一,
                       'test' 物流商,'test' C端承运商, IF(i=4,'已取消','在途') 状态, IF(i=3,1,0) 已签收,
                       current_date - IF(i=1,1,200) AS 签出时间 FROM range(6) t(i)""")
            db.execute("CREATE TABLE trk_status(单号 VARCHAR,carrier INT,状态 VARCHAR,最新事件时间 TIMESTAMP)")
            db.execute("INSERT INTO trk_status VALUES ('NUMBER0002',1,'Delivered',current_date)")
            db.execute("CREATE TABLE trk_event AS SELECT 'NUMBER0002' 单号,1 运输商代码")
            db.execute("""CREATE TABLE trk_verification AS SELECT 'NUMBER0005' number,
                       current_date checked_at,current_date verified_at,'verified' outcome""")
            rows = tracking_freshness.candidates(db, 50, historical=True)
            self.assertEqual([r[0] for r in rows], ["NUMBER0000"])
