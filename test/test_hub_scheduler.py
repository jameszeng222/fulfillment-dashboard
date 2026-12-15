"""Exercise checkpoint scheduling without credentials, databases or network calls."""
import asyncio
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import AsyncMock, patch

from app import wms_fulfillment_api as api
from app.ops_gateway import GatewayError
from deploy import hub_scheduler as jobs


class HubSchedulerTest(TestCase):
    def test_catch_up_multi_day_gap_with_overlap_and_no_skip(self):
        now = 1800000000
        cursor = (now - 3 * 86400) * 1000
        previous = {"cursor_ms": cursor, "span": 3600000, "processed": 1}
        with (patch.object(api, "progress_for", return_value=previous),
              patch.object(api.wms_fulfillment, "fetch", AsyncMock(return_value=[])) as fetch,
              patch.object(api, "apply", return_value={"read": 0}),
              patch.object(api.hub_progress, "record") as record):
            asyncio.run(api.step("signed", "synthetic", now))
        start, end, lane, _ = fetch.call_args.args
        self.assertEqual((start, lane), (cursor - 60000, "signed"))
        self.assertEqual(end - start + 1, 3600000)
        self.assertEqual(record.call_args.kwargs["cursor"], end + 1)
        self.assertGreater(record.call_args.kwargs["due"], 0)

    def test_busy_lock_does_not_change_progress(self):
        with (patch.object(jobs, "exclusive", side_effect=GatewayError("SYNC_BUSY", "busy")),
              patch.object(api.hub_progress, "record") as record):
            self.assertEqual(jobs.run_wms("created"), 15)
            record.assert_not_called()

    def test_failure_does_not_advance(self):
        with (patch.object(jobs, "exclusive", return_value=nullcontext()),
              patch.object(api, "step", AsyncMock(side_effect=ValueError())),
              patch.object(api, "failure_summary"),
              patch.object(api.hub_progress, "record") as record):
            self.assertEqual(jobs.run_wms("shipped"), 120)
            self.assertEqual(record.call_args.kwargs, {"state": "failed"})

    def test_backlog_runs_again_soon(self):
        with (patch.object(jobs, "exclusive", return_value=nullcontext()),
              patch.object(api, "step", AsyncMock(return_value={"read": 12})),
              patch.object(api, "progress_for", return_value={"due": 350})):
            self.assertEqual(jobs.run_wms("created"), 2)
