"""Regression coverage for locally stored tracking data."""
from datetime import datetime
import asyncio
import unittest
from unittest.mock import patch, AsyncMock
from contextlib import nullcontext
from fastapi import Response
from app import api, wms_fulfillment
from pathlib import Path

import duckdb

import track17
from app import tracking_freshness


def shipment(index):
    event = {"time_utc": "2026-01-01T00:00:00Z", "stage": "Delivered", "description": "arrived"}
    mark = {"key_stage": "Delivered", **event}
    return {"number": f"TEST{index:09d}", "carrier": 17, "track_info": {
        "latest_event": event, "latest_status": {"status": "Delivered"},
        "milestone": [mark, mark],
        "tracking": {"providers": [{"events": [event, event]}]}}}


class LocalDetails(unittest.TestCase):
    def test_bulk_replay_preserves_duplicate_occurrences_and_clocks(self):
        with duckdb.connect() as db:
            db.execute(track17.DDL.split("CREATE OR REPLACE VIEW trk_order_link")[0])
            for name, dtype in (("运输商代码","INTEGER"),("事件承运商代码","INTEGER"),
                                ("事件承运商","VARCHAR"),("事件键","VARCHAR"),("原始顺序","INTEGER")):
                db.execute(f"ALTER TABLE trk_event ADD COLUMN {name} {dtype}")
            track17.ensure_display_columns(db)
            records = [shipment(i) for i in range(80)]
            db.execute("INSERT INTO trk_missing (单号) VALUES (?)", [records[0]["number"]])
            track17.save_many(db, records)
            records[0]["track_info"]["latest_event"]["time_iso"] = "2025-12-31T19:00:00-05:00"
            track17.save_many(db, records)
            track17.save_one(db, shipment(0))
            for name, size in (("trk_status",80), ("trk_milestone",80), ("trk_event",160), ("trk_missing",0)):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {name}").fetchone()[0], size)
            self.assertEqual(db.execute("SELECT count(当地时间) FROM trk_event").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(最新事件当地时间) FROM trk_status").fetchone()[0], 1)
            at = datetime(2026, 1, 1)
            tracking_freshness.save_checks(db, [(r["number"],17,at,at,"verified",None,None) for r in records])
            tracking_freshness.save_checks(db, [(records[0]["number"],17,at,None,"read_error",1,None)])
            self.assertEqual(tracking_freshness.order_check(db, records[0]["number"])["lastVerified"], at)

    def test_legacy_drawer_does_not_contact_wms_for_blank_fields(self):
        with (patch.object(api, "drawer_user", return_value="viewer"),
              patch.object(api, "drawer_scope", return_value=(datetime(2026, 1, 1), "W1", "T1")),
              patch.object(api.core, "ops", return_value=nullcontext(None)),
              patch.object(api, "cached_drawer", return_value=None),
              patch.object(wms_fulfillment, "fetch", new_callable=AsyncMock) as upstream):
            result = asyncio.run(api.wms_detail("TEST1234", None, Response()))
        self.assertEqual(result, {"fields": {}, "fetched": None})
        upstream.assert_not_called()

    def test_local_detail_and_exception_page_no_retired_requests(self):
        script = (Path(__file__).resolve().parents[1] / "static/app.js").read_text(encoding="utf-8")
        self.assertNotIn("exceptionDownloadPath", script)
        self.assertNotIn("/wms-detail", script)
