"""Fixed WMS fulfillment query. Keep contact details, street addresses and free-text remarks out of storage."""
from datetime import datetime, timedelta, timezone
import asyncio
import csv
from functools import lru_cache
import json
from pathlib import Path
import re

from .ops_gateway import GatewayError, required_url, setting


TOOL = "wms__list_perform_orders"
# Match only the documented WMS operation under known provider namespaces.
TOOL_NAMES = (TOOL, "wms_list_perform_orders", "ai_central_datasource__wms__list_perform_orders",
              "mcp__ai_central_datasource__wms__list_perform_orders",
              "ai_central_datasource__wms_list_perform_orders",
              "mcp__ai_central_datasource__wms_list_perform_orders",
              "list_perform_orders")
PAGE_SIZE = 20
MAX_ORDERS = 400
MAX_ITEMS = 4000
BEIJING = timezone(timedelta(hours=8))
ORDER_FIELDS = (
    "performOrderNo", "deliveryOrderNo", "orderNo", "platOrderNo", "platCode",
    "warehouseCode", "performOrderState", "performOrderStateRemark",
    "logisticsSupplierName", "logisticsChannelName", "expressOrderNo",
    "zhuanDanHao", "boxExpressOrderNo", "country", "countryCode",
    "createTime", "payTime", "signOffTime", "signTime", "packFinishTime", "cancelTime",
)
ITEM_FIELDS = ("skuCode", "skuProductName", "categoryNameCn", "batchCode", "amount", "isCanceled")


@lru_cache(maxsize=1)
def postal_zones():
    with (Path(__file__).resolve().parents[1] / "reference/us-postal-timezones.csv").open(encoding="utf8") as f:
        return {r["postal_code"]: r["iana_zone"] for r in csv.DictReader(f)}


def destination_zone(record):
    # Only the postal code is used to resolve the zone.
    address = record.get("address") or {}
    if not isinstance(address, dict):
        return None
    country = str(record.get("countryCode") or address.get("country") or record.get("country")).strip().upper()
    if country in ("US", "USA", "UNITED STATES", "美国"):
        code = re.fullmatch(r"(\d{5})(?:-\d{4})?", str(address.get("postalCode") or "").strip())
        if code:
            return postal_zones().get(code[1])


def detail_text(value):
    if isinstance(value, (str, int)):
        text = str(value).strip()
        if 0 < len(text) <= 200 and text.lower() not in ("-", "—", "null", "none"):
            return text
    return None


def detail_weight(value):
    try:
        weight = float(value)
    except (ValueError, TypeError):
        return None
    return weight if 0 < weight < 10_000_000 else None


def recipient_name(record):
    # Orders may be projected again by the importer. Keep the API's formatted
    # name when available. Never copy the full address or contact fields.
    name = detail_text(record.get("consigneeName"))
    if name:
        return name
    address = record.get("address")
    if isinstance(address, dict):
        parts = [detail_text(address.get(key)) for key in ("firstName", "lastName")]
        return detail_text(" ".join(part for part in parts if part))
    return None


def project(record):
    items = record.get("performDetails")
    if not isinstance(items, list):
        raise ValueError("Missing WMS item details")
    address = record.get("address")
    address = address if isinstance(address, dict) else {}
    zone = destination_zone(record) or record.get("destinationZone")
    return {**{name: record.get(name) for name in ORDER_FIELDS}, "destinationZone": zone,
            "consigneeName": recipient_name(record),
            "province": detail_text(address.get("province") or address.get("provinceCode") or record.get("province")),
            "city": detail_text(address.get("city") or record.get("city")),
            "postalCode": detail_text(address.get("postalCode") or record.get("postalCode")),
            "signOffWeight": detail_weight(record.get("signOffWeight")),
            **{k:detail_text(record.get(k)) for k in ("actuallySupplierName","createUsername","performReason")},
            "performDetails": [{name: item.get(name) for name in ITEM_FIELDS} for item in items]}


def result_page(result, page, *, limit=MAX_ORDERS):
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
    if total > limit:
        raise GatewayError("WMS_WINDOW_TOO_LARGE", "该时段超过批量上限，请缩短时间范围。", 422)
    if total < 0 or not isinstance(records, list) or int(data["pageNo"]) != page:
        raise ValueError("Invalid WMS pagination")
    if len(records) != min(PAGE_SIZE, max(0, total - (page - 1) * PAGE_SIZE)):
        raise ValueError("Incomplete WMS page")
    return total, [project(record) for record in records]


CLOCKS = {"created": "createTime", "shipped": "signOffTime", "signed": "signTime"}


def normalized_name(name):
    return re.sub(r"[._:-]+", "_", name.lower())


def is_order_tool(name):
    # Only fixed operation names, never accept an arbitrary provider by suffix.
    return name in TOOL_NAMES or (name.isascii() and normalized_name(name) in {
        "wms_list_perform_orders", "mcp_wms_list_perform_orders",
        "ai_central_datasource_wms_list_perform_orders",
        "mcp_ai_central_datasource_wms_list_perform_orders",
    })


async def discover_orders(session):
    cursor = None
    names = set()
    for _ in range(10):
        listing = await session.list_tools(cursor=cursor)
        names.update(t.name for t in listing.tools)
        if TOOL in names:
            return TOOL
        cursor = listing.nextCursor
        if not cursor:
            break
    else:
        raise GatewayError("WMS_LIST_INCOMPLETE", "站点工具列表分页未结束，未发起履约查询。")
    for name in TOOL_NAMES[:-1]:
        if name in names:
            return name
    matches = sorted(n for n in names if n != "list_perform_orders" and is_order_tool(n))
    if len(matches) == 1:
        return matches[0]
    if not matches and "list_perform_orders" in names:
        return "list_perform_orders"
    if not names:
        code, message = "WMS_LIST_EMPTY", "站点 MCP 返回空工具列表，请核对站点接入范围。"
    elif any("list_perform_orders" in normalized_name(n) for n in names):
        code, message = "WMS_NAME_MISMATCH", "站点列出了履约单查询，但名称或来源无法唯一匹配，未调用。"
    elif any("wms" in normalized_name(n).split("_") for n in names):
        code, message = "WMS_ORDER_MISSING", "站点可见 WMS 工具，但未识别到履约单列表接口。"
    else:
        code, message = "WMS_PROVIDER_MISSING", "站点工具列表中未识别到 WMS 来源，请核对站点绑定。"
    print("WMS_discovery", code, len(names), flush=True)
    raise GatewayError(code, message, 403)


async def fetch(start, end, lane="created", numbers=None, *, drawer=False, dense=False, partial_review=False, count_only=False, canceled=False, completed=False, delivery_numbers=None, discover_only=False):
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
        with anyio.fail_after(20 if drawer else (45 if canceled or completed or count_only or delivery_numbers else 1800 if dense else 240)):
            async with httpx.AsyncClient(headers={"Authorization": "Bearer " + key},
                                         event_hooks={"response": [check_response]},
                                         timeout=75, follow_redirects=False) as client:
                async with streamable_http_client(url, http_client=client) as (reader, writer, _):
                    async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=75)) as session:
                        initialized = await session.initialize()
                        if initialized.capabilities.tools is None:
                            raise GatewayError("WMS_TOOLS_DISABLED", "站点 MCP 未提供工具查询能力。", 403)
                        if delivery_numbers is not None:
                            return await read_delivery_times(session, delivery_numbers)
                        matched = await discover_orders(session)
                        if discover_only:
                            return matched
                        if drawer:
                            return await read_drawer(session, matched, start, end, numbers)
                        return await read_window(session, start, end, lane, numbers, matched, dense=dense, partial_review=partial_review, count_only=count_only, canceled=canceled, completed=completed)
    except* GatewayError as errors:
        failure = errors.exceptions[0]
        while isinstance(failure, BaseExceptionGroup):
            failure = failure.exceptions[0]
    except* Exception as errors:
        exc = errors
        while isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        code = getattr(getattr(exc, "error", None), "code", None)
        print("WMS_transport", type(exc).__name__, status or 0, code if type(code) is int else 0, flush=True)
        failure = {
            401: GatewayError("MCP_KEY", "本站 MCP 授权已失效。"),
            403: GatewayError("WMS_FORBIDDEN", "本站未获 WMS 履约单查询授权。", 403),
        }.get(status, GatewayError("WMS_UPSTREAM", "WMS 履约单暂时无法读取，请稍后重试。"))
    raise failure from None


async def read_delivery_times(session, numbers):
    if not 1 <= len(numbers) <= 50 or not all(isinstance(n, str) and n.strip() for n in numbers):
        raise ValueError("Invalid delivery scope")
    reply = await session.call_tool("wms__list_delivery_orders",
                                    {"deliveryOrderNoList": numbers, "pageSize": 50, "pageNo": 1})
    if reply.isError:
        raise GatewayError("WMS_DELIVERY_FAILED", "出库单时间核对失败")
    payload = reply.structuredContent or json.loads("".join(b.text for b in reply.content if b.type == "text"))
    data = payload.get("data") or {}
    rows = data.get("records")
    if (payload.get("code") != "SUCCESS" or not isinstance(rows, list)
            or int(data["totalCount"]) != len(rows) or len(rows)>50
            or any(r.get("deliveryOrderNo") not in numbers for r in rows)):
        raise ValueError("Unexpected delivery response")
    return [tuple(r.get(k) for k in ("relatedOrderNo", "deliveryOrderNo", "platCode",
                                      "warehouseCode", "deliveryState", "updateTime")) for r in rows]


async def read_window(session, start, end, lane="created", numbers=None, tool=TOOL, *, dense=False, partial_review=False, count_only=False, canceled=False, completed=False):
    if not is_order_tool(tool):
        raise GatewayError("WMS_FORBIDDEN", "未授权的履约工具。", 403)
    if dense and (numbers is not None or not 0 <= end-start < 120000):
        raise ValueError("Dense mode requires a bounded event interval")
    limit = 100000 if count_only else 12000 if dense else MAX_ORDERS
    clock = CLOCKS[lane]
    params = {clock + "Start": start, clock + "End": end, "pageSize": PAGE_SIZE}
    if completed and (canceled or not numbers or lane != "shipped"):
        raise ValueError("Completion checks require specific shipped orders")
    state = "SIGNED" if completed else "CANCELED" if canceled else None
    if state:
        params["performOrderStates"] = [state]
    if numbers is not None:
        if not 1 <= len(numbers) <= PAGE_SIZE:
            raise ValueError("Invalid review size")
        params["performOrderNoList"] = numbers
    total, orders = result_page(await session.call_tool(tool, {**params, "pageNo": 1}), 1, limit=limit)
    if state and any(r["performOrderState"] != state for r in orders):
        raise ValueError("Unexpected WMS state filter")
    if count_only:
        return total
    # Only page the current bounded window. Validate every page before committing.
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    async def read_page(page):
        # Retry an interrupted read once without replaying successful pages.
        try:
            reply = await session.call_tool(tool, {**params, "pageNo": page})
        except Exception as exc:
            if not isinstance(exc, (OSError, TimeoutError)) and getattr(getattr(exc, "error", None), "code", None) not in (-32001, 408):
                raise
            await asyncio.sleep(1)
            reply = await session.call_tool(tool, {**params, "pageNo": page})
        count, records = result_page(reply, page, limit=limit)
        if count != total:
            raise GatewayError("WMS_CHANGED", "本时段单量有变化，将重新核对。", 409)
        return records

    item_count = sum(len(r["performDetails"]) for r in orders)
    for first in range(2, pages+1, 3):
        batch = await asyncio.gather(*(read_page(n) for n in range(first, min(first+3, pages+1))),
                                     return_exceptions=True)
        for records in batch:
            if isinstance(records, BaseException):
                raise records
            item_count += sum(len(r["performDetails"]) for r in records)
            if dense and item_count > 60000:
                raise ValueError("Dense window item limit exceeded")
            orders.extend(records)
    if dense and pages > 1 and await read_page(1) != orders[:PAGE_SIZE]:
        raise GatewayError("WMS_CHANGED", "集中签出分页变化，将重新核对。", 409)
    if len({order["performOrderNo"] for order in orders}) != total:
        raise GatewayError("WMS_CHANGED", "分页单号重复或缺失，将缩小时间范围核对。", 409)
    if not dense and item_count > MAX_ITEMS:
        raise GatewayError("WMS_WINDOW_TOO_LARGE", "该时段 SKU 明细过多，请缩短时间范围。", 422)
    for order in orders:
        if state and order["performOrderState"] != state:
            raise ValueError("Unexpected WMS state")
        if not str(order["platCode"] or "").strip() or (numbers and order["performOrderNo"] not in numbers):
            raise ValueError("Unexpected WMS scope")
        if not start <= int(order[clock]) <= end:
            raise ValueError("WMS returned an order outside the requested range")
    if numbers is not None and len(numbers) != total and not partial_review:
        raise ValueError("Incomplete WMS review")
    return orders


def local_time(value):
    if value in (None, "", 0, "0"):
        return None
    return datetime.fromtimestamp(int(value) / 1000, BEIJING).replace(tzinfo=None)

async def read_drawer(session, tool, start, end, numbers):
    """One existing order in its creation day. Never return the raw WMS payload."""
    if not is_order_tool(tool) or len(numbers) != 1 or not 0 <= end - start < 86400000:
        raise ValueError("Invalid WMS detail scope")
    result = await session.call_tool(tool, {"performOrderNoList": numbers,
        "createTimeStart": start, "createTimeEnd": end, "pageSize": 1, "pageNo": 1})
    if result.isError:
        raise GatewayError("WMS_QUERY_FAILED", "未能读取该履约单，请核对站点授权。")
    payload = result.structuredContent
    if payload is None:
        payload = json.loads("".join(b.text for b in result.content if b.type == "text"))
    data = payload["data"]
    if payload["code"] != "SUCCESS" or int(data["totalCount"]) != 1 or len(data["records"]) != 1:
        raise ValueError("Expected one WMS record")
    record = data["records"][0]
    if record["performOrderNo"] != numbers[0] or not start <= int(record["createTime"]) <= end:
        raise ValueError("WMS order mismatch")
    address = record.get("address") or {}
    fields = {"C端承运商":record.get("actuallySupplierName"),"转单号":record.get("zhuanDanHao"),
              "订单号": record.get("orderNo"), "平台订单号": record.get("platOrderNo"),
              "履约单创建人": record.get("createUsername"), "履约单创建原因": record.get("performReason"),
              "目的州省": address.get("province"), "目的城市": address.get("city"),
              "目的邮编": address.get("postalCode"), "目的国": address.get("country") or record.get("country")}
    fields = {k: v.strip() for k, v in fields.items() if isinstance(v, str) and
              0 < len(v.strip()) <= 200 and v.strip().lower() not in {"-", "—", "null", "none"}}
    weight = detail_weight(record.get("signOffWeight"))
    if weight:
        fields["签出重/g"] = weight
    return record["warehouseCode"], record.get("expressOrderNo"), fields
