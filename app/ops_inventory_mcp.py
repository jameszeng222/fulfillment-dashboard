"""Read one SKU through the managed site's WMS grant."""
from datetime import timedelta

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .ops_gateway import GatewayError, required_url, setting


INVENTORY_TOOL = "wms__get_warehouse_inventory"


async def query_stock(platform, sku):
    url = required_url("OPS_SITE_MCP_URL")
    key = setting("OPS_SITE_MCP_KEY")
    if not key:
        raise GatewayError("MCP_DISABLED", "本站尚未配置 MCP 服务。", 503)

    failure = None

    async def check_response(response):
        nonlocal failure
        # GET streams and DELETE session cleanup are optional for stateless servers.
        if response.request.method == "POST" and response.status_code >= 400:
            failure = response.status_code

    try:
        with anyio.fail_after(30):
            async with httpx.AsyncClient(headers={"Authorization": "Bearer " + key},
                                         event_hooks={"response": [check_response]},
                                         timeout=12, follow_redirects=False) as client:
                return await lookup(url, client, platform, sku)
    except Exception:
        if failure == 401:
            raise GatewayError("MCP_KEY", "站点 MCP 密钥无效或已重置，请联系管理员更新。", 502) from None
        if failure == 403:
            raise GatewayError("MCP_FORBIDDEN", "本站未获 WMS 库存查询授权。", 403) from None
        if failure in (404, 405):
            raise GatewayError("MCP_DISABLED", "本站 MCP 服务尚未启用或地址无效。", 503) from None
        raise GatewayError("MCP_UPSTREAM", "中枢库存查询暂时不可用，请稍后重试。") from None


async def lookup(url, client, platform, sku):
    async with streamable_http_client(url, http_client=client) as (reader, writer, _):
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=12)) as session:
            initialized = await session.initialize()
            if initialized.capabilities.tools is None:
                return None
            cursor = None
            seen = set()
            while True:
                page = await session.list_tools(cursor=cursor)
                if any(tool.name == INVENTORY_TOOL for tool in page.tools):
                    break
                cursor = page.nextCursor
                if not cursor:
                    return None
                if cursor in seen:
                    raise ValueError("Repeated MCP tools cursor")
                seen.add(cursor)
            result = await session.call_tool(INVENTORY_TOOL, {
                "platCode": platform, "skuCode": sku, "pageNo": 1, "pageSize": 20,
            })
            if result.isError:
                raise ValueError("Inventory tool failed")
            if result.structuredContent is not None:
                return result.structuredContent
            return "\n".join(block.text for block in result.content if block.type == "text")
