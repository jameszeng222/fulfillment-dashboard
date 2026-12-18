from datetime import date, datetime
import unittest
from unittest.mock import patch

import duckdb

from app.carrier_delivery import with_delivery_clock
from app.channel_timing import workday_minutes
from app.delivery_attainment import DELIVERY_WINDOWS, delivery_days, delivery_rates, delivery_window_counts, dispatch_days
from app.pages_api import _channel_members, _channel_trends, _period_is_partial
from app.tracking_issues import address_issue_sql
from app.us_analysis import attainment


class DeliveryRatesTest(unittest.TestCase):
    def test_carrier_wall_time_is_used_only_for_domestic_17track_timings(self):
        with duckdb.connect() as db:
            db.execute("""
                CREATE TABLE facts AS
                SELECT id AS 履约单号,id AS 单号归一,wh AS 仓库,
                       TIMESTAMP '2026-11-16 12:00:00' AS 签出时间,
                       TIMESTAMP '2026-11-22 23:00:00' AS 统计妥投北京时间,
                       TIMESTAMP '2026-11-22 15:00:00' AS "17TRACK妥投UTC",
                       source AS 妥投统计来源, 9300 AS 物流分钟
                FROM (VALUES ('direct','XC01','17TRACK'), ('overseas','USKY3-WINIT','17TRACK'),
                             ('missing','JY02','17TRACK'), ('wms','XC01','WMS')) AS t(id,wh,source);
                CREATE TABLE trk_status AS
                SELECT 单号归一 AS 单号, 123 AS carrier, "17TRACK妥投UTC" AS 签收时间,
                       '2026-11-22 10:00:00 -05:00' AS 签收当地时间
                FROM facts WHERE 履约单号 IN ('direct','overseas');
            """)
            db.execute("UPDATE trk_status SET 签收时间=签收时间-INTERVAL '1 hour' WHERE 单号='overseas'")
            sql = with_delivery_clock(db, "facts")
            rows = dict(db.execute(f"SELECT 履约单号,物流分钟 FROM {sql}").fetchall())
            self.assertEqual(rows, {"direct": 8520, "overseas": 9300, "missing": None, "wms": 9300})

    def test_direct_dates_unchanged_and_overseas_dates_local(self):
        with duckdb.connect() as db:
            rows = db.execute(f"""
                SELECT {dispatch_days()}, {dispatch_days(workdays=True)}
                FROM (VALUES
                    ('XC01', TIMESTAMP '2026-07-01 23:59', TIMESTAMP '2026-07-06 11:59', TIMESTAMP '2026-07-06 03:59'),
                    ('USKY3-WINIT', TIMESTAMP '2026-07-01 23:59', TIMESTAMP '2026-07-06 11:59', TIMESTAMP '2026-07-06 03:59'),
                    ('JY01', TIMESTAMP '2026-11-01 23:59', TIMESTAMP '2026-11-05 12:59', TIMESTAMP '2026-11-05 04:59'),
                    ('XC01', TIMESTAMP '2026-07-03 23:59', TIMESTAMP '2026-07-05 14:00', NULL),
                    ('NF01', TIMESTAMP '2026-07-01 23:59', TIMESTAMP '2026-07-01 00:01', NULL),
                    ('XC01', TIMESTAMP '2026-07-01 23:59', TIMESTAMP '2026-07-01 05:00', TIMESTAMP '2026-06-30 21:00'),
                    ('NF01', TIMESTAMP '2026-07-01 23:59', NULL, NULL)
                ) o(仓库,签出时间,统计妥投北京时间,"17TRACK妥投UTC")
            """).fetchall()
        self.assertEqual(rows, [(4,2), (4,2), (3,3), (2,0), (None,None), (None,None), (None,None)])

    def test_local_midnights_and_weekends(self):
        with duckdb.connect() as db:
            rows = db.execute(f"""
                WITH stamps AS (
                    SELECT *, NULL::TIMESTAMP AS "17TRACK妥投UTC"
                    FROM (VALUES
                        ('USKY3-WINIT', TIMESTAMP '2026-12-14 12:59', TIMESTAMP '2026-12-14 13:00'),
                        ('USWC2-WINIT', TIMESTAMP '2026-12-14 12:59', TIMESTAMP '2026-12-14 13:00'),
                        ('MGZYTH01', TIMESTAMP '2026-12-14 15:59', TIMESTAMP '2026-12-14 16:00'),
                        ('USKY3-WINIT-03', TIMESTAMP '2026-07-04 11:59', TIMESTAMP '2026-07-04 12:00'),
                        ('USWC2', TIMESTAMP '2026-07-04 14:59', TIMESTAMP '2026-07-04 15:00'),
                        ('NF01', TIMESTAMP '2026-12-14 05:59', TIMESTAMP '2026-12-14 06:00'),
                        ('UNKNOWN', TIMESTAMP '2026-12-14 12:59', TIMESTAMP '2026-12-14 13:00'),
                        ('USKY3', TIMESTAMP '2026-12-14 23:59', TIMESTAMP '2026-12-15 00:01'),
                        ('USKY3', NULL, TIMESTAMP '2026-12-14 13:00')
                    ) t(仓库,签出时间,统计妥投北京时间)
                )
                SELECT {dispatch_days()}, {dispatch_days(workdays=True)} FROM stamps o
            """).fetchall()
        self.assertEqual(rows, [(1,1),(0,0),(1,1),(1,0),(1,0),(1,1),(0,0),(0,0),(None,None)])

    def test_selected_starts_across_dst_and_direct_mail(self):
        with duckdb.connect() as db:
            rows = db.execute(f"""
                WITH stamps AS (
                    SELECT wh AS 仓库, TIMESTAMP '2026-03-07 12:59' AS paid,
                           TIMESTAMP '2026-03-07 13:01' AS created,
                           TIMESTAMP '2026-03-08 13:00' AS shipped,
                           TIMESTAMP '2026-03-09 11:59' AS online,
                           TIMESTAMP '2026-03-09 12:01' AS 统计妥投北京时间,
                           TIMESTAMP '2026-03-09 04:01' AS "17TRACK妥投UTC"
                    FROM (VALUES ('USKY3'),('XC01')) w(wh)
                )
                SELECT {delivery_days("o.paid")}, {delivery_days("o.created")},
                       {delivery_days("o.shipped")}, {delivery_days("o.online")} FROM stamps o
            """).fetchall()
        self.assertEqual(rows, [(3,2,1,1), (2,2,1,0)])

    def test_address_warning_can_use_carrier_status_or_description(self):
        with duckdb.connect() as db:
            rows = db.execute(f"""
                SELECT {address_issue_sql("substatus", "description")}
                FROM (VALUES ('Exception_Other','Incorrect/Insufficient Address, Additional Details Required'),
                             ('DeliveryFailure_InvalidAddress','Delivery attempt'), (NULL,'地址有误'),
                             ('InTransit_Other','Address updated'), (NULL,NULL)) AS t(substatus,description)
            """).fetchall()
        self.assertEqual(rows, [(True,), (True,), (True,), (False,), (False,)])

    def test_trend_marks_cutoff_and_calendar_filter_edges_partial(self):
        first, latest = datetime(2026, 1, 1, 1), datetime(2026, 11, 27, 10)
        def partial(start, end, bounds=(None, None), months=(), weeks=()):
            return _period_is_partial(date.fromisoformat(start), date.fromisoformat(end),
                                      first, latest, bounds, months, weeks)
        self.assertFalse(partial("2026-10-01", "2026-11-01", months=("2026-10",)))
        self.assertTrue(partial("2026-11-01", "2026-12-01"))
        self.assertTrue(partial("2026-09-27", "2026-10-04", months=("2026-10",)))
        self.assertTrue(partial("2026-10-01", "2026-11-01", (datetime(2026, 10, 1, 8), None)))
        self.assertTrue(partial("2026-10-01", "2026-11-01", weeks=((date(2026, 10, 4), date(2026, 10, 11)),)))

    def report(self, durations):
        with duckdb.connect() as db:
            total, *counts = db.execute(f"""
                SELECT count(*), {delivery_window_counts("minutes")}
                FROM unnest(?::DOUBLE[]) AS orders(minutes)
            """, [durations]).fetchone()
        return delivery_rates(dict(zip(DELIVERY_WINDOWS, counts, strict=True)), total)

    def test_all_orders_are_in_denominator(self):
        durations = (
            [2] * 39 + [0] + [3] * 15 + [5] * 15 + [6] * 5
            + [7] * 3 + [8] * 2 + [None] * 19 + [-1]
        )
        self.assertEqual(self.report(durations), {
            "2": 40.0, "3": 55.0, "4": 55.0, "5": 70.0, "6": 75.0, "7": 78.0,
        })

    def test_zero_confirmed_versus_no_orders(self):
        self.assertEqual(self.report([None, None]), {str(day): 0.0 for day in DELIVERY_WINDOWS})
        self.assertEqual(self.report([]), {str(day): None for day in DELIVERY_WINDOWS})

    def test_weekday_time_uses_only_elapsed_monday_to_friday_hours(self):
        with duckdb.connect() as db:
            durations = db.execute(f"""
                SELECT {workday_minutes("started", "finished")} FROM (VALUES
                    (TIMESTAMP '2026-11-20 10:00:00', TIMESTAMP '2026-11-23 10:00:00'),
                    (TIMESTAMP '2026-11-20 10:00:00.123456', TIMESTAMP '2026-11-24 10:00:00.123456'),
                    (TIMESTAMP '2026-11-20 10:00:00.123456', TIMESTAMP '2026-11-24 10:00:00.123457'),
                    (TIMESTAMP '2026-11-21 10:00:00', TIMESTAMP '2026-11-22 10:00:00'),
                    (TIMESTAMP '2026-11-16 12:00:00', TIMESTAMP '2026-11-30 12:00:00')
                ) AS times(started, finished)
            """).fetchall()
        self.assertEqual(durations[0], (1440.0,))
        self.assertEqual(durations[1], (2880.0,))
        self.assertGreater(durations[2][0], 2880.0)
        self.assertEqual(durations[3:], [(0.0,), (14400.0,)])

    def test_workday_window_counts_weekend_deliveries_and_keeps_missing_in_total(self):
        with duckdb.connect() as db:
            total, *counts = db.execute(f"""
                SELECT count(*), {delivery_window_counts("days", prefix="w")}
                FROM (VALUES (0), (2), (3), (NULL)) AS orders(days)
            """).fetchone()
        rates = delivery_rates(dict(zip(DELIVERY_WINDOWS, counts, strict=True)), total)
        self.assertEqual(rates["2"], 50.0)
        self.assertEqual(rates["3"], 75.0)

    def test_channel_trend_and_members_use_the_selected_start(self):
        with duckdb.connect() as db:
            db.execute("""
                CREATE TABLE channel_facts AS
                SELECT 'NF01' AS 仓库, 'Test' AS 当前渠道, 'Carrier' AS C端承运商,
                       TIMESTAMP '2026-07-03 10:00' AS 签出时间, paid AS 支付时间,
                       TIMESTAMP '2026-07-02 10:00' AS 创建时间, '已签出' AS 状态,
                       online, delivered AS "妥投时效终点", delivered AS 统计妥投北京时间,
                       NULL::TIMESTAMP AS "17TRACK妥投UTC", CASE WHEN delivered IS NOT NULL THEN 8640 END AS 物流分钟
                FROM (VALUES
                    (TIMESTAMP '2026-07-01 10:00', TIMESTAMP '2026-07-06 10:00', TIMESTAMP '2026-07-09 10:00'),
                    (NULL, NULL, TIMESTAMP '2026-07-09 10:00'),
                    (TIMESTAMP '2026-07-01 10:00', TIMESTAMP '2026-07-06 10:00', NULL)
                ) AS t(paid, online, delivered);
                INSERT INTO channel_facts
                    SELECT f.* REPLACE (NULL::TIMESTAMP AS 签出时间, stage AS 状态, NULL::TIMESTAMP AS online)
                    FROM channel_facts f CROSS JOIN (VALUES ('待分配'), ('待分拣'), ('待打包'), ('待签出'),
                        ('仓库异常'), ('已取消'), ('预报失败'), ('生成中')) t(stage)
                    WHERE f.统计妥投北京时间 IS NULL;
                INSERT INTO channel_facts
                    SELECT * REPLACE ('仓库异常' AS 状态) FROM channel_facts LIMIT 1;
                INSERT INTO channel_facts
                    SELECT * REPLACE ('已取消' AS 状态) FROM channel_facts LIMIT 1
            """)
            with patch("app.core.duck", side_effect=db.cursor), \
                 patch("app.core.order_facts", return_value="channel_facts"), \
                 patch("app.core.active_facts", return_value="channel_facts"), \
                 patch("app.analytics_snapshot.facts", return_value="channel_facts"), \
                 patch("app.analytics_snapshot.scan_source", return_value=("", "o.online")):
                for basis, natural, workday in [("paid", 0.0, 14.3), ("created", 0.0, 28.6), ("shipped", 28.6, 28.6), ("online", 14.3, 14.3)]:
                    with self.subTest(basis=basis):
                        trend = _channel_trends.__wrapped__(None, None, "created", basis, "", (), (None, None), (), ())["month"][0]
                        report = _channel_members.__wrapped__(None, None, basis, ("Test", "Empty"), "", ())
                        member = report["rows"][0]
                        self.assertEqual(report["rows"][1]["unconfirmed"], 0)
                        for row in (member, report["lastmileRows"][0], member["lastmileRows"][0]):
                            self.assertEqual(row["orders"], 7)
                            self.assertEqual(row["unconfirmed"], 5)
                            self.assertEqual(row["samples"], 2 if basis in ("shipped", "created") else 1)
                            if basis == "created":
                                self.assertEqual((row["avgDays"], row["p90Days"], trend["avg"]), (7, 7, 7))
                            if basis == "shipped":
                                for metric in ("workdayAvgDays", "workdayP90Days"):
                                    self.assertEqual(row[metric], 4)
                                    self.assertEqual(trend[metric], 4)
                            if basis == "online":
                                self.assertEqual(row["deliveryRates"]["2"], 0.0)
                                self.assertEqual(row["deliveryRates"]["3"], 14.3)
                        self.assertEqual((trend["orders"], trend["rate6"], trend["workdayRate6"]), (7, natural, workday))
                        self.assertEqual((member["orders"], member["deliveryRates"]["6"], member["workdayDeliveryRates"]["6"]),
                                         (7, natural, workday))

    def test_weekend_zero_included_and_missing_ignored(self):
        from app.delivery_attainment import channel_clocks, channel_spans, WORKDAY_STATS
        with duckdb.connect() as db:
            row = db.execute(f"""
                WITH o AS (
                    SELECT 'USKY3' AS 仓库, start_bj, end_bj AS 妥投时效终点,
                           end_bj AS 统计妥投北京时间, NULL::TIMESTAMP AS "17TRACK妥投UTC"
                    FROM (VALUES
                        (TIMESTAMP '2026-03-07 06:00', TIMESTAMP '2026-03-09 21:00'),
                        (TIMESTAMP '2026-03-07 15:00', TIMESTAMP '2026-03-08 20:00'),
                        (TIMESTAMP '2026-03-07 15:00', NULL),
                        (TIMESTAMP '2026-03-07 15:00', TIMESTAMP '2026-03-05 18:00')
                    ) t(start_bj,end_bj)
                ), delivery_clocks AS (
                    SELECT date_diff('minute',start_bj,妥投时效终点) AS duration_min,
                           {channel_clocks("o.start_bj")} FROM o
                ), {channel_spans()}
                SELECT count(delivery_weekday_min), {WORKDAY_STATS} FROM scoped
            """).fetchone()
        # Local Friday 17:00 to Monday 09:00 is 16 hours, weekend trip is zero.
        self.assertEqual(row, (2, 0.33, 0.6))

    def test_us_curve_counts_through_day_ten_in_both_modes(self):
        with duckdb.connect() as db:
            db.execute("""
                CREATE TABLE regional_scope AS
                SELECT 'CA' AS geo_state, 'Test' AS geo_channel, warehouse AS 仓库,
                       TIMESTAMP '2026-07-03 12:00' AS 签出时间,
                       delivered AS 统计妥投北京时间, utc AS "17TRACK妥投UTC"
                FROM (VALUES
                    ('NF01', TIMESTAMP '2026-07-11 10:00', NULL),
                    ('NF01', TIMESTAMP '2026-07-12 10:00', NULL),
                    ('XC01', TIMESTAMP '2026-07-14 11:30', TIMESTAMP '2026-07-14 03:30'),
                    ('NF01', TIMESTAMP '2026-07-14 10:00', NULL),
                    ('NF01', NULL, NULL)
                ) AS t(warehouse, delivered, utc)
            """)
            with patch("app.us_analysis._build_scope", return_value={}), patch("app.core.duck", return_value=db.cursor()):
                report = attainment.__wrapped__(None, "lastmile", "", (), "")

        self.assertEqual(report["overall"]["orders"], 5)
        self.assertEqual([report["overall"]["rates"][str(day)] for day in (7, 8, 9, 10)], [0.0, 20.0, 40.0, 60.0])
        self.assertEqual([report["overall"]["workdayRates"][str(day)] for day in (4, 5, 6, 7, 10)],
                         [0.0, 40.0, 60.0, 80.0, 80.0])
        self.assertEqual(report["shipping"]["domestic"]["rates"]["10"], 100.0)
        self.assertEqual(report["shipping"]["overseas"]["workdayRates"]["10"], 75.0)
        self.assertEqual(set(report["states"][0]["rates"]), {str(day) for day in DELIVERY_WINDOWS})
