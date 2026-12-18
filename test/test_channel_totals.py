import sqlite3
import unittest
from unittest.mock import patch

import duckdb

from app import channel_timing, pages_api


class ChannelTotals(unittest.TestCase):
    def test_thresholds_exclude_invalid_clocks_and_unexpired_pending(self):
        with duckdb.connect() as db:
            row = db.execute(f"""
                WITH times(创建时间,签出时间) AS (VALUES
                    (TIMESTAMP '2026-11-20 20:00', TIMESTAMP '2026-11-23 09:00'),
                    (TIMESTAMP '2026-11-20 10:00', TIMESTAMP '2026-11-20 15:00'),
                    (TIMESTAMP '2026-11-20 10:00', TIMESTAMP '2026-11-20 15:00:00.001'),
                    (TIMESTAMP '2026-11-20 10:00', TIMESTAMP '2026-11-20 09:00'),
                    (NULL, TIMESTAMP '2026-11-20 09:00'),
                    ((current_timestamp AT TIME ZONE 'Asia/Shanghai') - INTERVAL '1 hour', NULL),
                    ((current_timestamp AT TIME ZONE 'Asia/Shanghai') - INTERVAL '10 days', NULL))
                , scoped AS (SELECT {channel_timing.dispatch_fields()} FROM (SELECT *, 'NF01' AS 仓库 FROM times) o),
                {channel_timing.dispatch_clocks()}
                SELECT {channel_timing.dispatch_counts()} FROM timed
            """)
            result = channel_timing.dispatch_summary(dict(zip([c[0] for c in row.description], row.fetchone())))
        self.assertEqual((result["shipped"], result["elapsed"]["samples"]), (5, 3))
        self.assertEqual(result["elapsed"]["windows"]["5"], {"hits": 1, "assessed": 4, "rate": 25})
        self.assertEqual(result["elapsed"]["windows"]["30"]["hits"], 2)
        self.assertEqual(result["weekday"]["windows"]["9"]["hits"], 2)
        self.assertEqual(result["weekday"]["windows"]["13"]["hits"], 3)

    def test_origin_workweeks_and_daylight_saving(self):
        with duckdb.connect() as db:
            rows = db.execute(f"""
                WITH o(仓库,创建时间,签出时间) AS (VALUES
                    ('XC01', TIMESTAMP '2026-11-20 20:00', TIMESTAMP '2026-11-23 09:00'),
                    ('NF01', TIMESTAMP '2026-11-20 20:00', TIMESTAMP '2026-11-23 09:00'),
                    ('USKY3-WINIT', TIMESTAMP '2026-11-21 12:00', TIMESTAMP '2026-11-21 17:00'),
                    ('USWC2-WINIT', TIMESTAMP '2026-11-21 12:00', TIMESTAMP '2026-11-21 17:00'),
                    ('USKY3-WINIT-03', TIMESTAMP '2026-07-04 11:00', TIMESTAMP '2026-07-04 17:00'),
                    ('MGZYTH01', TIMESTAMP '2026-07-04 11:00', TIMESTAMP '2026-07-04 17:00'),
                    ('USKY3', TIMESTAMP '2026-03-07 12:00', TIMESTAMP '2026-03-09 13:00'),
                    ('UNKNOWN', TIMESTAMP '2026-11-20 20:00', TIMESTAMP '2026-11-23 09:00')),
                scoped AS (SELECT 仓库, {channel_timing.dispatch_fields()} FROM o),
                {channel_timing.dispatch_clocks()}
                SELECT 仓库,weekday_min / 60 FROM timed
            """).fetchall()
        self.assertEqual(dict(rows), {"XC01": 37, "NF01": 13, "USKY3-WINIT": 1, "USWC2-WINIT": 4,
                                     "USKY3-WINIT-03": 1, "MGZYTH01": 4, "USKY3": 2, "UNKNOWN": None})

    def test_totals_pool_orders_and_respect_min_volume(self):
        with duckdb.connect() as db, sqlite3.connect(":memory:") as ops:
            self.addCleanup(ops.close)
            db.execute("""
                CREATE TABLE facts AS
                SELECT id AS 履约单号, ch AS 当前渠道, ch AS 物流商, ch AS C端承运商, 'NF01' AS 仓库,
                       '美国' AS 目的国中文, 'US' AS 目的国, '已签出' AS 状态,
                       TIMESTAMP '2026-01-01 01:00' AS 签出时间,
                       TIMESTAMP '2026-01-01 00:00' AS 创建时间, DATE '2026-01-01' AS 创建日期,
                       TIMESTAMP '2026-01-01 00:00' AS 支付时间,
                       签出时间 + days * INTERVAL '1 day' AS 签收时间,
                       签收时间 AS 统计妥投北京时间, 签收时间 AS 妥投时效终点,
                       NULL::TIMESTAMP AS "17TRACK妥投UTC", 'WMS' AS 妥投统计来源,
                       days * 1440 AS 物流分钟, (days IS NOT NULL)::INT AS 已签收
                FROM (VALUES ('A1','A',1), ('A2','A',1), ('A3','A',1),
                             ('B1','B',9), ('B2','B',NULL), ('C1','C',20)) t(id,ch,days)
            """)
            ops.execute("CREATE TABLE alerts(order_no)")
            ops.executemany("INSERT INTO alerts VALUES(?)", [("A1",), ("A1",), ("C1",)])
            with patch.object(pages_api.core, "duck", side_effect=db.cursor), \
                 patch.object(pages_api.core, "ops", return_value=ops), \
                 patch.object(pages_api.core, "order_facts", return_value="facts"), \
                 patch.object(pages_api.analytics_snapshot, "facts", return_value="facts"), \
                 patch.object(pages_api.analytics_snapshot, "scan_source", return_value=("", "o.签出时间")):
                def report(minimum):
                    return pages_api._channel_report.__wrapped__(
                        None, None, "{}", "shipped", "", (), "created", min_n=minimum)
                self.assertIsNone(report(10)["total"])
                self.assertEqual(report(1)["total"]["orders"], 6)
                data = report(2)
        total = data["total"]
        self.assertEqual(len(data["rows"]), 2)
        self.assertEqual((total["orders"], total["samples"], total["avgDays"], total["p90Days"]), (5, 4, 3, 6.6))
        self.assertEqual((total["deliveryCounts"]["2"], total["deliveryRates"]["2"]), (3, 60))
        self.assertEqual((total["workdayAvgDays"], total["workdayP90Days"]), (2.5, 5.2))
        self.assertEqual(total["alertRate"], 20)
        self.assertEqual(total["dispatch"]["elapsed"]["windows"]["5"]["assessed"], 5)
