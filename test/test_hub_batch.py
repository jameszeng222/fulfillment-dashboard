"""Hub scheduler integration tests, using only synthetic rows."""
import asyncio
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

import duckdb

from app import core, hub_fees, hub_progress, hub_wms_late as late, tracking_freshness as tf
from app import wms_fulfillment_api as api
from app.ops_gateway import GatewayError
from deploy import hub_scheduler as jobs


class HubBatchTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.object(core, "OPS_DB", Path(tmp.name) / "ops.db"))

    def test_hub_does_not_copy_the_entire_live_database_for_reports(self):
        from app import main
        with patch.object(core, "managed_hub_site", return_value=True):
            self.assertFalse(main.tracked(main.report_snapshots.maintain))
            self.assertFalse(main.tracked(main.fee_snapshot.maintain))
            self.assertTrue(main.tracked(main.tracking_full.dispatch))
        with patch.object(core, "managed_hub_site", return_value=False):
            self.assertTrue(main.tracked(main.report_snapshots.maintain))

    def test_fill_oldest_verified_in_transit_after_due(self):
        with duckdb.connect() as db, patch("app.trajectory_rules.followup_numbers", return_value=[]):
            db.execute("""CREATE TABLE fct_order AS SELECT i 履约单号,'NUMBER000'||i 单号归一,
                       'test' 物流商,'test' C端承运商, '在途' 状态, 0 已签收,
                       current_date - 2 AS 签出时间 FROM range(9) t(i)""")
            db.execute("""CREATE TABLE trk_status AS SELECT 'NUMBER000'||i 单号,1 carrier,
                       CASE i WHEN 6 THEN 'Delivered' WHEN 7 THEN 'Returned' ELSE 'InTransit' END 状态,
                       current_date 最新事件时间 FROM range(9) t(i)""")
            db.execute("CREATE TABLE trk_event AS SELECT 'NUMBER0006' 单号,1 运输商代码")
            db.execute("""CREATE TABLE trk_verification AS SELECT 'NUMBER000'||i AS number,
                       timezone('Asia/Shanghai',current_timestamp) -
                       INTERVAL '1 hour' * IF(i=1,16,IF(i=8,0,i)) AS checked_at,
                       current_date verified_at,IF(i=5,'read_error','verified') outcome FROM range(1,9) t(i)""")
            db.execute("UPDATE fct_order SET 物流商='postnet', C端承运商='postnet' WHERE 履约单号=0")
            stats = {}
            batch = tf.candidates(db, 4, fill=True, stats=stats)
            self.assertEqual([r[0][-1] for r in batch], ['0','1','4','3'])
            self.assertEqual(stats, {"remaining":0, "filled":2})
            self.assertEqual(len(tf.candidates(db, 1, stats=stats)), 1)
            self.assertEqual(stats, {"remaining":1, "filled":0})
            self.assertEqual(len(tf.candidates(db, 4000, fill=True)), 5)
            with self.assertRaises(ValueError):
                tf.candidates(db, 2, fill=True, historical=True)

    def test_tiered_hub_and_latest_events(self):
        with duckdb.connect() as db, patch("app.trajectory_rules.followup_numbers",return_value=[]):
            db.execute("""CREATE TABLE fct_order AS SELECT i 履约单号,'NUMBER000'||i 单号归一,
                'T' 物流商,'T' C端承运商,'在途' 状态,0 已签收,
                current_date-IF(i=0 OR i=4,35,2) 签出时间 FROM range(6) t(i)""")
            db.execute("""CREATE TABLE trk_status AS SELECT 'NUMBER000'||i 单号,1 carrier,
                IF(i=1,'DeliveryFailure','InTransit') 状态,current_date 最新事件时间 FROM range(6) t(i)""")
            db.execute("CREATE TABLE trk_event(单号 VARCHAR,运输商代码 INT)")
            db.execute("""CREATE TABLE trk_verification AS SELECT 'NUMBER000'||i AS number,
                timezone('Asia/Shanghai',current_timestamp) - INTERVAL '1 hour' *
                CASE i WHEN 1 THEN 2 WHEN 2 THEN 3 ELSE 5 END checked_at,
                current_date verified_at,'verified' outcome FROM range(1,5) t(i)""")
            from app import hub_tracking
            self.assertEqual({r[0][-1] for r in hub_tracking.select_batch(db,10,{})},set("012345"))

    def test_priority_age_and_reserved_capacity(self):
        from app import hub_priority as pr
        due = {key:1000 for key in pr.LEVEL}
        batch = list(pr.ready(due,{},1000))
        self.assertLessEqual(len(batch),pr.WORKERS)
        self.assertEqual(set(batch[:2]),{'wms_created','wms_review'})
        self.assertNotIn('wms_shipped',batch)
        self.assertNotIn('track17_history',batch)
        self.assertEqual(list(pr.ready({'track17_history':0,'track17':1000},{},1000)),['track17_history'])
        self.assertEqual(list(pr.ready({'yunexpress':1000},['a','b','c','d'],1000)),[])
        self.assertLess(pr.writer_rank((0,3,2),4),pr.writer_rank((3,1,1),4))
        self.assertLess(pr.writer_rank((3,1,1),18),pr.writer_rank((0,17,2),18))

    def test_advanced_event_clock_and_initial_import(self):
        from collections import Counter
        import rolling_update as update
        group = (["N"],[("N",1)],{("N",1):{"track_info":{"tracking":{"providers":[{"events":[{}]}]}}}}, {}, [])
        delays = []
        with (patch.object(update.track17,"carrier_lookup",return_value=(1,None)),
              patch.object(update.track17,"tracking_utc",return_value=datetime(2026,1,1,1)),
              patch.object(update.track17,"save_many"), patch.object(tf,"save_checks")):
            for previous in [None,datetime(2026,1,1),datetime(2026,1,1,1),datetime(2026,1,1,2)]:
                update.apply_track_batch(None,{"N":("A","B",1,previous,"InTransit",False)},group,Counter(),
                                         checked_at=datetime(2026,1,1,10),event_delays=delays)
        self.assertEqual(delays,[60])

    def test_rolling_and_catch_up(self):
        timer = jobs.Scheduler(4000)
        results = [dict(queried=4000,remaining=20,overdue=0),dict(queried=20,remaining=0,overdue=0)]
        with patch.object(jobs,"sync_tracking",side_effect=results) as fetch:
            self.assertEqual(timer.run("track17"),2)
            self.assertGreater(timer.run("track17"),290)
        self.assertTrue(all(c.args==(4000,) and not c.kwargs for c in fetch.call_args_list))
        self.assertEqual(jobs.PERIODS['track17'],300)

    def test_review_one_missing_does_not_block_other_orders(self):
        with core.ops() as db:
            db.execute("CREATE TABLE hub_review_seen(number TEXT PRIMARY KEY,checked INTEGER)")
            db.execute("CREATE TABLE hub_review_missing(number TEXT PRIMARY KEY,retry_at INTEGER)")
        day = datetime(2026,1,1)
        groups = [[(0,'a',day,3,None,3,True),(0,'b',day,3,None,3,True)],[(1,'c',day,3,None,3,True)]]
        with (patch.object(api,"review_orders",return_value=groups),
              patch.object(api.wms_fulfillment,"fetch",AsyncMock(side_effect=[
                  [{"performOrderNo":"a"}],[{"performOrderNo":"c"}]])),
              patch.object(api,"commit_window",return_value={"read":2,"new":0,"updated":0}) as commit):
            result=asyncio.run(api.review_batch(1800000000000,"test",None))
            self.assertEqual((result["read"],result["unseen"]), (2,0))
            self.assertEqual(len(commit.call_args.args[0]),2)
        with core.ops() as db:
            self.assertEqual({r[0] for r in db.execute("SELECT number FROM hub_review_seen")},{"a","c"})
            self.assertEqual(db.execute("SELECT number FROM hub_review_missing WHERE retry_at>unixepoch()").fetchone()[0],"b")

    def test_changed_window_splits_before_advancing(self):
        now = 1800000000
        cursor = (now-1800)*1000
        read = AsyncMock(side_effect=[GatewayError("WMS_CHANGED","unstable"), []])
        with (patch.object(api,"progress_for",return_value={"cursor_ms":cursor}),
              patch.object(api,"event_window",read),patch.object(api,"commit_window",return_value={"read":0}),
              patch.object(api.hub_progress,"record") as save):
            asyncio.run(api.step("shipped","test",now))
        self.assertEqual(save.call_args.kwargs['cursor'],read.call_args.args[1])
        self.assertLess(read.call_args.args[1],read.call_args_list[0].args[1])

    def test_lookback_does_not_move_live_cursor(self):
        end=500000*late.HOUR
        hub_progress.record('wms_signed',1,0,cursor=end)
        read = AsyncMock(side_effect=[GatewayError('WMS_CHANGED','changed'),[{}]])
        commit = Mock(return_value={'read':1})
        with (patch.object(late.wms,"fetch",AsyncMock(return_value=3)),
              patch.object(late,"count",side_effect=[0,1])):
            result = asyncio.run(late.reconcile(end,'test',read,commit))
        self.assertTrue(result["more"])
        self.assertEqual(late.choose(end)[2],end-late.HOUR//2)
        self.assertEqual(hub_progress.status()[0]['cursor_ms'],end)
        commit.assert_called_once()

    def test_memory_check_follows_parent_limit(self):
        base = core.OPS_DB.parent
        groups = base/"groups"
        groups.write_text("5:memory:/site/system.slice/web\n", encoding="utf8")
        site = base/"site"
        site.mkdir()
        (site/"memory.limit_in_bytes").write_text(str(4096*1024**2), encoding="ascii")
        for rss,allowed in [(800,True),(3000,False)]:
            (site/"memory.stat").write_text("total_rss "+str(rss*1024**2), encoding="ascii")
            self.assertEqual(hub_fees.memory_available(base, groups),allowed)

    def test_calculation_of_due_uses_unique_tracking_numbers(self):
        with duckdb.connect() as db, patch("app.trajectory_rules.followup_numbers", return_value=[]):
            db.execute("""CREATE TABLE fct_order AS SELECT i 履约单号,'NUMBER000'||(i%4010) 单号归一,
                       'test' 物流商,'test' C端承运商, '在途' 状态, 0 已签收,
                       current_date - 1 AS 签出时间 FROM range(4050) t(i)""")
            db.execute("CREATE TABLE trk_status(单号 VARCHAR,carrier INT,状态 VARCHAR,最新事件时间 TIMESTAMP)")
            db.execute("CREATE TABLE trk_event(单号 VARCHAR,运输商代码 INT)")
            stats = {}
            rows = tf.candidates(db, 4000, fill=True, stats=stats)
            self.assertEqual(len(set(r[0] for r in rows)),4000)
            self.assertEqual(stats, {"remaining":10, "filled":0})
