"""Enforce the site capability matrix and bounded downloads with synthetic data."""
from io import BytesIO
from openpyxl import load_workbook
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import duckdb

from app import core, exports, ops_auth, pages_api, tracking_full
from init_ops import SCHEMA
from test.ops_fastapi import Browser, ENV, SITE


def exported(body):
    sheet = load_workbook(BytesIO(body)).active
    labels, *rows = sheet.values
    return [dict(zip(labels, row)) for row in rows]


class RoleCapabilityTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.facts = folder / "facts.duckdb"
        self.enterContext(patch.object(core, "DUCK_DB", self.facts))
        self.enterContext(patch.object(core, "OPS_DB", folder / "ops.db"))
        self.enterContext(patch.dict("os.environ", {**ENV, "FULFILLMENT_HUB_SITE": "true"}, clear=True))
        self.users = {}
        with core.ops() as db:
            db.executescript(SCHEMA)
            ops_auth.init_tables(db)
            for role in core.ROLES:
                db.execute("INSERT INTO users(username,password_hash,active,role,created_at) VALUES (?, ?, 1, ?, ?)",
                           (role, "test-marker", role, core.now_iso()))
                db.execute("INSERT INTO ops_oauth_identity VALUES (?,?,?)", (ops_auth.provider_key(), f"test-{role}", role))
            db.executemany("""INSERT INTO alerts(order_no,rule,rule_cn,tracking_no,shipped_at,shipped_date,evidence)
                               VALUES (?,'sample','测试预警',?,'2026-11-15 09:00:00','2026-11-15','not-for-export')""",
                           [("A", "=TEST()"), ("B", "0123456789012345")])
        for role in core.ROLES:
            sid, _ = core.create_session(role)
            browser = Browser()
            browser.cookies[core.SESSION_COOKIE] = sid
            self.users[role] = (browser, {"origin": SITE, "x-csrf-token": core.csrf_token(sid)})

    def request(self, role, path, method="GET", body=None):
        browser, headers = self.users[role]
        return browser.request(path, method, body, headers)

    def test_business_report_routes_require_role_and_session(self):
        for path in ('/api/complaints', '/api/winit/inventory', '/api/fulfillment-costs'):
            self.assertEqual(Browser().request(path)[0], 401, path)
            self.assertEqual(self.request('viewer', path)[0], 403, path)
        for path in ('/api/winit/inventory', '/api/fulfillment-costs'):
            self.assertEqual(self.request('cs', path)[0], 403, path)
        self.assertEqual(
            json.loads(self.request('cs', '/api/me')[2]).get('businessReports'),
            {'complaints': False, 'inventory': False, 'fees': False},
        )
        with patch.dict('os.environ', {'FULFILLMENT_OPEN_TEST': 'true'}):
            self.assertEqual(Browser().request('/api/complaints')[0], 403)

    def test_role_matrix_blocks_direct_api_writes(self):
        slug = next(iter(pages_api.rules.RULES_BY_KEY))
        config_paths = [
            ("/api/overview/channel-groups", {"revision": 0, "groups": []}),
            ("/api/channel-track-rules", {"revision": 0, "rules": []}),
            (f"/api/rules/business/{slug}", {"enabled": True, "level": "中", "threshold": 1}),
            ("/api/rules/channel-sla", {"channel": "test", "days": 3, "targets": {"d3": 50, "d5": 80, "d6": 90}}),
        ]
        with patch.object(pages_api, "save_configuration", return_value={"ok": True}) as save:
            for role in ("viewer", "cs"):
                for path, body in config_paths:
                    self.assertEqual(self.request(role, path, "PUT", body)[0], 403, path)
                self.assertEqual(self.request(role, "/api/17track/full-pull", "POST")[0], 403)
            save.assert_not_called()
            for path, body in config_paths:
                self.assertEqual(self.request("logistics", path, "PUT", body)[0], 200, path)
            self.assertEqual(save.call_count, 2)
        with patch.object(tracking_full, "available", return_value=False):
            self.assertEqual(self.request("logistics", "/api/17track/full-pull", "POST")[0], 503)
        for role in ("logistics", "cs", "viewer"):
            self.assertEqual(self.request(role, "/permissions")[0], 403)
            self.assertEqual(self.request(role, "/api/permissions/accounts/4/role", "PUT",
                                          {"role": "admin", "expected_role": "viewer"})[0], 403)
        for role, expected in {"admin": (True, True, True, True), "logistics": (True, True, True, True),
                               "cs": (True, False, True, False), "viewer": (False, False, False, False)}.items():
            capabilities = json.loads(self.request(role, "/api/me")[2])["capabilities"]
            self.assertEqual(tuple(capabilities[name] for name in ("archive", "configure", "export", "sync")), expected)

    def test_service_can_archive_and_undo_but_viewer_cannot_edit(self):
        with duckdb.connect(str(self.facts)) as con:
            con.execute("CREATE TABLE fct_order AS SELECT 'A' AS 履约单号,'已出库' AS 状态")
        change = {"order_no": "A", "rule": "sample", "action": "archive"}
        path = "/api/alerts/action"
        self.assertEqual(self.request("viewer", path, "POST", change)[0], 403)
        self.assertEqual(self.request("viewer", "/api/alerts/batch", "POST", {"action": "archive", "items": [change]})[0], 403)
        self.assertEqual(self.request("viewer", "/api/orders/A/notes", "POST", {"body": "test"})[0], 403)
        with patch.object(core, "active_facts", return_value="fct_order"):
            self.assertEqual(self.request("cs", "/api/orders/A/notes", "POST", {"body": "test"})[0], 200)
        status, _, body = self.request("cs", path, "POST", change)
        self.assertEqual(status, 200)
        undo = {**change, "action": "undo_archive", "handle_at": json.loads(body)["handle_at"]}
        self.assertEqual(self.request("cs", path, "POST", undo)[0], 200)
        batch = {"action": "archive", "items": [{"order_no": "B", "rule": "sample"}]}
        self.assertEqual(self.request("cs", "/api/alerts/batch", "POST", batch)[0], 200)

    def test_export_authentication_configuration_and_period_limits(self):
        for name in ("channel-groups", "track", "alerts", "channels"):
            path = "/api/exports/" + name
            self.assertEqual(Browser().request(path, "POST")[0], 401)
            self.assertEqual(self.request("viewer", path, "POST")[0], 403)
            self.assertEqual(self.users["cs"][0].request(path, "POST")[0], 403)
        for role in ("admin", "logistics", "cs"):
            status, headers, body = self.request(role, "/api/exports/channel-groups", "POST")
            self.assertEqual(status, 200)
            self.assertIn(b"attachment", headers[b"content-disposition"])
            self.assertIn("groups", json.loads(body))
        self.assertEqual(self.request("viewer", "/api/overview/channel-groups")[0], 200)
        for query in ("", "?month=[]", "?month=2026-01,2026-02", "?start=2026-01-01&end=2026-02-01", "?size=201&month=2026-11"):
            self.assertEqual(self.request("cs", "/api/exports/alerts" + query, "POST")[0], 422, query)

    def test_main_bulk_download_interfaces_are_not_exposed(self):
        for role in ("viewer", "admin"):
            for path in ("/api/alerts?export=all&size=1", "/api/alerts?export=tracks&size=1",
                         "/api/track?export=tracks&size=1", "/api/channel-track-exceptions?export=all&size=1"):
                self.assertEqual(self.request(role, path.replace("/api/", "/api/exports/"))[0], 405
                                 if path.startswith(("/api/alerts?", "/api/track?")) else 404)
        with patch("app.api._with_transport_times"):
            status, headers, body = self.request("viewer", "/api/alerts?export=all&size=1")
        self.assertEqual(status, 200)
        self.assertNotIn(b"content-disposition", headers)
        self.assertLessEqual(len(json.loads(body)["rows"]), 1)

    def test_new_reports_require_a_session(self):
        for path in ("/api/sku-analysis", "/api/sku-analysis/trends", "/api/overview/timing?basis=paid",
                     "/api/channel-trends?key=sample", "/api/channel-members?key=sample",
                     "/api/regional-analysis?detail=attainment"):
            self.assertEqual(Browser().request(path)[0], 401, path)

    def test_pending_order_page_groups_only_visible_hits_before_paging_and_export(self):
        self.enterContext(patch("app.api._with_transport_times"))
        with core.ops() as db:
            db.execute("UPDATE alerts SET level='高', days=7, is_main=0")
            db.executemany("""INSERT INTO alerts(order_no,rule,rule_cn,tracking_no,shipped_date,days,level,is_main)
                              VALUES ('A',?,?,?,'2026-11-15',2,'紧急',1)""",
                           [("no_update", "物流断更", "=TEST()"), ("old", "历史", "=TEST()")])
            db.execute("INSERT INTO alert_state(order_no,rule,status,updated_at) VALUES ('A','old','archived','2026-11-16')")
        query = "?by_order=true&month=2026-11&size=1&sort=order"

        def page(extra=""):
            status, _, body = self.request("viewer", "/api/alerts" + query + extra)
            self.assertEqual(status, 200, body)
            return json.loads(body)

        first = page()
        self.assertEqual((first["total"], first["hit_count"], first["multi_order_count"]), (2, 3, 1))
        self.assertEqual(sum(r["n"] for r in first["summary"]), 3)
        self.assertEqual([h["rule"] for h in first["rows"][0]["hits"]], ["no_update", "sample"])
        self.assertEqual(page("&page=2")["rows"][0]["order_no"], "B")
        self.assertEqual(page("&page=3")["rows"], [])
        self.assertEqual(page("&main_only=true")["total"], 1)
        self.assertEqual(page("&rule=missing")["hit_count"], 0)
        self.assertNotIn("hits", page("&view=archive")["rows"][0])
        path = "/api/exports/alerts" + query
        self.assertEqual(self.request("viewer", path, "POST")[0], 403)
        rows = exported(self.request("cs", path, "POST")[2])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["预警"], "物流断更 / 测试预警")
        self.assertEqual(rows[0]["级别"], "紧急 / 高")
        self.assertEqual(rows[0]["异常持续天数"], "2.0 / 7.0")
        self.assertEqual(exported(self.request("cs", path + "&page=2", "POST")[2])[0]["履约单号"], "B")
        filtered = page("&rule=no_update")
        self.assertEqual((filtered["total"], filtered["hit_count"]), (1, 1))
        items = [{"order_no": r["order_no"], "rule": h["rule"]} for r in filtered["rows"] for h in r["hits"]]
        status, _, _ = self.request("cs", "/api/alerts/batch", "POST", {"action": "resolve", "items": items})
        self.assertEqual(status, 200)
        self.assertEqual(page()["hit_count"], 2)
        self.assertEqual(page()["rows"][0]["rule"], "sample")
        self.assertEqual(page()["multi_order_count"], 0)
        self.assertEqual(page("&main_only=true")["total"], 0)
        self.assertEqual(page("&rule=no_update")["total"], 0)

    def test_alert_exports_are_paged_audited_and_share_a_site_cap(self):
        path = "/api/exports/alerts?month=2026-11&size=1&sort=order"
        with patch.object(exports, "MAX_DETAIL_SCOPE", 1):
            self.assertEqual(self.request("cs", path, "POST")[0], 422)
        with patch.object(exports, "DETAIL_DAILY_LIMIT", 1), patch("app.api._with_transport_times"):
            status, headers, body = self.request("cs", path, "POST")
            self.assertEqual(status, 200)
            self.assertEqual(headers[b"cache-control"], b"private, no-store")
            rows = list(exported(body))
            self.assertEqual([(row["履约单号"], row["运单号"]) for row in rows], [("A", "=TEST()")])
            self.assertNotIn("not-for-export", str(exported(body)))
            self.assertEqual(self.request("admin", path + "&page=2", "POST")[0], 429)
        with core.ops() as db:
            audit = db.execute("SELECT actor,target,detail FROM audit_log WHERE action='dashboard_export'").fetchall()
        self.assertEqual([(row[0], row[1], json.loads(row[2])) for row in audit], [("cs", "pending_alerts", {"rows": 1})])

    def test_track_download_only_contains_the_requested_filtered_page(self):
        with duckdb.connect(str(self.facts)) as con:
            con.execute('''CREATE TABLE facts AS SELECT id AS 履约单号, 'not-for-export' AS 订单号,
                id AS 快递单号,id AS 单号归一,'P' AS 平台,'W' AS 仓库,'UPS' AS 物流商,'UPS' AS C端承运商,'C' AS 当前渠道,
                '美国' AS 目的国中文,'已出库' AS 状态, stamp AS 支付时间, stamp AS 创建时间, stamp AS 签出时间,
                stamp::date AS 创建日期,strftime(stamp,'%Y-%m') AS 创建月份,
                NULL::TIMESTAMP AS 签收时间,NULL::TIMESTAMP AS 签收北京时间,NULL::VARCHAR AS 签收时区,
                NULL::INTEGER AS 物流分钟,0 AS 已签收
                FROM (VALUES ('A','2026-11-15'::TIMESTAMP), ('B','2026-11-18'::TIMESTAMP),
                             ('C','2026-12-02'::TIMESTAMP)) s(id,stamp);
                CREATE TABLE tracking AS SELECT 履约单号,NULL::TIMESTAMP AS 签收时间,NULL::VARCHAR AS 签收当地时间,
                  'InTransit' AS 状态,'运输中' AS 状态中文,NULL::VARCHAR AS 子状态,NULL::TIMESTAMP AS 最新事件时间,
                  NULL::VARCHAR AS 最新事件当地时间,NULL::VARCHAR AS 最新描述,NULL::VARCHAR AS 地点,0 AS 停滞天数,
                  NULL::INTEGER AS 回补运输商代码,NULL::INTEGER AS carrier,NULL::TIMESTAMP AS 查询时间,
                  NULL::VARCHAR AS 回补状态,0 AS 逐条事件数,'运输中' AS 状态标签,NULL::VARCHAR AS 核对结果,false AS 未注册
                FROM facts''')
        def reporting(_, facts, **kwargs):
            return f'''(SELECT *,NULL::TIMESTAMP AS "17TRACK妥投UTC",NULL::TIMESTAMP AS "统计妥投北京时间",
                              NULL::TIMESTAMP AS "妥投时效终点", NULL::VARCHAR AS "妥投统计来源",
                              NULL::VARCHAR AS "WMS时间口径" FROM {facts})'''
        with patch.multiple(core, order_facts=lambda _: "facts", active_facts=lambda _: "facts"), patch.multiple(
            pages_api, delivery_facts=lambda con, facts: facts, reporting_facts=reporting, fill_local_times=lambda *args: None
        ), patch.object(pages_api.track_lookup, "source", return_value="tracking"):
            path = "/api/exports/track?" + urlencode({"month": "2026-11", "size": 1, "sort": "签出时间"})
            with patch.object(exports, "MAX_DETAIL_SCOPE", 1):
                self.assertEqual(self.request("logistics", path, "POST")[0], 422)
            status, _, body = self.request("logistics", path, "POST")
            self.assertEqual(status, 200, body)
            self.assertNotIn("not-for-export", str(exported(body)))
            self.assertEqual([row["履约单号"] for row in exported(body)], ["B"])
            status, _, body = self.request("logistics", path + "&page=2&rule=sample", "POST")
            self.assertEqual(status, 200, body)
            self.assertEqual([row["履约单号"] for row in exported(body)], ["A"])
            status, _, body = self.request("viewer", path.replace("/exports", "") + "&part=rows")
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["rows"][0]["履约单号"], "B")

            with duckdb.connect(str(self.facts)) as con:
                con.execute("UPDATE facts SET 签出时间=NULL, 快递单号=NULL, 单号归一=NULL, 支付时间=NULL WHERE 履约单号='C'")
                con.execute("DELETE FROM tracking WHERE 履约单号='C'")
            created = "/api/track?start=2026-12-02&end=2026-12-02&part=rows&coverage=unshipped"
            status, _, body = self.request("viewer", created)
            self.assertEqual(status, 200, body)
            self.assertEqual([r["履约单号"] for r in json.loads(body)["rows"]], ["C"])
            status, _, body = self.request("viewer", created + "&date_basis=shipped")
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["rows"], [])

            with duckdb.connect(str(self.facts)) as con:
                con.execute("UPDATE facts SET 状态='待签出' WHERE 履约单号='C'")
            covered = "/api/track?part=rows&fulfillment=channel_coverage"
            for basis, count in (("created", 3), ("shipped", 2), ("paid", 2)):
                status, _, body = self.request("viewer", covered + "&date_basis=" + basis)
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body)["total"], count)
            status, _, body = self.request("viewer", "/api/track?part=rows&fulfillment=dispatched")
            self.assertEqual(json.loads(body)["total"], 2)

            with duckdb.connect(str(self.facts)) as con:
                con.execute("UPDATE facts SET 状态='仓库异常' WHERE 履约单号='C'")
                con.execute("UPDATE facts SET 状态='物流异常' WHERE 履约单号='B'")
            status, _, body = self.request("viewer", "/api/track?part=rows&fulfillment=dispatched")
            self.assertEqual(status, 200, body)
            self.assertCountEqual([r["履约单号"] for r in json.loads(body)["rows"]], ["A", "B"])
            status, _, body = self.request("viewer", covered)
            self.assertEqual(status, 200, body)
            self.assertCountEqual([r["履约单号"] for r in json.loads(body)["rows"]], ["A", "B"])
            scope = "/api/track?month=2026-12&fulfillment=warehouse_exception"
            for url in (scope + "&part=rows", created, created + "&fulfillment=active"):
                status, _, body = self.request("viewer", url)
                self.assertEqual(status, 200, body)
                self.assertEqual([r["状态"] for r in json.loads(body)["rows"]], ["仓库异常"])
            status, _, body = self.request("viewer", "/api/track?part=summary&fulfillment=warehouse_exception")
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["total"], 1)
            status, _, body = self.request("logistics", scope.replace("/track", "/exports/track"), "POST")
            self.assertEqual(status, 200, body)
            self.assertEqual([(r["履约单号"], r["履约状态"]) for r in exported(body)], [("C", "仓库异常")])

            with duckdb.connect(str(self.facts)) as con:
                con.execute("UPDATE facts SET 状态='已取消' WHERE 履约单号='C'")
            for query, count in (("",1),("&fulfillment=canceled",1),("&fulfillment=active",0),("&fulfillment=warehouse_exception",0),("&coverage=unshipped",0)):
                status, _, body = self.request("viewer", created.split("&coverage")[0] + query)
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body)["total"], count)

    def test_channel_summary_export_follows_selected_day_mode(self):
        report = {"basis": "shipped", "dimension": "group", "rows": [{
            "channel": "示例渠道", "orders": 120, "deliveryRates": {"2": 75}, "workdayDeliveryRates": {"2": 80},
        }, {"channel": "不足最小单量", "orders": 20}]}
        with patch.object(core, "snapshot_key", return_value="fixture"), patch.object(pages_api, "_channel_report", return_value=report):
            status, _, body = self.request("cs", "/api/exports/channels?dimension=group&day_mode=workday&min_n=100", "POST")
            self.assertEqual(status, 200)
            with patch.object(pages_api, "_channel_report", return_value=report) as query:
                self.assertEqual(self.request("viewer", "/api/channels?basis=created&date_basis=paid")[0], 200)
                self.assertEqual(query.call_args.args[3], "created")
                self.assertEqual(query.call_args.args[6], "paid")
            rows = list(exported(body))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["2天内妥投率（工作日，%，按总单量）"], 80)
            self.assertEqual(rows[0]["自定义渠道"], "示例渠道")
