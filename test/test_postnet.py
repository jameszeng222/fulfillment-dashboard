import sqlite3
from unittest import TestCase
from unittest.mock import patch

import duckdb
import track17
from app import alert_history, postnet, carrier_delivery, track_lookup, tracking_freshness, hub_tracking


class StationDelivery(TestCase):
    def setUp(self):
        db = self.db = duckdb.connect()
        self.addCleanup(db.close)
        db.execute(track17.DDL.split("CREATE OR REPLACE VIEW trk_order_link")[0])
        db.execute("ALTER TABLE trk_event ADD COLUMN 运输商代码 INTEGER")
        track17.ensure_display_columns(db)
        db.execute("""CREATE TABLE fct_order AS SELECT 'P'||i 履约单号,'NUM00000'||i 单号归一,
          IF(i=2,'pep','postnet') 物流商,IF(i=2,'思创pep','思创postnet') 当前渠道,
          'postnet' C端承运商,'NF01' 仓库, IF(i=5,'已取消','已签出') 状态, 0 已签收,
          null::timestamp 签收时间,null::timestamp 签收北京时间,0 物流分钟,
          current_date-interval '6 days' 创建时间,null::timestamp 支付时间,
          current_date-interval '4 days' 签出时间 FROM range(10) t(i)""")
        db.execute("""INSERT INTO trk_status(单号,carrier,状态,最新描述,最新事件时间)
          SELECT 单号归一,100644,IF(履约单号='P3','DeliveryFailure','AvailableForPickup'),
          IF(履约单号='P4','Shipment delivered to PostNet (test site)','Ready'),
          current_date-interval '1 day' FROM fct_order""")
        db.execute("""INSERT INTO trk_event (单号,运输商代码,事件时间,描述)
          SELECT 单号归一,IF(履约单号='P7',123,100644),
          current_date-interval '1 day' * CASE 履约单号 WHEN 'P6' THEN 7 WHEN 'P8' THEN 5 ELSE 2 END,
          IF(履约单号='P1','Ready for collection (received at PostNet)','SHIPMENT delivered  to PostNet (station)')
          FROM fct_order WHERE 履约单号 NOT IN ('P4','P9')""")
        db.execute("""CREATE TABLE trk_archive_event AS SELECT 'NUM000009' tracking_no,
           100644 carrier_code,'Shipment delivered to PostNet' description,
           (current_date-interval '2 days')::varchar||'Z' event_time_utc""")
        db.execute("UPDATE trk_status SET 最新事件时间=current_date-INTERVAL '8 days' WHERE 单号='NUM000006'")
        db.execute("UPDATE trk_status SET carrier=123 WHERE 单号='NUM000007'")
        postnet.refresh(db,"fct_order")

    def test_only_current_pickup_and_matching_channel_carrier_and_clock(self):
        db=self.db
        self.assertEqual(dict(db.execute("SELECT 履约单号,evidence FROM hub_postnet_delivery").fetchall()),
                         {"P0":"event","P1":"event","P4":"summary","P8":"event","P9":"archive"})
        db.begin()
        postnet.refresh(db,"fct_order")
        db.commit()
        self.assertEqual(db.execute("SELECT count(*) FROM hub_postnet_delivery").fetchone()[0],5)
        projection = track_lookup.projection(db)
        rows = db.execute(f"SELECT 履约单号,状态 FROM ({projection}) WHERE 子状态=?",[postnet.SUB]).fetchall()
        self.assertEqual(dict(rows),dict.fromkeys(("P0","P1","P4","P8","P9"),"Delivered"))
        self.assertEqual(db.execute("SELECT count(*) FROM trk_status WHERE 状态='AvailableForPickup'").fetchone()[0],9)
        self.assertEqual(db.execute("SELECT count(*) FROM fct_order WHERE 已签收=1").fetchone()[0],0)
        db.execute("UPDATE trk_status SET 状态='DeliveryFailure' WHERE 单号='NUM000000'")
        db.execute("CREATE TEMP TABLE carrier_scope AS SELECT * FROM fct_order WHERE 履约单号='P0'")
        postnet.refresh(db,"carrier_scope")
        self.assertEqual(db.execute("SELECT count(*) FROM hub_postnet_delivery").fetchone()[0],4)

    def test_full_rebuild_after_change(self):
        db = self.db
        db.execute("UPDATE fct_order SET 状态='已取消' WHERE 履约单号='P0'")
        db.execute("UPDATE fct_order SET 单号归一='REPLACED' WHERE 履约单号='P9'")
        with patch("app.core.managed_hub_site", return_value=True):
            track_lookup.build(db)
        self.assertEqual(set(db.execute("SELECT 履约单号 FROM fct_track_lookup WHERE 子状态=?",
                                       [postnet.SUB]).fetchall()), {("P1",), ("P4",), ("P8",)})

    def test_durations_and_queue(self):
        db=self.db
        facts=carrier_delivery.reporting_facts(db,"fct_order",page_only=True)
        minutes=dict(db.execute(f"SELECT 履约单号,物流分钟 FROM {facts} WHERE 妥投统计来源='17TRACK'").fetchall())
        self.assertEqual(minutes,{"P0":3360,"P1":3360,"P4":4800,"P8":None,"P9":3360})
        with patch("app.trajectory_rules.followup_numbers",return_value=[]):
            hub_tracking.select_batch(db,20,{})
        rates=dict(db.execute("SELECT number,minutes FROM hub_poll_queue").fetchall())
        self.assertNotIn("NUM000000",rates)
        self.assertNotIn("NUM000009",rates)
        self.assertEqual(rates["NUM000004"],1440)
        self.assertNotIn("NUM000001",rates)

    def test_channel_rate_counts_station_alerts_once_even_after_delivery(self):
        ops=sqlite3.connect(":memory:")
        self.addCleanup(ops.close)
        ops.execute("""CREATE TABLE alert_history(order_no,rule,track_status,first_seen_at,synced_at)""")
        ops.executemany("INSERT INTO alert_history VALUES(?,?,?,datetime('now'),null)",[
            ("P0","delivery_failure","AvailableForPickup"),("P0","transport_timeout","AvailableForPickup"),
            ("P2","delivery_failure","AvailableForPickup"),("P4","delivery_failure","DeliveryFailure"),
            ("P8","signout_timeout",None)])
        self.assertCountEqual(alert_history.marked_orders(ops), ["P0","P2","P4","P8"])
        self.assertEqual(ops.execute("SELECT count(*) FROM alert_history").fetchone()[0],5)
        ops.execute("INSERT INTO alert_history VALUES('P0','transport_timeout','AvailableForPickup',datetime('now','-4 days'),null)")
        ops.execute("CREATE TABLE alerts(order_no)")
        ops.executemany("INSERT INTO alerts VALUES(?)", [("P0",), ("P1",), (None,)])
        self.assertCountEqual(alert_history.marked_orders(ops), ["P0","P1","P2","P4","P8"])

    def test_latest_signed_event_and_official_pickup(self):
        db=self.db
        db.execute("""UPDATE trk_status SET 最新描述='Delivered (agent)',状态='InTransit'
                      WHERE 单号 IN ('NUM000000','NUM000002','NUM000003','NUM000004')""")
        db.execute("UPDATE trk_status SET 状态='Exception' WHERE 单号='NUM000003'")
        db.execute("UPDATE trk_status SET 最新描述='Delivered (returned to sender)' WHERE 单号='NUM000004'")
        db.execute("UPDATE trk_status SET 最新描述='At depot' WHERE 单号='NUM000001'")
        db.execute("DELETE FROM trk_event WHERE 单号='NUM000001'")
        postnet.refresh(db,'fct_order')
        rows=dict(db.execute('SELECT 履约单号,evidence FROM hub_postnet_delivery').fetchall())
        self.assertEqual(rows,{'P0':'receipt_summary','P1':'summary','P8':'event','P9':'archive'})
        self.assertEqual(db.execute(f"SELECT 子状态 FROM ({track_lookup.projection(db)}) WHERE 履约单号='P0'").fetchone()[0],postnet.RECEIPT)
        db.execute("UPDATE trk_event SET 事件时间=current_timestamp,描述='Returned' WHERE 单号='NUM000000'")
        postnet.refresh(db,'fct_order')
        self.assertFalse(db.execute("SELECT 1 FROM hub_postnet_delivery WHERE 履约单号='P0'").fetchone())
