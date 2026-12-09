"""Keep an initial aggregate available outside the live fee request path."""
import asyncio
from hashlib import sha256
import json
import logging
from time import monotonic
from urllib.request import Request

from . import core, fulfillment_costs
from .ops_gateway import opener, setting, site_origin


LOG = logging.getLogger(__name__)
SUMMARY_FIELDS = (
    "start", "end", "currencies", "channelKey", "channelOptions", "charges", "orders", "billed",
    "total", "usd", "usdTrend", "usdCny", "unconvertedCurrencies",
)


def publish(report):
    origin, key = site_origin(), setting("FULFILLMENT_EDGE_KEY")
    if not (core.open_test_enabled() and origin and key):
        return False
    summary = {field: report[field] for field in SUMMARY_FIELDS}
    summary["channels"] = [{field: row[field] for field in ("key", "orders", "billed", "usd")}
                           for row in report["channels"]]
    body = json.dumps({"feeSnapshotAt": core.now_iso(), **summary}, ensure_ascii=False, separators=(",", ":")).encode()
    token = sha256(f"fulfillment-snapshot-v1:{key}".encode()).hexdigest()
    request = Request(origin + "/__edge/snapshot/fees", body, method="PUT", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "User-Agent": "Fulfillment-Snapshot/1.0",
    })
    with opener.open(request, timeout=8) as response:
        return response.status == 201


def refresh(published=None):
    revision = fulfillment_costs.fee_revision()
    if revision is None or revision[0][-1]:
        return published
    report = fulfillment_costs.warm_default_report(revision)
    if published and published[0] == revision and monotonic() - published[1] < 3600:
        return published
    if revision == fulfillment_costs.fee_revision() and publish(report):
        return revision, monotonic()
    return published


async def maintain():
    await asyncio.sleep(8)
    published = None
    while True:
        try:
            published = await asyncio.to_thread(refresh, published)
        except Exception as error:
            LOG.warning("履约费用首页预生成或发布失败 (%s)", type(error).__name__)
        await asyncio.sleep(60)
