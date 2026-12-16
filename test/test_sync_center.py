"""Synthetic scheduler and import regressions. No external accounts or production files."""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, patch, Mock

from app import core, hub_progress, sync_center, winit, winit_sync, wms_fulfillment_api as api
from app.ops_gateway import GatewayError
from app.wms_fulfillment import project
from deploy import hub_scheduler as scheduler
from deploy.import_wms_fulfillment import item_rows


class SyncCenterTest(TestCase):
    def test_project_only_needed_geography(self):
        order = project({"performDetails": [], "countryCode": "US",
                         "address": {"postalCode": "00601", "city": "example","phoneNumber":"sensitive","address":"secret"}})
        self.assertEqual(order["destinationZone"], "America/Puerto_Rico")
        self.assertNotIn("address", order)
        self.assertEqual(order["postalCode"], "00601")
        self.assertEqual(project(order)["city"], "example")
        self.assertNotIn("sensitive", str(order))
        self.assertNotIn("secret", str(order))
        self.assertIsNone(project({"performDetails": [], "countryCode": "GB",
                                   "address": {"postalCode": "00601"}})["destinationZone"])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = patch.object(core, "OPS_DB", Path(tmp.name) / "ops.db")
        db.start()
        self.addCleanup(db.stop)

    def test_cadence_and_lag(self):
        now = 1800000000
        jobs = [{"job": key, "state": "ok", "success": now, "cursor_ms": (now-660)*1000}
                for key in ("wms_created", "wms_signed", "future", "repair_created", "wms_worker")]
        jobs.extend([{"job": "track17", "state": "ok", "due": 3, "success": now},
                     {"job": "yunexpress", "state": "ok", "success": now-700}])
        with patch.object(core, "duck", side_effect=AssertionError):
            result = {j["job"]: j for c in sync_center.overview(jobs, now) for j in c["jobs"]}
        self.assertEqual(set(result), set(scheduler.Scheduler(160).jobs) |
                         {"wms_" + x for x in api.INTERVAL} | {"future"})
        self.assertEqual(result["wms_created"]["lag"], 600)
        self.assertEqual(result["wms_created"]["status"], "behind")
        self.assertEqual(result["wms_signed"]["status"], "ok")
        self.assertEqual(result["track17"]["status"], "behind")
        self.assertEqual(result["yunexpress"]["status"], "stale")
        self.assertEqual(result["winit_fees"]["status"], "unknown")
        for key, (_, seconds) in scheduler.Scheduler(160).jobs.items():
            self.assertEqual(result[key]["seconds"], seconds)

    def test_wait_preserves_success_and_cursor(self):
        hub_progress.record("wms_signed", 1, 10, cursor=123000, due=99)
        success = hub_progress.status()[0]["success"]
        with (patch.object(scheduler, "exclusive", return_value=nullcontext()),
              patch.object(api, "step", AsyncMock(side_effect=GatewayError("WMS_DB_BUSY", "busy")))):
            self.assertEqual(scheduler.run_wms("signed"), 15)
        actual = hub_progress.status()[0]
        self.assertEqual((actual["success"], actual["cursor_ms"], actual["due"], actual["state"]),
                         (success, 123000, 99, "waiting"))
        runner = scheduler.Scheduler(160)
        runner.jobs["alerts"] = (Mock(side_effect=GatewayError("FACTS_BUSY", "busy")), 60)
        self.assertEqual(runner.run("alerts"), 15)
        self.assertEqual(hub_progress.status()[0]["state"], "waiting")

    def test_signature_does_not_block_batch(self):
        rec = dict(performOrderNo="A", platCode="shop", warehouseCode="W",
                   performOrderStateRemark="已完成", createTime=1700000000000,
                   signOffTime=1700000020000, signTime=1700000010000,
                   performDetails=[{"skuCode": "SKU", "amount": 1}])
        rows, count = item_rows([rec, dict(rec, performOrderNo="B", signTime=1700000030000)])
        self.assertEqual(count, 2)
        self.assertLess(rows[0][16], rows[0][15])
        with self.assertRaises(ValueError):
            item_rows([dict(rec, signOffTime=1600000000000)])

    def test_keep_only_unambiguous_package_links(self):
        winit.init_store()
        with core.ops() as db:
            db.executemany("INSERT INTO winit_package VALUES ('D',?,?)",
                           [("A","X"), ("B","Y"), ("B","Z"), ("C","Q")])
        client = Mock()
        client.pages.return_value = [{"documentNo":"D", "packageList":[
            {"packageNum":"A","trackingNos":[""]}, {"packageNum":"B"},
            {"packageNum":"C","trackingNos":["R",""]}, {"packageNum":"N"}]}]
        with patch.object(core, "managed_hub_site", return_value=False):
            winit_sync.sync_outbounds(client, ["2026-01-01"])
        with core.ops() as db:
            self.assertEqual(dict(db.execute("SELECT package,tracking FROM winit_package")),
                             {"A":"X","B":"","C":"R","N":""})
