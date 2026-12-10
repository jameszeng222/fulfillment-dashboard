from datetime import date, datetime
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

from app import core, product_lines, report_snapshots
from app.sku_analysis import calculate, calculate_lines, line_selection, report, selection, trends


class SkuAnalysisTest(unittest.TestCase):
    def test_sku_rankings_return_twenty_and_shipments_use_all_shipped_units(self):
        rows = [{"sku": f"S{index:02}", "category": "头套", "name": "",
                 "shipped": index, "paidShipped": 23-index, "domestic": index,
                 "orders": 99 if index == 22 else 100, "splitRate": index}
                for index in range(1, 23)]
        data = {"start": None, "end": None, "rows": rows, "categories": [], "summary": None, "weekly": []}
        result = selection(data, "", "sku", "", "shipped", False, 1, 20)
        self.assertEqual([row["sku"] for row in result["ranks"]["shipped"]],
                         [f"S{index:02}" for index in range(22, 2, -1)])
        self.assertEqual(len(result["ranks"]["domestic"]), 20)
        self.assertEqual(len(result["ranks"]["splitRate"]), 20)
        self.assertEqual(result["ranks"]["splitRate"][0]["sku"], "S21")

    def test_packaging_exclusion_uses_destination_and_applies_to_comparison_trends(self):
        bags = "MU6044798189"
        bands = "MU4842041055"
        with duckdb.connect() as con:
            con.execute("""
                CREATE TABLE fct_order(履约单号 VARCHAR, 平台 VARCHAR, 订单号 VARCHAR, 仓库 VARCHAR, 状态 VARCHAR,
                    签出时间 TIMESTAMP, 支付时间 TIMESTAMP, 目的国 VARCHAR, 目的国中文 VARCHAR);
                INSERT INTO fct_order VALUES
                    ('F1','A','SO1','JY01','已签出','2026-11-30','2026-11-30',' China ','中国'),
                    ('F2','A','SO2','USKY3-WINIT','已签出','2026-11-30','2026-11-30','CN',NULL),
                    ('F3','A','SO3','JY01','已签出','2026-11-30','2026-11-30','United States','美国'),
                    ('F4','A','SO4','NF01','已签出','2026-11-30','2026-11-30',NULL,NULL),
                    ('F5','A','SO5','JY01','已签出','2026-11-30','2026-11-30','China','中国'),
                    ('F6','A','SO6','JY01','已签出','2026-11-30','2026-11-30',' ','中国'),
                    ('F7','A','SO7','JY01','已签出','2026-11-30','2026-11-30','Hong Kong','中国香港');
                CREATE TABLE v_order_sku(履约单号 VARCHAR, sku VARCHAR, 商品名称 VARCHAR, 类目 VARCHAR, 数量 INTEGER);
                INSERT INTO v_order_sku VALUES
                    ('F1',' mu6044798189 ','包装袋','包材半成品',10000),
                    ('F2','MU4842041055','松紧带','包材半成品',5000),
                    ('F3','MU4842041055','松紧带','包材半成品',2),
                    ('F4','MU6044798189','包装袋','包材半成品',3),
                    ('F5','WIG','头套','头套',5),
                    ('F6','MU4842041055','松紧带','包材半成品',1000),
                    ('F7','MU4842041055','松紧带','包材半成品',4);
            """)
            with patch.object(core, "duck", side_effect=con.cursor):
                data = report.__wrapped__(None, 0)
                compared = trends.__wrapped__(None, "shipped", None, "week", (bags,bands), "", ())
        self.assertEqual(data["summary"]["shipped"], 14)
        self.assertEqual({row["sku"]:row["shipped"] for row in data["rows"]}, {bags:3,bands:6,"WIG":5})
        shown = selection(data, "", "sku", "", "shipped", False, 1, 20)
        self.assertEqual(shown["weekly"][-1]["packaging"], 9)
        self.assertEqual([row["values"][-1]["total"] for row in compared["series"]], [3,6])

    def test_weekly_totals_explain_packaging_within_the_all_category_scope(self):
        week = "2026-09-27"
        total = {"week": week, "category": None, "domestic": 238228, "overseas": 40039, "unknown": 0}
        packaging = {"week": week, "category": "包材半成品", "domestic": 230000, "overseas": 0, "unknown": 0}
        wigs = {"week": week, "category": "头套", "domestic": 8228, "overseas": 40039, "unknown": 0}
        data = {"start": week, "end": "2026-10-03", "rows": [], "categories": [],
                "summary": None, "weekly": [total, packaging, wigs]}
        all_categories = selection(data, "", "sku", "", "shipped", False, 1, 20)
        self.assertEqual(all_categories["weekly"], [{**total, "packaging": 230000}])
        selected = selection(data, "头套", "sku", "", "shipped", False, 1, 20)
        self.assertEqual(selected["weekly"], [wigs])
        self.assertNotIn("packaging", total)

    def test_only_matching_default_report_reads_the_prepared_summary(self):
        with TemporaryDirectory() as folder, duckdb.connect() as con:
            con.execute("""
                CREATE TABLE fct_order AS SELECT 'F' AS 履约单号,'PC1' AS 平台,'SO1' AS 订单号,
                    'XC01' AS 仓库,'已完成' AS 状态,TIMESTAMP '2026-11-30' AS 签出时间,
                    TIMESTAMP '2026-11-29' AS 支付时间;
                CREATE TABLE v_order_sku AS SELECT 'F' AS 履约单号,'X' AS sku,'名称' AS 商品名称,
                    '头套' AS 类目,2 AS 数量;
            """)
            expected = calculate(con, 0)
            with patch.object(core, "DUCK_DB", Path(folder) / "facts.duckdb"):
                key = ("source", "v1")
                cached = report_snapshots.path_for(key, report_snapshots.SKU)
                cached.parent.mkdir()
                with gzip.open(cached, "wt", encoding="utf-8") as handle:
                    json.dump(expected, handle)
                with patch.object(core, "duck", side_effect=con.cursor) as reader:
                    self.assertEqual(report.__wrapped__(key, 0), expected)
                    reader.assert_not_called()
                    filtered = report.__wrapped__(key, 0, cond=" AND o.平台=?", args=("OTHER",))
                    self.assertEqual(filtered["summary"]["shipped"], 0)
                    reader.assert_called_once()

    def test_category_orders_are_deduplicated_and_full_order_determines_split(self):
        con = duckdb.connect()
        con.execute("""
            CREATE TABLE fct_order(
                履约单号 VARCHAR, 平台 VARCHAR, 订单号 VARCHAR, 仓库 VARCHAR, 状态 VARCHAR,
                签出时间 TIMESTAMP, 支付时间 TIMESTAMP
            );
            INSERT INTO fct_order VALUES
                ('F1','A','SO1','XC01','已完成','2026-11-30','2026-11-28'),
                ('F2','A','SO1','XC01','已完成','2026-10-28','2026-10-27'),
                ('F3','B','SO1','NF01','已完成','2026-11-30',NULL),
                ('F4','B','SO1','XC01','已取消','2026-11-30','2026-11-29');
            CREATE TABLE v_order_sku(履约单号 VARCHAR, sku VARCHAR, 商品名称 VARCHAR, 类目 VARCHAR, 数量 INTEGER);
            INSERT INTO v_order_sku VALUES
                ('F1','X','商品 X','品类 A',2),
                ('F1','Y','商品 Y','品类 A',3),
                ('F2','X','商品 X','品类 A',4),
                ('F3','X','商品 X','品类 A',5),
                ('F4','Y','商品 Y','品类 A',6);
        """)
        with patch("app.core.duck", return_value=con):
            data = report.__wrapped__(None, 30)
        category = data["categories"][0]
        self.assertEqual((category["skus"], category["orders"], category["splits"]), (2, 2, 1))
        self.assertEqual((category["shipped"], category["domestic"], category["paidShipped"]), (10, 5, 5))
        self.assertEqual(sum(row["orders"] for row in data["rows"]), 3)
        for bucket in data["weekly"]:
            self.assertEqual((bucket["week"], bucket["orders"], bucket["splits"], bucket["splitRate"]),
                             ("2026-11-29", 2, 1, 50.0))
        detail = selection(data, "品类 A", "sku", "x", "shipped", False, 5, 20)
        self.assertEqual((detail["page"], detail["total"], detail["rows"][0]["sku"]), (1, 1, "X"))

    def test_product_line_scopes_totals_categories_and_trends_by_platform_and_sku(self):
        with duckdb.connect() as con:
            con.execute("""
                CREATE TABLE fct_order(
                    履约单号 VARCHAR, 平台 VARCHAR, 订单号 VARCHAR, 仓库 VARCHAR, 状态 VARCHAR,
                    签出时间 TIMESTAMP, 支付时间 TIMESTAMP
                );
                INSERT INTO fct_order VALUES
                    ('F1','PC1','SO1','XC01','已完成','2026-11-15','2026-11-14'),
                    ('F2','PC1','SO1','NF01','已完成','2026-11-16','2026-11-14'),
                    ('F3','PC2','SO1','NF01','已完成','2026-11-16','2026-11-14');
                CREATE TABLE v_order_sku(履约单号 VARCHAR, sku VARCHAR, 商品名称 VARCHAR, 类目 VARCHAR, 数量 INTEGER);
                INSERT INTO v_order_sku VALUES
                    ('F1',' 00abc ','商品 A','品类 A',2),
                    ('F2','OTHER','商品 B','品类 A',3),
                    ('F3','00ABC','商品 A','品类 A',5);
            """)
            mapping = {"短款": [("PC1", "00ABC")]}
            with patch("app.core.duck", side_effect=con.cursor), patch("app.product_lines.load", return_value=mapping):
                all_data = report.__wrapped__(None, 30)
                data = report.__wrapped__(None, 30, product_line="短款")
                empty = report.__wrapped__(None, 30, product_line="未知品线")
                trend = trends.__wrapped__(None, "shipped", None, "week", ("00ABC",), "", (), product_line="短款")
        self.assertEqual(all_data["summary"]["shipped"], 10)
        self.assertEqual(data["weekly"][-1]["domestic"], 2)
        self.assertEqual(data["summary"]["splits"], 1)
        self.assertEqual(data["summary"]["shipped"], 2)
        self.assertEqual(data["categories"][0]["shipped"], 2)
        self.assertEqual(data["rows"][0]["sku"], "00ABC")
        self.assertEqual(empty["summary"]["shipped"], 0)
        self.assertEqual(trend["series"][0]["values"][-1], {"total": 2, "domestic": 2, "share": 100.0})

    def test_product_line_rates_match_platform_and_deduplicate_orders_within_scope(self):
        with duckdb.connect() as con:
            con.execute("""
                CREATE TABLE fct_order AS SELECT * FROM (VALUES
                    ('F1','PC1','SO1','XC01','已完成',TIMESTAMP '2026-11-15',TIMESTAMP '2026-11-14'),
                    ('F2','PC1','SO1','NF01','已完成',TIMESTAMP '2026-11-16',TIMESTAMP '2026-11-14'),
                    ('F3','PC2','SO1','NF01','已完成',TIMESTAMP '2026-11-16',TIMESTAMP '2026-11-14'),
                    ('F4','PC1','SO2','未知仓','已完成',TIMESTAMP '2026-11-16',TIMESTAMP '2026-11-14')
                ) AS t(履约单号,平台,订单号,仓库,状态,签出时间,支付时间);
                CREATE TABLE v_order_sku AS SELECT * FROM (VALUES
                    ('F1',' A ','商品 A','头套',2), ('F2','A','商品 A','头套',3),
                    ('F2','B','商品 B','头套',1), ('F3','A','商品 A','头套',4), ('F4','A','商品 A','头套',5)
                ) AS t(履约单号,sku,商品名称,类目,数量);
            """)
            mapping = {"品线甲": [("PC1", "A")], "品线乙": [("PC1", "B")]}
            with patch.object(product_lines, "load", return_value=mapping):
                report_data = calculate_lines(con, None)
                category_only = calculate_lines(con, None, category="不存在")
                unmatched = calculate_lines(con, None, product_line=product_lines.UNMATCHED)
                drill = calculate(con, 0, product_line=product_lines.UNMATCHED)
        rows = {row["productLine"]: row for row in report_data["rows"]}
        self.assertEqual((rows["品线甲"]["shipped"], rows["品线甲"]["overseasRate"], rows["品线甲"]["splitRate"]), (10, 30, 50))
        self.assertEqual((rows["品线乙"]["orders"], rows["品线乙"]["splits"]), (1, 1))
        self.assertEqual((report_data["summary"]["orders"], report_data["summary"]["splits"],
                          report_data["summary"]["shipped"]), (3, 1, 15))
        self.assertEqual(unmatched["rows"], [rows[product_lines.UNMATCHED]])
        self.assertEqual(drill["summary"]["shipped"], 4)
        self.assertEqual(category_only["rows"], [])
        result = line_selection(report_data, "未匹配", "overseasRate", False, 1, 10)
        self.assertEqual(result["rows"], unmatched["rows"])

    def test_trends_use_sunday_weeks_and_keep_partial_week_out_of_comparison(self):
        con = duckdb.connect()
        con.execute("""
            CREATE TABLE fct_order(履约单号 VARCHAR, 仓库 VARCHAR, 状态 VARCHAR, 签出时间 TIMESTAMP);
            INSERT INTO fct_order VALUES
                ('F1','XC01','已完成','2026-11-08 12:00'),
                ('F2','XC01','已完成','2026-11-15 12:00'),
                ('F3','NF01','已完成','2026-11-16 12:00'),
                ('F4','XC01','已完成','2026-11-28 14:00'),
                ('F5','XC01','已完成','2026-11-30 10:00');
            CREATE TABLE v_order_sku(履约单号 VARCHAR, sku VARCHAR, 数量 INTEGER);
            INSERT INTO v_order_sku VALUES ('F1','X',1), ('F2','X',6), ('F3','X',4), ('F4','X',12), ('F5','X',8);
        """)
        with patch("app.core.duck", return_value=con):
            data = trends.__wrapped__(None, "shipped", date(2026,11,28), "week", ("X",), "", (), datetime(2026,11,28,12))
        self.assertEqual(data["periods"], ["2026-11-08","2026-11-15","2026-11-22"])
        self.assertEqual(data["complete"], ["2026-11-08","2026-11-15"])
        self.assertEqual(data["series"][0]["values"], [
            {"total":1,"domestic":1,"share":100.0}, {"total":10,"domestic":6,"share":60.0},
            {"total":0,"domestic":0,"share":None}])

    def test_trend_period_switch_preserves_selected_weeks_and_start(self):
        from app.pages_api import _cond
        from app.filter_time import REPORTING_WEEKS

        chosen_weeks = tuple(key for key, (begin, _) in REPORTING_WEEKS.items()
                             if begin in (date(2026,11,8), date(2026,11,22)))
        cutoff = datetime(2026,11,9,12)
        cond, args = _cond(month='2026-11', week=','.join(chosen_weeks), start=cutoff.isoformat(timespec='minutes'))
        con = duckdb.connect()
        con.execute("""
            CREATE TABLE fct_order(履约单号 VARCHAR, 仓库 VARCHAR, 状态 VARCHAR, 签出时间 TIMESTAMP);
            INSERT INTO fct_order VALUES
                ('F1','XC01','已完成','2026-10-30 12:00'),
                ('F2','XC01','已完成','2026-11-09 11:00'),
                ('F3','XC01','已完成','2026-11-09 12:00'),
                ('F4','XC01','已完成','2026-11-16 12:00'),
                ('F5','NF01','已完成','2026-11-22 12:00'),
                ('F6','XC01','已完成','2026-12-01 12:00');
            CREATE TABLE v_order_sku(履约单号 VARCHAR, sku VARCHAR, 数量 INTEGER);
            INSERT INTO v_order_sku VALUES ('F1','X',10), ('F2','X',12), ('F3','X',3), ('F4','X',15), ('F5','X',2), ('F6','X',1);
        """)
        with patch("app.core.duck", side_effect=lambda: con.cursor()):
            data = {period: trends.__wrapped__(None, "shipped", date(2026,11,30), period, ("X",), cond, args,
                                               start_limit=cutoff, months=("2026-11",), weeks=chosen_weeks)
                    for period in ("week", "month")}
        con.close()
        self.assertEqual(data["week"]["periods"], ["2026-11-08", "2026-11-22"])
        self.assertEqual(data["week"]["complete"], ["2026-11-22"])
        self.assertEqual(data["month"]["periods"], ["2026-11-01"])
        self.assertEqual(data["month"]["complete"], [])
        self.assertTrue(all(sum(point["total"] for point in trend["series"][0]["values"]) == 5
                            for trend in data.values()))
