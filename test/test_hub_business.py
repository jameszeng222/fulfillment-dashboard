"""Bounded business data: snapshot build/apply, ops export/apply, and role gating."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from app import complaints, core, ops_auth
from deploy.apply_hub_business import apply_snapshot, inspect_snapshot
from deploy.apply_hub_ops import apply_package
from deploy.build_hub_business import build
from deploy.export_hub_ops import build as build_ops
from init_ops import SCHEMA
from test.ops_fastapi import Browser, ENV, SITE


def _synthetic_source(root: Path):
    ref = root / "reference"
    ref.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "ops.db")) as db:
        db.executescript(complaints.SCHEMA + """
            CREATE TABLE winit_sync_state (dataset TEXT PRIMARY KEY, synced_at TEXT, error TEXT, snapshot_day TEXT);
            CREATE TABLE winit_stock (day TEXT, warehouse TEXT, warehouse_name TEXT, sku TEXT, name TEXT,
                specification TEXT, returns TEXT, onhand INTEGER, available INTEGER, pending INTEGER,
                frozen INTEGER, inbound INTEGER, doi REAL);
            CREATE TABLE winit_age (day TEXT, warehouse TEXT, warehouse_name TEXT, sku TEXT, name TEXT,
                barcode TEXT, shelved TEXT, age INTEGER, units INTEGER, amount TEXT, currency TEXT, adjustment INTEGER);
            CREATE TABLE winit_age_daily (day TEXT, warehouse TEXT, warehouse_name TEXT, band INTEGER,
                currency TEXT, row_count INTEGER, regular_rows INTEGER, units INTEGER, amount TEXT);
            CREATE TABLE winit_fee (id TEXT PRIMARY KEY, outbound TEXT, package TEXT, tracking TEXT,
                charge TEXT, name TEXT, amount TEXT, currency TEXT, charged_at TEXT, adjustment INTEGER);
            CREATE TABLE fulfillment_fee_ledger (source TEXT, id TEXT, order_no TEXT, outbound TEXT,
                package TEXT, tracking TEXT, charge TEXT, name TEXT, amount TEXT, currency TEXT,
                charged_at TEXT, adjustment INTEGER);
            CREATE TABLE winit_package (outbound TEXT, package TEXT, tracking TEXT);
            INSERT INTO winit_sync_state VALUES
                ('stock','2026-12-09T10:00:00+08:00',NULL,'2026-12-09'),
                ('age','2026-12-09T10:00:00+08:00',NULL,'2026-12-08'),
                ('fees','2026-12-09T10:30:00+08:00',NULL,'2026-12-09');
            INSERT INTO complaint_month VALUES ('2026-11','2026-12-08T08:00:00+00:00');
            INSERT INTO complaint_channel VALUES ('2026-11','GOFO',100,8,2);
            INSERT INTO complaint_tag VALUES ('2026-11','GOFO','查轨迹',8);
            INSERT INTO winit_stock VALUES ('2026-12-09','US01','US East','SKU1','Test Item','','N',10,8,1,0,2,5.0);
            INSERT INTO winit_age VALUES ('2026-12-08','US01','US East','SKU1','Test Item','B1','2026-11-01',37,4,'12.50','USD',0);
            INSERT INTO winit_age_daily VALUES ('2026-12-08','US01','US East',1,'USD',1,1,4,'12.50');
            INSERT INTO winit_fee VALUES
                ('W1','OB1','P1','T1','1000010','最后一公里派送费','10.10','USD','2026-12-08 01:00:00',0),
                ('W2','OB1','P1','T1','3000011','出库处理费','2.25','USD','2026-12-08 02:00:00',0);
            INSERT INTO fulfillment_fee_ledger VALUES
                ('3PE','TPE1','O1','','','TR1','3pe:运费','运费','100.50','CNY','2026-11-28 00:00:00',0);
            INSERT INTO winit_package VALUES ('OB1','P1','T1');
        """)
    wb = Workbook()
    ws = wb.active
    ws.title = "SKU品线清单"
    ws.append(["所属平台", "实发SKU", "品线"])
    ws.append(["PC1", "SKU1", "LineA"])
    ws.append(["PC1", "CONFLICT", "LineA"])
    ws.append(["PC1", "CONFLICT", "LineB"])
    wb.save(ref / "sku-product-lines.xlsx")


class HubBusinessTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.source = folder / "source"
        self.source.mkdir()
        _synthetic_source(self.source)
        self.site = folder / "site"
        self.site.mkdir()
        self.ops_db = self.site / "ops.db"
        self.enterContext(patch.object(core, "OPS_DB", self.ops_db))
        self.enterContext(patch.dict("os.environ", {**ENV, "FULFILLMENT_HUB_SITE": "true"}, clear=True))
        with core.ops() as db:
            db.executescript(SCHEMA)
            ops_auth.init_tables(db)
        self.users = {}
        for role in core.ROLES:
            with core.ops() as db:
                db.execute("INSERT INTO users(username,password_hash,active,role,created_at) VALUES (?,?,1,?,?)",
                           (role, "synthetic", role, core.now_iso()))
                db.execute("INSERT INTO ops_oauth_identity VALUES (?,?,?)",
                           (ops_auth.provider_key(), f"sub-{role}", role))
            sid, _ = core.create_session(role)
            browser = Browser()
            browser.cookies[core.SESSION_COOKIE] = sid
            self.users[role] = (browser, {"origin": SITE, "x-csrf-token": core.csrf_token(sid)})

    def request(self, role, path):
        browser, headers = self.users[role]
        return browser.request(path, "GET", None, headers)

    def test_business_snapshot_fees_aggregates_build_apply_and_delta(self):
        full = self.site / "full.sqlite3"
        built = build(self.source, full)
        self.assertFalse(built["unchanged"])
        self.assertEqual(built["conflicts"], 1)
        applied = apply_snapshot(full, expected_sha=built["sha256"])
        self.assertEqual(applied["mode"], "full")
        self.assertIn("fees", applied["applied_datasets"])
        self.assertEqual(built["tables"]["fee_daily_summary"], 2)

        remote = inspect_snapshot()
        noop = build(self.source, self.site / "noop.sqlite3", delta_from=remote)
        self.assertTrue(noop["unchanged"])

        with closing(sqlite3.connect(self.source / "ops.db")) as db:
            db.execute("INSERT INTO winit_fee VALUES ('W3','OB2','P2','T2','1000010','最后一公里派送费','5.00','USD','2026-12-09 04:00:00',0)")
            db.commit()
        delta = build(self.source, self.site / "delta.sqlite3", delta_from=remote)
        self.assertEqual(delta["changed_datasets"], ["fees"])
        with self.assertRaises(ValueError):
            apply_snapshot(self.site / "delta.sqlite3", expected_sha="0" * 64)
        self.assertEqual(apply_snapshot(self.site / "delta.sqlite3", expected_sha=delta["sha256"])["mode"], "delta")

    def test_bounded_ops_package_and_page_permissions(self):
        package = self.site / "hub-ops.sqlite3"
        manifest = build_ops(self.source, package)
        self.assertLessEqual(max(v["rows"] for v in manifest["tables"].values()), 99_999)
        result = apply_package(package, manifest["sha256"], self.ops_db)
        self.assertIn("winit_fee", result["applied"])
        with closing(sqlite3.connect(self.ops_db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM winit_stock").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM complaint_channel").fetchone()[0], 1)

        reports = json.loads(self.request("cs", "/api/me")[2])["businessReports"]
        self.assertEqual(reports, {"complaints": True, "inventory": False, "fees": False})
        self.assertEqual(json.loads(self.request("admin", "/api/me")[2])["businessReports"],
                         {"complaints": True, "inventory": True, "fees": True})

        for path in ("/api/complaints", "/api/winit/inventory", "/api/fulfillment-costs"):
            self.assertEqual(Browser().request(path)[0], 401, path)
            self.assertEqual(self.request("viewer", path)[0], 403, path)
        self.assertEqual(self.request("cs", "/api/winit/inventory")[0], 403)
        self.assertEqual(self.request("cs", "/api/fulfillment-costs")[0], 403)
        status, headers, body = self.request("cs", "/api/complaints")
        self.assertEqual((status, headers[b"cache-control"]), (200, b"private, no-store"))
        self.assertEqual(json.loads(body)["summary"]["negative"], 2)
        status, _, body = self.request("admin", "/api/winit/inventory?mode=stock")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ready")
