"""Verify bounded fee summaries, RBAC, and incremental snapshot build/apply with synthetic data."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook

from app import complaints, core, hub_business, ops_auth
from deploy.apply_hub_business import apply_snapshot, inspect_snapshot
from deploy.build_hub_business import build
from init_ops import SCHEMA
from test.ops_fastapi import Browser, ENV, SITE


def _create_synthetic_source(root: Path, *, extra_fee: tuple | None = None):
    ops = root / "ops.db"
    ref = root / "reference"
    ref.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(ops)) as db:
        db.executescript(complaints.SCHEMA + """
            CREATE TABLE winit_sync_state (dataset TEXT PRIMARY KEY, synced_at TEXT, error TEXT, snapshot_day TEXT);
            CREATE TABLE winit_stock (
                day TEXT, warehouse TEXT, warehouse_name TEXT, sku TEXT, name TEXT, specification TEXT,
                returns TEXT, onhand INTEGER, available INTEGER, pending INTEGER, frozen INTEGER, inbound INTEGER, doi REAL
            );
            CREATE TABLE winit_age_daily (
                day TEXT, warehouse TEXT, warehouse_name TEXT, band INTEGER, currency TEXT,
                row_count INTEGER, regular_rows INTEGER, units INTEGER, amount TEXT
            );
            CREATE TABLE winit_fee (
                id TEXT PRIMARY KEY, outbound TEXT, package TEXT, tracking TEXT, charge TEXT, name TEXT,
                amount TEXT, currency TEXT, charged_at TEXT, adjustment INTEGER
            );
            CREATE TABLE fulfillment_fee_ledger (
                source TEXT, id TEXT, order_no TEXT, outbound TEXT, package TEXT, tracking TEXT,
                charge TEXT, name TEXT, amount TEXT, currency TEXT, charged_at TEXT, adjustment INTEGER
            );
            INSERT INTO winit_sync_state VALUES
                ('stock','2026-12-09T10:00:00+08:00',NULL,'2026-12-09'),
                ('age','2026-12-09T10:00:00+08:00',NULL,'2026-12-08'),
                ('fees','2026-12-09T10:30:00+08:00',NULL,'2026-12-09');
            INSERT INTO complaint_month VALUES ('2026-11','2026-12-08T08:00:00+00:00');
            INSERT INTO complaint_channel VALUES ('2026-11','GOFO',100,8,2);
            INSERT INTO complaint_tag VALUES ('2026-11','GOFO','查轨迹',8);
            INSERT INTO winit_stock VALUES
                ('2026-12-09','US01','US East','SKU1','Test Item','','N',10,8,1,0,2,5.0);
            INSERT INTO winit_age_daily VALUES
                ('2026-12-08','US01','US East',0,'USD',2,2,10,'12.50');
            INSERT INTO winit_fee VALUES
                ('W1','OB1','P1','T1','1000010','最后一公里派送费','10.10','USD','2026-12-08 01:00:00',0),
                ('W2','OB1','P1','T1','3000011','出库处理费','2.25','USD','2026-12-08 02:00:00',0),
                ('W3','OB2','P2','T2','1000010','最后一公里派送费','-1.00','USD','2026-12-09 03:00:00',1);
            INSERT INTO fulfillment_fee_ledger VALUES
                ('3PE','TPE1','O1','','','TR1','3pe:运费','运费','100.50','CNY','2026-11-28 00:00:00',0),
                ('3PE','TPE2','O2','','','TR2','3pe:运费','运费','-10.00','CNY','2026-11-28 00:00:00',1),
                ('yunexpress','YT1','','','','TY1','yunexpress:挂号费','挂号费','20.40','CNY','2026-12-08 05:00:00',0),
                ('yunexpress','YT2','','','','TY1','yunexpress:速递运费','速递运费','30.60','CNY','2026-12-08 05:00:00',0);
        """)
        if extra_fee:
            db.execute("INSERT INTO winit_fee VALUES (?,?,?,?,?,?,?,?,?,?)", extra_fee)
        db.commit()

    wb = Workbook()
    ws = wb.active
    ws.title = "SKU品线清单"
    ws.append(["所属平台", "实发SKU", "品线"])
    ws.append(["PC1", "SKU1", "LineA"])
    ws.append(["PC1", "CONFLICT", "LineA"])
    ws.append(["PC1", "CONFLICT", "LineB"])
    wb.save(ref / "sku-product-lines.xlsx")


class HubBusinessAndFeeTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.folder / "source"
        self.source.mkdir()
        _create_synthetic_source(self.source)
        self.site_dir = self.folder / "site"
        self.site_dir.mkdir()
        self.ops_db = self.site_dir / "ops.db"
        self.enterContext(patch.object(core, "OPS_DB", self.ops_db))
        self.enterContext(patch.dict("os.environ", {**ENV, "FULFILLMENT_HUB_SITE": "true"}, clear=True))
        self.users = {}
        with core.ops() as db:
            db.executescript(SCHEMA)
            ops_auth.init_tables(db)
            for role in core.ROLES:
                db.execute(
                    "INSERT INTO users(username,password_hash,active,role,created_at) VALUES (?,?,1,?,?)",
                    (role, "synthetic", role, core.now_iso()),
                )
                db.execute(
                    "INSERT INTO ops_oauth_identity VALUES (?,?,?)",
                    (ops_auth.provider_key(), f"sub-{role}", role),
                )
        for role in core.ROLES:
            sid, _ = core.create_session(role)
            browser = Browser()
            browser.cookies[core.SESSION_COOKIE] = sid
            self.users[role] = (browser, {"origin": SITE, "x-csrf-token": core.csrf_token(sid)})

    def request(self, role, path):
        browser, headers = self.users[role]
        return browser.request(path, "GET", None, headers)

    def test_full_build_fee_api_rbac_and_incremental_delta_sync(self):
        full_file = self.folder / "full.sqlite3"
        built = build(self.source, full_file)
        self.assertFalse(built["unchanged"])
        self.assertEqual(built["conflicts"], 1)
        self.assertEqual(built["tables"]["sku_line"], 1)

        applied = apply_snapshot(full_file, expected_sha=built["sha256"])
        self.assertEqual(applied["mode"], "full")
        self.assertTrue(hub_business.snapshot_path().is_file())

        # RBAC checks: fees only for admin & logistics
        self.assertEqual(Browser().request("/api/hub-fees")[0], 401)
        self.assertEqual(self.request("viewer", "/api/hub-fees")[0], 403)
        self.assertEqual(self.request("cs", "/api/hub-fees")[0], 403)
        self.assertEqual(
            json.loads(self.request("logistics", "/api/me")[2])["businessReports"],
            {"complaints": True, "inventory": True, "fees": True},
        )
        self.assertEqual(
            json.loads(self.request("cs", "/api/me")[2])["businessReports"],
            {"complaints": True, "inventory": False, "fees": False},
        )

        # Exact Decimal currency-separated totals
        status, headers, body = self.request("logistics", "/api/hub-fees?days=0&period=month")
        self.assertEqual((status, headers[b"cache-control"]), (200, b"private, no-store"))
        payload = json.loads(body)
        totals = {row["currency"]: row for row in payload["totalsByCurrency"]}
        self.assertEqual(totals["USD"]["amount"], "11.35")
        self.assertEqual(totals["USD"]["regularAmount"], "12.35")
        self.assertEqual(totals["USD"]["adjustmentAmount"], "-1.00")
        self.assertEqual(totals["CNY"]["amount"], "141.50")
        self.assertEqual(totals["CNY"]["regularAmount"], "151.50")
        self.assertEqual(totals["CNY"]["adjustmentAmount"], "-10.00")

        # Exclude adjustments
        no_adj = json.loads(self.request("admin", "/api/hub-fees?days=0&include_adjustments=false")[2])
        self.assertEqual({r["currency"]: r["amount"] for r in no_adj["totalsByCurrency"]}, {"CNY": "151.50", "USD": "12.35"})

        # Source filter
        yt = json.loads(self.request("admin", "/api/hub-fees?days=0&source=yunexpress&period=day")[2])
        self.assertEqual(len(yt["bySource"]), 1)
        self.assertEqual(yt["bySource"][0]["amount"], "51.00")
        self.assertEqual(yt["bySource"][0]["billed"], 1)

        # Incremental delta when unchanged -> no-op
        remote_meta = inspect_snapshot()
        noop_file = self.folder / "noop.sqlite3"
        noop = build(self.source, noop_file, delta_from=remote_meta)
        self.assertTrue(noop["unchanged"])
        self.assertFalse(noop_file.exists())

        # Modify ONLY winit_fee in source -> incremental delta should include ONLY 'fees'
        with closing(sqlite3.connect(self.source / "ops.db")) as db:
            db.execute(
                "INSERT INTO winit_fee VALUES ('W4','OB3','P3','T3','1000010','最后一公里派送费','5.00','USD','2026-12-09 04:00:00',0)"
            )
            db.commit()
        delta_file = self.folder / "delta.sqlite3"
        delta = build(self.source, delta_file, delta_from=remote_meta)
        self.assertFalse(delta["unchanged"])
        self.assertEqual(delta["changed_datasets"], ["fees"])
        self.assertEqual(set(delta["tables"]), {"fee_daily_summary", "fee_charge_daily"})

        # Bad SHA must fail closed
        with self.assertRaises(ValueError):
            apply_snapshot(delta_file, expected_sha="0" * 64)

        delta_applied = apply_snapshot(delta_file, expected_sha=delta["sha256"])
        self.assertEqual(delta_applied["mode"], "delta")
        self.assertEqual(delta_applied["applied_datasets"], ["fees"])

        # Verify updated USD total and intact stock/complaints
        after = json.loads(self.request("admin", "/api/hub-fees?days=0")[2])
        after_totals = {r["currency"]: r["amount"] for r in after["totalsByCurrency"]}
        self.assertEqual(after_totals["USD"], "16.35")
        self.assertEqual(after_totals["CNY"], "141.50")
        self.assertEqual(json.loads(self.request("cs", "/api/complaints")[2])["summary"]["negative"], 2)
        self.assertEqual(json.loads(self.request("admin", "/api/hub-warehouse?mode=stock")[2])["total"], 1)
