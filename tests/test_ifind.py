"""Unit tests for the iFinD Streamable HTTP MCP gateway adapter."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from mcp_gateway.ifind import IFindGateway, build_ifind_tools
from mcp_gateway.search import CooldownStore, SearchError
from mcp_gateway.server import McpServer, ToolDefinition


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None):
        self._body = body
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self, n: int = -1) -> bytes:
        return self._body[:n] if n >= 0 else self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


def _sample_config() -> dict:
    return {
        "mode": "remote_mcp",
        "enabled": True,
        "env_key": "IFIND_MCP_TOKEN",
        "auth_prefix": "",
        "user_agent": "MCPHub-lite",
        "timeout_seconds": 60,
        "init_timeout_seconds": 30,
        "notify_timeout_seconds": 10,
        "quota_cooldown_seconds": 3600,
        "allowed_hosts": ["api-mcp.51ifind.com"],
        "allowed_ports": [443, 8643],
        "domains": {
            "stock": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-stock-mcp",
            "fund": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-fund-mcp",
        },
    }


class TestIFindGateway(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self._tmp.name) / "provider-state.json"
        self.cooldowns = CooldownStore(self.state_path)
        self._orig_token = os.environ.get("IFIND_MCP_TOKEN")
        os.environ["IFIND_MCP_TOKEN"] = "test-raw-token-123"

    def tearDown(self) -> None:
        if self._orig_token is None:
            os.environ.pop("IFIND_MCP_TOKEN", None)
        else:
            os.environ["IFIND_MCP_TOKEN"] = self._orig_token
        self._tmp.cleanup()

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_handshake_list_and_call_with_raw_token(self, mock_open, _mock_dns) -> None:
        seen_requests = []

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            seen_requests.append((payload["method"], dict(req.header_items())))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(
                    json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode(),
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-001"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202, headers={"Content-Type": "application/json"})
            if method == "tools/list":
                return _FakeResponse(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": payload["id"],
                            "result": {"tools": [{"name": "get_stock_summary", "description": "Summary"}]},
                        }
                    ).encode()
                )
            if method == "tools/call":
                # Test SSE response parsing on tools/call
                sse_body = (
                    "event: message\n"
                    f"data: {json.dumps({'jsonrpc': '2.0', 'id': payload['id'], 'result': {'price': 1500.0}})}\n\n"
                ).encode("utf-8")
                return _FakeResponse(sse_body, headers={"Content-Type": "text/event-stream"})
            raise AssertionError(f"Unexpected method: {method}")

        mock_open.side_effect = fake_open
        gw = IFindGateway(_sample_config(), self.cooldowns)

        listed = gw.list_tools({"domain": "stock"})
        self.assertEqual(listed["tool_count"], 1)
        self.assertFalse(listed["cached"])

        called = gw.call_tool(
            {"domain": "stock", "tool_name": "get_stock_summary", "arguments": {"query": "贵州茅台"}}
        )
        self.assertEqual(called["result"]["price"], 1500.0)

        methods = [m for m, _ in seen_requests]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/list", "tools/call"])
        # Verify raw token (no Bearer prefix) and session ID propagation
        for method, headers in seen_requests:
            lowered = {k.lower(): v for k, v in headers.items()}
            self.assertEqual(lowered["authorization"], "test-raw-token-123")
            self.assertEqual(lowered["user-agent"], "MCPHub-lite")
            if method != "initialize":
                self.assertEqual(lowered["mcp-session-id"], "sess-001")

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_session_expiry_auto_reinitializes(self, mock_open, _mock_dns) -> None:
        calls = {"list": 0}

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                sid = "sess-new" if calls["list"] > 0 else "sess-old"
                return _FakeResponse(
                    b'{"jsonrpc":"2.0","id":1,"result":{}}',
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": sid},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            if method == "tools/list":
                calls["list"] += 1
                if calls["list"] == 1:
                    raise HTTPError(req.full_url, 404, "Session expired", {}, io.BytesIO(b""))
                return _FakeResponse(
                    b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_stocks"}]}}'
                )
            raise AssertionError(method)

        mock_open.side_effect = fake_open
        gw = IFindGateway(_sample_config(), self.cooldowns)
        res = gw.list_tools({"domain": "stock"})
        self.assertEqual(res["tools"][0]["name"], "search_stocks")
        self.assertEqual(calls["list"], 2)

    def test_param_and_security_validation(self) -> None:
        gw = IFindGateway(_sample_config(), self.cooldowns)
        with self.assertRaises(SearchError):
            gw.call_tool({"domain": "stock", "tool_name": "x", "arguments": {"__proto__": {}}})
        with self.assertRaises(SearchError):
            gw.call_tool({"domain": "stock", "tool_name": "x", "arguments": {"val": float("nan")}})

        bad_cfg = _sample_config()
        bad_cfg["domains"]["evil"] = "https://evil.example.com:8643/mcp"
        bad_gw = IFindGateway(bad_cfg, self.cooldowns)
        with self.assertRaises(SearchError):
            bad_gw._validate_endpoint("evil", bad_cfg["domains"]["evil"])

        bad_port_cfg = _sample_config()
        bad_port_cfg["domains"]["badport"] = "https://api-mcp.51ifind.com:9999/mcp"
        bad_port_gw = IFindGateway(bad_port_cfg, self.cooldowns)
        with self.assertRaises(SearchError):
            bad_port_gw._validate_endpoint("badport", bad_port_cfg["domains"]["badport"])

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_429_triggers_cooldown_and_key_rotation_unfreezes(self, mock_open, _mock_dns) -> None:
        def raise_429(req, timeout=None):
            raise HTTPError(req.full_url, 429, "Quota exceeded", {}, io.BytesIO(b""))

        mock_open.side_effect = raise_429
        gw = IFindGateway(_sample_config(), self.cooldowns)

        with self.assertRaises(SearchError) as ctx:
            gw.list_tools({"domain": "stock"})
        self.assertEqual(ctx.exception.status, 429)
        self.assertFalse(self.cooldowns.is_available("ifind:stock", current_key="test-raw-token-123"))

        # Rotating the key in env immediately unfreezes via CooldownStore
        os.environ["IFIND_MCP_TOKEN"] = "new-rotated-token-456"
        self.assertTrue(self.cooldowns.is_available("ifind:stock", current_key="new-rotated-token-456"))

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_mcp_server_end_to_end_security_notice(self, mock_open, _mock_dns) -> None:
        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s1"})
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            return _FakeResponse(b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_stocks"}]}}')

        mock_open.side_effect = fake_open
        built = build_ifind_tools(_sample_config(), self.cooldowns)
        tools = {name: ToolDefinition(schema=s, handler=h) for name, (s, h) in built.items()}
        server = McpServer(tools=tools)

        list_resp = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertEqual(tool_names, {"ifind_list_tools", "ifind_call_tool"})

        call_resp = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ifind_list_tools", "arguments": {"domain": "stock"}},
            }
        )
        self.assertFalse(call_resp["result"]["isError"])
        self.assertIn("security_notice", call_resp["result"]["structuredContent"])

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_upstream_jsonrpc_error_body_is_sanitized(self, mock_open, _mock_dns) -> None:
        secret_msg = "INTERNAL_DEBUG_TOKEN_LEAK_999"

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s1"})
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            return _FakeResponse(
                json.dumps({"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32000, "message": secret_msg}}).encode()
            )

        mock_open.side_effect = fake_open
        gw = IFindGateway(_sample_config(), self.cooldowns)
        with self.assertRaises(SearchError) as ctx:
            gw.list_tools({"domain": "stock"})
        self.assertIn("-32000", str(ctx.exception))
        self.assertNotIn(secret_msg, str(ctx.exception))

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_jsonrpc_quota_error_triggers_cooldown(self, mock_open, _mock_dns) -> None:
        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s1"})
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            return _FakeResponse(
                json.dumps({"jsonrpc": "2.0", "id": payload["id"], "error": {"code": 429, "message": "quota exceeded"}}).encode()
            )

        mock_open.side_effect = fake_open
        gw = IFindGateway(_sample_config(), self.cooldowns)
        with self.assertRaises(SearchError) as ctx:
            gw.list_tools({"domain": "stock"})
        self.assertTrue(ctx.exception.retryable)
        self.assertFalse(self.cooldowns.is_available("ifind:stock", current_key="test-raw-token-123"))

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_http_400_triggers_session_reinit_and_retries(self, mock_open, _mock_dns) -> None:
        from urllib.error import HTTPError
        import io

        state = {"init_count": 0, "list_calls": 0}

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                state["init_count"] += 1
                sid = f"s{state['init_count']}"
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": sid})
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            state["list_calls"] += 1
            if state["list_calls"] == 1:
                raise HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":"invalid session test-raw-token-123"}'),
                )
            return _FakeResponse(b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_news"}]}}')

        mock_open.side_effect = fake_open
        gw = IFindGateway(_sample_config(), self.cooldowns)
        result = gw.list_tools({"domain": "stock"})
        self.assertEqual(state["init_count"], 2)
        self.assertEqual(state["list_calls"], 2)
        self.assertEqual(result["tools"][0]["name"], "search_news")


if __name__ == "__main__":
    unittest.main()