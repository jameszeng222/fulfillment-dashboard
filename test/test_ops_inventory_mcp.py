"""Exercise the actual MCP client transport against a simulated site gateway."""
import json
import unittest
from unittest.mock import patch

import httpx

from app.ops_gateway import GatewayError
from app.ops_inventory_mcp import INVENTORY_TOOL, query_stock


class SiteInventoryTests(unittest.IsolatedAsyncioTestCase):
    async def run_lookup(self, *, authorized=True, failure=None, stream=False):
        methods = []
        endpoint = "https://site-mcp.example/api/sites/11/mcp"

        def serve(request):
            self.assertEqual(str(request.url), endpoint)
            self.assertEqual(request.headers["Authorization"], "Bearer site-test-key")
            if request.method != "POST":
                return httpx.Response(405)
            self.assertIn("text/event-stream", request.headers["Accept"])
            self.assertIn("application/json", request.headers["Accept"])
            msg = json.loads(request.content)
            method = msg["method"]
            methods.append(method)
            if failure:
                return httpx.Response(failure)
            if method == "initialize":
                result = {"protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
                          "serverInfo": {"name": "test", "version": "1"}}
            elif method == "notifications/initialized":
                return httpx.Response(202)
            elif method == "tools/list":
                if not msg.get("params", {}).get("cursor"):
                    result = {"tools": [], "nextCursor": "page2"}
                else:
                    result = {"tools": [{"name": INVENTORY_TOOL, "inputSchema": {"type": "object"}}] if authorized else []}
            else:
                self.assertEqual(method, "tools/call")
                self.assertEqual(msg["params"]["name"], INVENTORY_TOOL)
                self.assertEqual(msg["params"]["arguments"], {"platCode": "PC1", "skuCode": "SKU1",
                                                              "pageSize": 20, "pageNo": 1})
                result = {"content": [{"type": "text", "text": "stock: 4"}]}
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
            if stream:
                return httpx.Response(200, text="event: message\ndata: " + json.dumps(reply) + "\n\n",
                                      headers={"Content-Type": "text/event-stream"})
            return httpx.Response(200, json=reply)

        client = httpx.AsyncClient
        with patch.dict("os.environ", {"OPS_SITE_MCP_URL": endpoint, "OPS_SITE_MCP_KEY": "site-test-key"}), \
             patch("app.ops_inventory_mcp.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(serve), **kw)):
            result = await query_stock("PC1", "SKU1")
        return methods, result

    async def test_both_response_types(self):
        for stream in (False, True):
            methods, result = await self.run_lookup(stream=stream)
            self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/list", "tools/list", "tools/call"])
            self.assertEqual(result, "stock: 4")

    async def test_missing_grant_never_calls_tool(self):
        methods, result = await self.run_lookup(authorized=False)
        self.assertNotIn("tools/call", methods)
        self.assertIsNone(result)

    async def test_platform_errors(self):
        for status, code in [(401, "MCP_KEY"), (403, "MCP_FORBIDDEN"), (404, "MCP_DISABLED")]:
            with self.assertRaises(GatewayError) as caught:
                await self.run_lookup(failure=status)
            self.assertEqual(caught.exception.code, code)
