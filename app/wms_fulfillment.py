"""Fixed WMS fulfillment query. Keep recipient and free-text order fields out of storage."""
from datetime import datetime, timedelta, timezone
import json

from .ops_gateway import GatewayError, required_url, setting


TOOL = "wms__list_perform_orders"
PAGE_SIZE = 20
MAX_ORDERS = 400
MAX_ITEMS = 4000
BEIJING = timezone(timedelta(hours=8))
ORDER_FIELDS = (
    "performOrderNo", "deliveryOrderNo", "orderNo", "platOrderNo", "platCode",
    "warehouseCode", "performOrderState", "performOrderStateRemark",
    "logisticsSupplierName", "logisticsChannelName", "expressOrderNo",
    "zhuanDanHao", "boxExpressOrderNo", "country", "countryCode",
    "createTime", "payTime", "signOffTime", "signTime", "packFinishTime",
)
ITEM_FIELDS = ("skuCode", "skuProductName", "categoryNameCn", "batchCode", "amount", "isCanceled")


def project(record):
    items = record.get("performDetails")
    if not isinstance(items, list):
        raise ValueError("Missing WMS item details")
    return {**{name: record.get(name) for name in ORDER_FIELDS},
            "performDetails": [{name: item.get(name) for name in ITEM_FIELDS} for item in items]}


def result_page(result, page):
    if result.isError:
        raise GatewayError("WMS_QUERY_FAILED", "WMS 查询失败，请核对站点授权和所选时间。")
    payload = result.structuredContent
    if payload is None:
        payload = json.loads("".join(block.text for block in result.content if block.type == "text"))
    if not isinstance(payload, dict) or payload.get("code") != "SUCCESS":
        raise ValueError("Invalid WMS response")
    data = payload["data"]
    total = int(data["totalCount"])
    records = data["records"]
    if total > MAX_ORDERS:
        raise GatewayError("WMS_WINDOW_TOO_LARGE", "该时段超过 400 单，请缩短时间范围。", 422)
    if total < 0 or not isinstance(records, list) or int(data["pageNo"]) != page:
        raise ValueError("Invalid WMS pagination")
    if len(records) != min(PAGE_SIZE, max(0, total - (page - 1) * PAGE_SIZE)):
        raise ValueError("Incomplete WMS page")
    return total, [project(record) for record in records]


async def fetch(start, end):
    url = required_url("OPS_SITE_MCP_URL")
    key = setting("OPS_SITE_MCP_KEY")
    if not key:
        raise GatewayError("MCP_DISABLED", "本站尚未配置 MCP 服务。", 503)
    try:
        import anyio
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
    except ImportError:
        raise GatewayError("MCP_RUNTIME", "本站 MCP 运行依赖尚未安装。", 503) from None
    status = None

    async def check_response(response):
        nonlocal status
        if response.request.method == "POST" and response.status_code >= 400:
            status = response.status_code

    failure = None
    try:
        with anyio.fail_after(75):
            async with httpx.AsyncClient(headers={"Authorization": "Bearer " + key},
                                         event_hooks={"response": [check_response]},
                                         timeout=12, follow_redirects=False) as client:
                async with streamable_http_client(url, http_client=client) as (reader, writer, _):
                    async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=12)) as session:
                        initialized = await session.initialize()
                        if initialized.capabilities.tools is None:
                            return None
                        cursor = None
                        for _ in range(10):
                            listing = await session.list_tools(cursor=cursor)
                            if any(tool.name == TOOL for tool in listing.tools):
                                return await read_window(session, start, end)
                            cursor = listing.nextCursor
                            if not cursor:
                                return None
                        raise ValueError("WMS tool discovery did not finish")
    except* GatewayError as errors:
        failure = errors.exceptions[0]
        while isinstance(failure, BaseExceptionGroup):
            failure = failure.exceptions[0]
    except* Exception:
        failure = {
            401: GatewayError("MCP_KEY", "本站 MCP 授权已失效。"),
            403: GatewayError("WMS_FORBIDDEN", "本站未获 WMS 履约单查询授权。", 403),
        }.get(status, GatewayError("WMS_UPSTREAM", "WMS 履约单暂时无法读取，请稍后重试。"))
    raise failure from None


async def read_window(session, start, end):
    params = {"createTimeStart": start, "createTimeEnd": end, "pageSize": PAGE_SIZE}
    total, orders = result_page(await session.call_tool(TOOL, {**params, "pageNo": 1}), 1)
    for page in range(2, (total + PAGE_SIZE - 1) // PAGE_SIZE + 1):
        count, records = result_page(await session.call_tool(TOOL, {**params, "pageNo": page}), page)
        if count != total:
            raise ValueError("WMS total changed during pagination")
        orders.extend(records)
    if len({order["performOrderNo"] for order in orders}) != total:
        raise ValueError("WMS returned repeated or missing order numbers")
    if sum(len(order["performDetails"]) for order in orders) > MAX_ITEMS:
        raise GatewayError("WMS_WINDOW_TOO_LARGE", "该时段 SKU 明细过多，请缩短时间范围。", 422)
    for order in orders:
        if not start <= int(order["createTime"]) <= end:
            raise ValueError("WMS returned an order outside the requested range")
    return orders


def local_time(value):
    if value in (None, "", 0, "0"):
        return None
    return datetime.fromtimestamp(int(value) / 1000, BEIJING).replace(tzinfo=None)
