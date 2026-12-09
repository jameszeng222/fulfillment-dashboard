from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

from app import core, tracking_freshness, trajectory_rules, trajectory_snapshot
from app.trajectory_rules import DEFAULTS, Event, evaluate, outcome


def instant(value):
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def scan(value, text, location):
    return Event(instant(value), value, text, location)


class TrajectoryRulesTest(unittest.TestCase):
    def test_prepared_states_match_live_queries_across_deadlines_and_incremental_updates(self):
        config = DEFAULTS.model_copy(update={"rules": [DEFAULTS.rules[0]]})
        with TemporaryDirectory() as folder, duckdb.connect() as con:
            con.execute("""
                CREATE TABLE fct_order(履约单号 VARCHAR, 单号归一 VARCHAR, 快递单号 VARCHAR,
                    仓库 VARCHAR, 当前渠道 VARCHAR, C端承运商 VARCHAR, 签出时间 TIMESTAMP, 状态 VARCHAR);
                INSERT INTO fct_order VALUES
                    ('F1','T1','T1','JY01','3PE','3PE Express','2026-11-20 11:00','已完成'),
                    ('F2','T2','T2','JY01','3PE','3PE Express','2026-11-20 11:00','已完成');
                CREATE TABLE trk_status(单号 VARCHAR, carrier INTEGER, 查询时间 TIMESTAMP);
                INSERT INTO trk_status VALUES ('T1',191376,'2026-11-22 08:30'), ('T2',191376,'2026-11-22 08:30');
                CREATE TABLE trk_event(单号 VARCHAR, 运输商代码 INTEGER, 事件时间 TIMESTAMP,
                    当地时间 VARCHAR, 描述 VARCHAR, 地点 VARCHAR);
                INSERT INTO trk_event VALUES
                    ('T2',191376,'2026-11-21 09:00','2026-11-21 17:00:00+08:00','Departed from origin airport','China');
            """)
            previous = Path(folder) / "previous.parquet"
            trajectory_snapshot.build(con, config, [], previous)

            def compare(file, asof):
                with patch.object(core, "duck", side_effect=con.cursor):
                    old = trajectory_rules.compute.__wrapped__(None, config.model_dump_json(), json.dumps([]),
                                                               "", (), asof, True)
                with duckdb.connect() as reader:
                    self.assertEqual(trajectory_snapshot.evaluate(reader, file, config, None, None, asof), old)
                return old

            before = instant("2026-11-21T23:59:00+08:00")
            deadline = instant("2026-11-22T00:00:00+08:00")
            self.assertEqual(compare(previous, before)[0][0]["pending"], 2)
            self.assertEqual(compare(previous, deadline)[1][0]["state"], "missing")

            con.execute("""INSERT INTO trk_event VALUES
                ('T1',191376,'2026-11-21 17:00','2026-11-22 01:00:00+08:00','Departed from origin airport','China')
            """)
            updated = Path(folder) / "updated.parquet"
            trajectory_snapshot.build(con, config, [], updated, previous, ["T1"])
            self.assertEqual(compare(updated, deadline)[1][0]["state"], "missing")
            later = compare(updated, instant("2026-11-22T02:00:00+08:00"))
            self.assertEqual((later[0][0]["on_time"], later[1][0]["state"]), (1, "late"))

    def test_regular_poll_rechecks_a_delivered_waybill_with_an_unresolved_special_rule(self):
        number = "3PE123456789"
        with duckdb.connect() as con:
            con.execute("""CREATE TABLE fct_order AS SELECT 'P1' AS 履约单号, ? AS 单号归一,
                '3PE' AS 物流商, '3PE Express' AS C端承运商, '已完成' AS 状态, 1 AS 已签收,
                (current_timestamp AT TIME ZONE 'Asia/Shanghai')-INTERVAL '14 days' AS 签出时间""", [number])
            con.execute("""CREATE TABLE trk_status AS SELECT ? AS 单号, 191376 AS carrier, 'Delivered' AS 状态,
                (current_timestamp AT TIME ZONE 'UTC')-INTERVAL '10 days' AS 最新事件时间""", [number])
            con.execute("CREATE TABLE trk_event AS SELECT ? AS 单号,191376 AS 运输商代码", [number])
            con.execute("""CREATE TABLE trk_verification AS SELECT ? AS number,
                (current_timestamp AT TIME ZONE 'Asia/Shanghai')-INTERVAL '8 days' AS checked_at,
                NULL::TIMESTAMP AS verified_at,'verified' AS outcome""", [number])
            self.assertEqual(tracking_freshness.full_numbers(con), [])
            with patch("app.trajectory_rules.followup_numbers", return_value=[number]):
                self.assertEqual([row[0] for row in tracking_freshness.candidates(con, 10)], [number])
                con.execute("UPDATE trk_verification SET checked_at=current_timestamp AT TIME ZONE 'Asia/Shanghai'")
                self.assertEqual(tracking_freshness.candidates(con, 10), [])

    def test_export_cutoff_and_weekend_schedules(self):
        rule = DEFAULTS.rules[0]
        now = instant("2026-11-28T15:00:00+08:00")
        for warehouse, shipped, expected in (
            ("JY01", "2026-11-20T14:29:59", "2026-11-21"),
            ("JY02", "2026-11-20T14:30:00", "2026-11-23"),
            ("XC01", "2026-11-21T16:29:59", "2026-11-23"),
            ("XCWH01", "2026-11-21T16:30:00", "2026-11-24"),
            ("XC01", "2026-11-22T01:00:00", "2026-11-24"),
        ):
            with self.subTest(warehouse=warehouse, shipped=shipped):
                result = outcome(rule, datetime.fromisoformat(shipped), warehouse, (), now, now)
                self.assertEqual((result["state"], result["due"]), ("missing", expected))
        self.assertIsNone(outcome(rule, datetime(2026, 11, 20, 10), "WH01", (), now, now))

    def test_export_marks_late_according_to_china_wall_time(self):
        rule = DEFAULTS.rules[0]
        now = instant("2026-11-25T15:00:00+08:00")
        shipped = datetime(2026, 11, 20, 11)
        on_time = scan("2026-11-21T21:00:00+00:00", "departed from origin airport", "SHENZHEN CHINA")
        self.assertIsNone(outcome(rule, shipped, "JY01", (on_time,), now, now))
        late = scan("2026-11-22T00:00:00+08:00", "departed from origin airport", "SHENZHEN CHINA")
        self.assertEqual(outcome(rule, shipped, "JY01", (late,), now, now)["state"], "late")
        self.assertEqual(outcome(rule, shipped, "JY01", (), None, now)["state"], "unverified")

    def test_landing_friday_uses_monday_and_airport_timezone(self):
        rule = DEFAULTS.rules[1]
        shipped = datetime(2026, 10, 29, 10)
        # US daylight saving time ends on the weekend between the anchor and deadline.
        arrival = scan("2026-10-30T05:00:00-07:00", "arrived at destination airport", "Los Angeles United States")
        on_time = scan("2026-11-02T23:59:59-08:00", "departed from destination facility", "Los Angeles United States")
        late = scan("2026-11-03T00:00:00-08:00", "departed from destination facility", "Los Angeles United States")
        now = instant("2026-11-03T02:00:00-08:00")
        self.assertIsNone(outcome(rule, shipped, "XC01", (arrival, on_time), now, now))
        self.assertEqual(evaluate(rule, shipped, "XC01", (arrival, on_time), now, now)["state"], "on_time")
        result = outcome(rule, shipped, "XC01", (arrival, late), now, now)
        self.assertEqual((result["state"], result["due"], result["deadline"]),
                         ("late", "2026-11-02", "2026-11-02T23:59:59-08:00"))

    def test_does_not_use_import_scan_to_satisfy_tuesday_deadline(self):
        rule = DEFAULTS.rules[1]
        shipped = datetime(2026, 11, 16, 9)
        arrival = scan("2026-11-17T03:00:00-05:00", "arrived at destination airport", "Jamaica US")
        customs = scan("2026-11-17T07:00:00-05:00", "import scan", "Jamaica US")
        now = instant("2026-11-18T10:00:00-05:00")
        result = outcome(rule, shipped, "XC01", (arrival, customs), now, now)
        self.assertEqual((result["state"], result["due"]), ("missing", "2026-11-17"))


if __name__ == "__main__":
    unittest.main()
