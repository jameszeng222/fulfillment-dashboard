import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import duckdb
from fastapi import Response

from app import core, fee_snapshot, fulfillment_costs as fc, winit, winit_sync, yunexpress


class Integrity(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(core, "OPS_DB", Path(tmp.name) / "ops.db"))
        self.enterContext(patch.object(core, "DUCK_DB", Path(tmp.name) / "facts.db"))
        self.enterContext(patch.object(core, "managed_hub_site", return_value=True))
        winit.init_store()
        with duckdb.connect(str(core.DUCK_DB)) as db:
            db.execute("""CREATE TABLE fct_order AS SELECT id AS 履约单号,t AS 单号归一,t AS 快递单号,
                CASE WHEN starts_with(t,'YT') THEN 'XC01' ELSE 'USKY3-WINIT' END AS 仓库,
                'Shop' AS 平台,'已签出' AS 状态,'云途' AS 当前渠道,'Test' AS C端承运商,'X' AS 物流商,
                TIMESTAMP '2026-12-11 18:20:00' AS 签出时间
                FROM (VALUES ('one','T1'),('two','T2'),('three','T3'),('four','T4'),
                    ('five','YT1'),('six','YT2'),('seven','YT3'),('eight','YT3')) t(id,t)""")
        with core.ops() as db:
            db.executemany("INSERT INTO winit_package VALUES (?,?,?)",
                           [('A','P','T1'),('B','P','T2'),('C','P','T3'),('C','P','X')])
            db.executemany("INSERT INTO winit_fee VALUES (?,?,?,?,?,?,?,?,?,?)", [
                ('old','A','P','ALT','fee','Fee','4','USD','2026-12-11',0),
                ('adj','A','P','ALT','fee','Fee','-1','USD','2026-12-12',1),
                ('multi','C','P','OTHER','fee','Fee','2','USD','2026-12-11',0)])
            winit_sync.record_day(db, "fees", date(2026,12,11), 2)
            db.execute("INSERT INTO yunexpress_fee_check VALUES ('YT1',0,1,'pending')")

    def report(self):
        return fc.fee_report(" AND o.签出时间 IS NOT NULL", [], "shipped", "lastmile", [], "all", "", "",
                             ("", "", "", ""), False, 1, 40, True)

    def test_reassociate_and_classify(self):
        for use_snapshot in (False, True):
            if use_snapshot:
                fee_snapshot.refresh()
            report = self.report()
            self.assertEqual(report["billed"], 1)
            self.assertEqual(report["total"], 2)
            self.assertEqual({r["order_no"] for r in report["rows"]}, {"one"})
            audit = {r["source"]: r for r in report["_fee_integrity"]}
            for key, expected in [("winit",[4,1,1,1,1,1]), ("yunexpress",[4,0,1,1,2,0])]:
                self.assertEqual([audit[key][k] for k in ("shipped","matched","pending","missing","conflict","redirected")],expected)
        with core.ops() as db, patch.object(winit, "active_tracking_numbers", return_value=set()):
            self.assertEqual(winit.fees_for_tracking(db,"T1")["totals"], {"USD":"3"})
            self.assertEqual(db.execute("SELECT tracking FROM winit_fee WHERE id='old'").fetchone()[0], "ALT")
        with duckdb.connect(str(core.DUCK_DB)) as db:
            db.execute("UPDATE fct_order SET 单号归一='ALT' WHERE 履约单号='four'")
        self.assertEqual(self.report()["billed"], 0)

    def test_no_cross_document_or_ambiguous_redirect(self):
        with core.ops() as db:
            db.execute("INSERT INTO winit_package VALUES ('D','Q','T1')")
        self.assertEqual(self.report()["total"], 0)

    def test_pending_clock_and_first_success(self):
        at = datetime(2026,12,11,18,20,tzinfo=winit_sync.BEIJING)
        self.assertEqual([yunexpress.pending_delay(h*3600) for h in (1,23,24,47,48,750)],
                         [21600,3600,7200,7200,21600,604800])
        now = int(at.timestamp())+25*3600
        with core.ops() as db:
            db.execute("UPDATE yunexpress_fee_check SET next_check=?,checked_at=?", (now+14400,now-7200))
        with patch.object(core,"duck",side_effect=lambda:duckdb.connect(str(core.DUCK_DB))):
            self.assertEqual(yunexpress.due_waybills(now,1)[0],("YT1",at.replace(tzinfo=None)))
        rows = yunexpress.ledger_entries("YT1", dict(waybill_number="YT1",transaction_date="2026-12-12",
                                                total_amount="10",currency="USD"))
        for stamp in (now,now+86400):
            with patch.object(yunexpress,"time",return_value=stamp):
                yunexpress.save_check("YT1",at,rows,"paid")
        with core.ops() as db:
            self.assertEqual(db.execute("SELECT seen_at FROM fee_first_seen").fetchone()[0],now)
        with patch.object(winit,"private_read",return_value=True), patch.object(
                core,"duck",side_effect=lambda:duckdb.connect(str(core.DUCK_DB))):
            self.assertEqual(winit.order_fees("five",None,Response())["delaySeconds"],25*3600)

    def test_replay_keeps_original_observation_and_snapshot(self):
        client = Mock()
        client.pages.return_value = [dict(id=key, businessDocumentNo="A", trackingNo="ALT", packageNo="P",
            sourceAmt="1.03",sourceCurrency="USD",docType="1000810") for key in ("old","new")]
        with core.ops() as db:
            fee_snapshot.init_revision(db)
        winit_sync.fee_day(client,date(2026,12,11),None)
        initial = fee_snapshot.revisions()
        with core.ops() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT reference FROM fee_first_seen")],["new"])
            db.execute("UPDATE fee_first_seen SET seen_at=123")
        winit_sync.fee_day(client,date(2026,12,11),None)
        self.assertEqual(fee_snapshot.revisions(),initial)
        with core.ops() as db:
            self.assertEqual(db.execute("SELECT seen_at FROM fee_first_seen").fetchone()[0],123)

    def test_recent_overlap_preserves_full_checkpoint_and_prior_links(self):
        client=Mock()
        client.pages.side_effect=[[dict(documentNo="A",trackingNo="DIFF",dateOrdered="2026-12-12 00:01:00")],
                                  [dict(documentNo="D",trackingNo="T4",dateOrdered="2026-12-11 23:58:00")]]
        self.assertEqual(winit_sync.collect_recent(client,datetime(2026,12,12,0,20)), {"processed":1})
        with core.ops() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM winit_sync_day WHERE dataset='outbounds'").fetchone()[0],0)
            self.assertEqual(db.execute("SELECT tracking FROM winit_package WHERE outbound='A'").fetchone()[0],"T1")
            self.assertEqual(db.execute("SELECT tracking FROM winit_package WHERE outbound='D'").fetchone()[0],"T4")

    def test_published_filter_and_ledger(self):
        from app import hub_fees
        with duckdb.connect(str(core.DUCK_DB)) as db:
            for k in ("订单号","平台订单号","出库单号","目的国","创建月份"):
                db.execute(f"ALTER TABLE fct_order ADD COLUMN {k} VARCHAR")
            db.execute("ALTER TABLE fct_order ADD COLUMN 创建日期 DATE")
            db.execute("ALTER TABLE fct_order ADD COLUMN 创建时间 TIMESTAMP")
            db.execute("ALTER TABLE fct_order ADD COLUMN 支付时间 TIMESTAMP")
            db.execute("UPDATE fct_order SET 订单号='ERP001',平台订单号='MARKET001',出库单号='CK123',创建日期='2026-12-01'")
            db.execute("CREATE TABLE 履约单明细 AS SELECT 履约单号,快递单号 FROM fct_order")
        hub_fees.prepare()
        home = hub_fees.read()
        self.assertTrue(home["feeVersion"])
        def get(**options):
            with patch.object(winit,"private_read",return_value=True), patch.object(fc,"matched_ledger",side_effect=AssertionError):
                return fc.analysis(None,Response(),currency="all",charge="",q=options.pop("q",""),channel_key="",
                                   size=options.pop("size",40),page=options.pop("page",1),
                                   start="2026-12-10",end="2026-12-12",**options)
        self.assertEqual(get()["usd"],home["usd"])
        self.assertEqual(get(pf="Shop")["total"],2)
        self.assertEqual(get(q="MARKET001", dimension="group")["total"],2)
        first = get(ledger_only=True,detail_q="one",size=1)
        second = get(ledger_only=True,detail_q="one",size=1,page=2,fee_version=home["feeVersion"])
        self.assertEqual(second["page"],2)
        self.assertNotEqual(first["rows"],second["rows"])
        live = fc.fee_report(" AND o.签出时间 IS NOT NULL", [], "shipped", "lastmile", [], "all", "", "",
                             ("", "", "", ""), True, 1, 40, detail=("ERP001","","","","",""))
        self.assertEqual(live["total"],2)
        for term in ("one","erp001","market001","CK123","T1","alt","A","P"):
            self.assertEqual(get(ledger_only=True,detail_q=term)["total"],2,term)
        self.assertEqual(get(ledger_only=True,detail_start="2026-12-11T01:00",detail_end="2026-12-12",
                             detail_pf="Shop",detail_charge="fee",detail_source="winit")["total"],1)
        self.assertEqual(get(ledger_only=True,detail_source="yunexpress")["total"],0)
        self.assertEqual(get(ledger_only=True,detail_q="unknown")["total"],0)
        self.assertEqual(get(ledger_only=True,detail_pf="Missing")["total"],0)
