"""Hub polling contract. No live API calls or production data."""
from contextlib import nullcontext
from datetime import datetime
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import duckdb
import backfill_tracking as api
import track17
from app import hub_tracking, tracking_freshness as tf
from deploy import carrier_incremental as sync


class TrackingTest(TestCase):
    def test_rate_limit_applies_to_every_read_and_recovers(self):
        client = sync.HubReader("test",1.5)
        for path in ["register","getRealTimeTrackInfo","retrack","getquota","changeinfo"]:
            with self.assertRaises(ValueError):
                client.read(path,[])
        clock = [1000.]
        def sleep(seconds):
            clock[0] += seconds
        def result():
            return BytesIO(b'{"code":0,"data":{}}')
        with (patch.object(api.time,"monotonic",side_effect=lambda:clock[0]),
              patch.object(api.time,"sleep",side_effect=sleep),
              patch.object(api,"urlopen",side_effect=[
                  HTTPError("mock",429,"limited",{"Retry-After":"7"},None),result(),result(),result()])):
            client.read("gettracklist",{})
            self.assertGreaterEqual(clock[0],1007.)
            client.tune(False,True)
            client.read("gettrackinfo",[])
            self.assertGreaterEqual(clock[0],1008.3)
            self.assertEqual(client.throttles,1)
            self.assertGreater(client.interval,1.)
            clock[0]+=65
            before=client.interval
            client.read("gettrackinfo",[])
            self.assertLess(client.interval,before)
            self.assertGreaterEqual(client.interval,.5)
        self.assertEqual(api.retry_seconds("bad",2),8)

    def test_reuse_then_recover_registry(self):
        reader=Mock()
        reader.read.side_effect=[dict(accepted=[dict(number='ABC123456',carrier=7)])]
        result=api.fetch_batch(reader,["ABC123456"],{"ABC123456":7})
        self.assertIn(("ABC123456",7),result[2])
        self.assertEqual(reader.read.call_count,1)
        reader.read.side_effect=[dict(rejected=[dict(number="ABC123456",carrier=7,error=dict(code=-18019910))]),
                                 dict(accepted=[dict(number="ABC123456",carrier=8)]),
                                 dict(accepted=[dict(number="ABC123456",carrier=8)])]
        result=api.fetch_batch(reader,["ABC123456"],{"ABC123456":7})
        self.assertEqual(result[1],[("ABC123456",8)])
        self.assertFalse(result[3])
        self.assertIn(("ABC123456",8),result[2])

    def test_deadlines_and_terminal_exclusion(self):
        with duckdb.connect() as db,patch("app.trajectory_rules.followup_numbers",return_value=["S00000001","D00000001"]):
            db.execute("""CREATE TABLE src AS SELECT * FROM (VALUES
                ('N00000001',20,12,'InfoReceived'),('S00000001',300,29,'InTransit'),
                ('D00000001',600,2000,'Delivered'),('T00000001',500,40,'InTransit'),
                ('T00000002',900,57,'InTransit'),('O00000001',500,29,'OutForDelivery'),
                ('O00000002',800,18,'OutForDelivery'),('U00000001',30000,520,'NotFound'),
                ('N00000002',20,4,'InfoReceived'),('D00000002',300,300,'Delivered')
                ) t(n,age,elapsed,st)""")
            db.execute("""CREATE TABLE fct_order AS SELECT n 履约单号,n 单号归一,'A' 物流商,
                'B' C端承运商,'X' 状态,0 已签收,timezone('Asia/Shanghai',current_timestamp)-
                INTERVAL '1 minute'*age 签出时间 FROM src""")
            db.execute("INSERT INTO fct_order SELECT * REPLACE('OTHER' AS 履约单号) FROM fct_order WHERE 履约单号='T00000002'")
            db.execute("CREATE TABLE trk_status AS SELECT n 单号,7 carrier,st 状态,current_date 最新事件时间 FROM src")
            db.execute("CREATE TABLE trk_event AS SELECT 'D00000001' 单号,7 运输商代码")
            db.execute("""CREATE TABLE trk_verification AS SELECT n AS number,
                timezone('Asia/Shanghai',current_timestamp)-interval '1 minute'*elapsed checked_at,
                current_date verified_at,IF(st='NotFound','unmatched','verified') outcome FROM src""")
            stats={}
            selected=hub_tracking.select_batch(db,40,stats)
            self.assertEqual([r[0] for r in selected],['N00000001','S00000001','O00000001','T00000002'])
            self.assertEqual(stats['coverage']['active'],7)
            self.assertEqual(stats['coverage']['priority'],3)
            self.assertEqual(stats['coverage']['fresh'],2)
            self.assertEqual(stats['remaining'],0)

    def test_identical_detail_skips_recompute_but_accepts_corrections(self):
        with duckdb.connect() as db:
            db.execute(track17.DDL.split("CREATE OR REPLACE VIEW trk_order_link")[0])
            for name,dtype in (("运输商代码","INTEGER"),("事件承运商代码","INTEGER"),("事件承运商","VARCHAR"),
                               ("事件键","VARCHAR"),("原始顺序","INTEGER")):
                db.execute(f"ALTER TABLE trk_event ADD COLUMN {name} {dtype}")
            track17.ensure_display_columns(db)
            n="ABC123456"
            check=[(n,7,datetime.now(),datetime.now(),"verified",None,"7")]
            info={"latest_event":{"time_utc":"2026-01-02T00:00:00Z"},
                  "tracking":{"providers":[{"events":[{"time_utc":"2026-01-01T00:00:00Z","description":"A"}]}]}}
            item={"number":n,"carrier":7,"track_info":info}
            self.assertEqual(sync.save_changes(db,[item],check),{n})
            tf.save_checks(db,check)
            self.assertEqual(sync.save_changes(db,[item],check),set())
            info["tracking"]["providers"][0]["events"][0]["description"]="B"
            self.assertEqual(sync.save_changes(db,[item],check),{n})
            self.assertEqual(sync.save_changes(db,[item],check),set())
            db.execute("CREATE TABLE fct_order AS SELECT 'ORDER' 履约单号, ? 单号归一",[n])
            with patch.object(sync,"facts_writer",return_value=nullcontext(db)):
                from collections import Counter
                counts=Counter()
                sync.write_tracks({n:("a","b",7,None,None,False)},([n],[(n,7)],{(n,7):item},{},set()),counts,[])
                self.assertEqual(counts["unchanged"],1)
                self.assertEqual(db.execute("SELECT * FROM hub_alert_queue").fetchall(),[("ORDER",)])
