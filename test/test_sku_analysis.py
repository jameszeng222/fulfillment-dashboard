import unittest
from unittest.mock import patch

import duckdb

from app.sku_analysis import report, selection


class SkuAnalysisTest(unittest.TestCase):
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
            data = report.__wrapped__(None, 30, (), ())
        category = data["categories"][0]
        self.assertEqual((category["skus"], category["orders"], category["splits"]), (2, 2, 1))
        self.assertEqual((category["shipped"], category["domestic"], category["paidShipped"]), (10, 5, 5))
        self.assertEqual(sum(row["orders"] for row in data["rows"]), 3)
        detail = selection(data, "品类 A", "sku", "x", "shipped", False, 5, 20)
        self.assertEqual((detail["page"], detail["total"], detail["rows"][0]["sku"]), (1, 1, "X"))
