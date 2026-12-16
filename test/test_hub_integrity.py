"""Synthetic business cases for the hub, independent of credentials or live systems."""
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

import duckdb

import track17
from app import core, rules, hub_progress, wms_cancel_clocks as clocks, wms_integrity as audit
from app import wms_fulfillment as wms, wms_fulfillment_api as api
from deploy.import_wms_fulfillment import save_cancellations


class IntegrityTests(TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(core, "DUCK_DB", Path(tmp)/"facts.db"))
        self.enterContext(patch.object(core, "OPS_DB", Path(tmp)/"ops.db"))
        self.now = datetime(2026, 5, 3, 14, 0, tzinfo=wms.BEIJING).timestamp()
        self.cutoff = int(self.now-180)*1000
        hub_progress.record("wms_created",self.now,4,cursor=self.cutoff)
        with duckdb.connect(str(core.DUCK_DB)) as db:
            db.execute("""CREATE TABLE fct_order AS
                SELECT id 履约单号, 'D'||id 出库单号,'shop' 平台,'W' 仓库, state 状态,
                    stamp::TIMESTAMP 创建时间, shipped::TIMESTAMP 签出时间,
                    NULL::TIMESTAMP 签收时间,0 已签收
                FROM (VALUES ('A','待分拣','2026-05-03 01:00',NULL),
                    ('B','已取消','2026-05-03 02:00',NULL),
                    ('C','已签出','2026-05-03 02:00','2026-05-03 03:00'),
                    ('D','待分拣','2026-05-03 02:00','2026-05-03 03:00'),
                    ('E','待分拣','2026-05-03 13:57',NULL),
                    ('F','待收货','2026-05-02 20:00',NULL)) t(id,state,stamp,shipped)""")

    def test_only_undispatched_orders_rotate(self):
        groups=api.review_orders(self.cutoff)
        self.assertEqual([r[1] for g in groups for r in g],['A'])

    def test_completion_needs_upstream_confirmation(self):
        from app import wms_completion
        with duckdb.connect(str(core.DUCK_DB)) as db:
            db.execute("ALTER TABLE fct_order ADD COLUMN 签收北京时间 TIMESTAMP")
            db.execute("CREATE TABLE fct_analytics AS SELECT 'D' 履约单号, '17TRACK' 妥投统计来源")
            db.execute("UPDATE fct_order SET 签出时间=创建时间 WHERE 履约单号 IN ('B','F')")
            db.execute("UPDATE fct_order SET 状态='已完成' WHERE 履约单号='F'")
        record = dict(performOrderNo='C',performOrderState='SIGNED',performOrderStateRemark='已完成')
        commit = Mock(return_value={"updated":1})
        with patch.object(wms,'fetch',AsyncMock(return_value=[record])) as fetch:
            self.assertEqual(asyncio.run(wms_completion.supplement(int(self.now),commit)),(2,1))
            self.assertEqual(set(fetch.call_args.args[3]),{'C','D'})
            self.assertEqual(fetch.call_args.args[2],'shipped')
            self.assertTrue(fetch.call_args.kwargs['completed'])
            commit.assert_called_once_with([record],"hub-completion")
            self.assertEqual(wms_completion.candidates(int(self.now+600)),[])
            self.assertEqual([r[0] for r in wms_completion.candidates(int(self.now+43201))],['D'])

    def test_completion_keeps_raw_clock_and_blocks_stale_replay(self):
        from deploy.import_wms_fulfillment import stage_items, item_rows, ITEM_COLUMNS
        rec = dict(performOrderNo="C", platCode="shop", warehouseCode="W",
                   performOrderStateRemark="已完成", createTime=1700000000000,
                   signOffTime=1700000020000, expressOrderNo="X",
                   performDetails=[{"skuCode": "SKU", "amount": 1}])
        for state, incoming, expected in [("待收货","已完成",1),("已完成","待收货",0)]:
            with duckdb.connect() as db:
                fields = ",".join(f'"{c}" ' + ("TIMESTAMP" if c.endswith("_ts") else "VARCHAR") for c in ITEM_COLUMNS)
                db.execute(f"CREATE TABLE 履约单明细({fields})")
                db.execute("""CREATE TABLE fct_order AS SELECT 'C' 履约单号,'shop' 平台, 'X' 快递单号,
                    NULL::VARCHAR 订单号, ? 状态, TIMESTAMP '2023-11-16 01:00' 签收时间,
                    TIMESTAMP '2023-11-16 14:00' 签收北京时间, NULL::TIMESTAMP 签出时间""",[state])
                rows, _ = item_rows([dict(rec,performOrderStateRemark=incoming,
                                           signTime=None if expected else 1701000000000)])
                self.assertEqual(stage_items(db, rows),(0,expected))
                if expected:
                    self.assertEqual(db.execute("SELECT 签收时间_ts FROM in_items").fetchone()[0],datetime(2023,11,16,1))

    def test_completion_filter_rejects_unexpected_state(self):
        record = dict(performOrderNo='C',performOrderState='CANCELED',performDetails=[])
        answer = SimpleNamespace(isError=False,structuredContent=dict(code='SUCCESS',
            data=dict(totalCount=1,pageNo=1,records=[record])))
        session = SimpleNamespace(call_tool=AsyncMock(return_value=answer))
        with self.assertRaises(ValueError):
            asyncio.run(wms.read_window(session,1,100,"shipped",['C'],completed=True,partial_review=True))
        self.assertEqual(session.call_tool.call_args.args[1]['performOrderStates'],['SIGNED'])

    def test_counts_cutoff_rollover_and_no_live_web_reads(self):
        with patch.object(wms,'fetch',AsyncMock(side_effect=[4,1])) as fetch:
            self.assertEqual(asyncio.run(audit.check(self.now,Mock())),dict(read=4,mismatch=0))
            self.assertEqual(fetch.call_args.args[1],self.cutoff-1)
            self.assertTrue(fetch.call_args.kwargs['canceled'])
        with patch.object(core,'duck',side_effect=AssertionError):
            rows=audit.latest(self.now)
        self.assertEqual(len(rows),30)
        self.assertEqual([rows[0][k] for k in ('total','canceled','pending','upstream','upstreamCanceled')],[4,1,1,4,1])
        self.assertIsNone(rows[1]['upstream'])
        self.assertEqual(rows[1]['total'],1)
        with patch.object(wms,'fetch',AsyncMock(side_effect=[1,0])):
            asyncio.run(audit.check(self.now+60,Mock()))
        self.assertEqual(audit.latest(self.now)[1]['upstream'],1)
        with patch.object(wms,'fetch',AsyncMock(side_effect=[0,0])):
            asyncio.run(audit.check(self.now+86400,Mock()))
        self.assertIsNone(audit.latest(self.now+86400)[1]['upstream'])

    def test_remote_failure_never_reports_a_false_match(self):
        with patch.object(wms,'fetch',AsyncMock(side_effect=ValueError)):
            with self.assertRaises(ValueError):
                asyncio.run(audit.check(self.now,Mock()))
        first=audit.latest(self.now)[0]
        self.assertTrue(first['failed'])
        self.assertIsNone(first['upstream'])

    def test_cancel_only_matching_active_unshipped_record(self):
        stamp=int(datetime(2026,5,3,1,tzinfo=wms.BEIJING).timestamp()*1000)
        row=dict(performOrderNo='A',platCode='shop',warehouseCode='W',createTime=stamp,performOrderState='CANCELED')
        commit=Mock()
        with patch.object(wms,'fetch',AsyncMock(side_effect=[4,2,[row,dict(row,performOrderNo='C',createTime=stamp+3600000)]])):
            result=asyncio.run(audit.check(self.now,commit))
        commit.assert_called_once_with([row],'hub-wms-integrity')
        self.assertEqual(result['mismatch'],1)

    def test_cancel_clocks_validate_identity_and_source(self):
        stamp=int(datetime(2026,5,3,2,tzinfo=wms.BEIJING).timestamp()*1000)
        row=dict(performOrderNo='B',createTime=stamp,performOrderState='CANCELED')
        with duckdb.connect(str(core.DUCK_DB)) as db:
            self.assertEqual(save_cancellations(db,[row]),1)
            self.assertEqual(save_cancellations(db,[row]),0)
            original=db.execute("SELECT confirmed FROM hub_wms_cancellations").fetchone()
            self.assertEqual(save_cancellations(db,[dict(row,cancelTime=stamp+10000)]),1)
            self.assertEqual(db.execute("SELECT confirmed FROM hub_wms_cancellations").fetchone(),original)
            scope=clocks.candidates(db)
        self.assertEqual(len(scope),1)
        record=('B','DB','shop','W','CANCELED',stamp+10000)
        for wrong in [('X',*record[1:]), (*record[:4],'PREPARING',record[-1]), (*record[:5],stamp-10000)]:
            self.assertIsNone(clocks.validated(scope,[wrong],datetime(2026,5,4))[0][3])
        with patch.object(wms,'fetch',AsyncMock(return_value=[record])):
            self.assertEqual(asyncio.run(clocks.supplement()),1)
        with core.duck() as db:
            self.assertFalse(clocks.candidates(db))
            self.assertEqual(db.execute("select updated from hub_delivery_cancel_check").fetchone()[0],wms.local_time(stamp+10000))

    def test_postnet_mapping_and_sla(self):
        for name in ['postnet',' POSNET ']:
            self.assertEqual(track17.carrier_lookup(name,None,None,False)[0],100644)
            self.assertEqual(track17.carrier_lookup('other',name,None,False)[0],100644)
            self.assertEqual(rules.sla_days(name),12)
        self.assertEqual(track17.carrier_lookup('Postnet','postnet',123,True)[0],123)
        self.assertIsNone(track17.carrier_lookup('Postnet','pep',None,False)[0])
