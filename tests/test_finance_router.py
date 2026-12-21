"""Unit tests for the config-driven unified financial MCP router."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from mcp_gateway.config import load_config
from mcp_gateway.finance_router import build_finance_router_tools
from mcp_gateway.search import CooldownStore, SearchError
from mcp_gateway.server import McpServer, ToolDefinition


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self, n: int = -1) -> bytes:
        return self._body[:n] if n >= 0 else self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


def _wind_cap(priority: int = 10) -> dict:
    return {
        "mode": "remote_mcp_v3",
        "enabled": True,
        "priority": priority,
        "endpoint": "https://mcp.wind.com.cn/vserver_wind_tools/mcp/",
        "env_key": "WIND_API_KEY",
        "auth_prefix": "Bearer ",
        "user_agent": "MCPHub-lite/3.0.0",
        "protocol_version": "2025-03-26",
        "client_version": "3.0.0",
        "init_timeout_seconds": 5,
        "notify_timeout_seconds": 5,
        "timeout_seconds": 10,
        "retry_on_call_timeout": 0,
        "quota_cooldown_seconds": 3600,
        "allowed_hosts": ["mcp.wind.com.cn"],
        "allowed_ports": [443],
    }


def _ifind_cap(priority: int = 20) -> dict:
    return {
        "mode": "remote_mcp",
        "enabled": True,
        "priority": priority,
        "env_key": "IFIND_MCP_TOKEN",
        "auth_prefix": "",
        "user_agent": "MCPHub-lite",
        "timeout_seconds": 10,
        "init_timeout_seconds": 5,
        "notify_timeout_seconds": 5,
        "quota_cooldown_seconds": 3600,
        "allowed_hosts": ["api-mcp.51ifind.com"],
        "allowed_ports": [443, 8643],
        "domains": {
            "stock": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-stock-mcp",
            "fund": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-fund-mcp",
        },
    }


class FinanceRouterTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self._tmp.name) / "provider-state.json"
        self.cooldowns = CooldownStore(self.state_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_default_exposes_only_unified_tools_and_config_priorities(self) -> None:
        project_root = Path(__file__).resolve().parent.parent
        cfg = load_config(project_root / "config" / "gateway.json")
        self.assertIs(cfg.get("finance_expose_direct_tools"), False)
        caps = cfg["capabilities"]
        self.assertEqual(caps["wind_finance"]["priority"], 10)
        self.assertEqual(caps["ifind_finance"]["priority"], 20)

        built = build_finance_router_tools(
            [("ifind_finance", _ifind_cap(20)), ("wind_finance", _wind_cap(10))],
            self.cooldowns,
            expose_direct_tools=False,
        )
        self.assertEqual(set(built.keys()), {"finance_discover", "finance_execute"})

        built_with_direct = build_finance_router_tools(
            [("ifind_finance", _ifind_cap(20)), ("wind_finance", _wind_cap(10))],
            self.cooldowns,
            expose_direct_tools=True,
        )
        self.assertEqual(
            set(built_with_direct.keys()),
            {
                "finance_discover",
                "finance_execute",
                "wind_search_tools",
                "wind_call_tool",
                "ifind_list_tools",
                "ifind_call_tool",
            },
        )

    def test_wind_primary_used_first_by_default(self) -> None:
        built = build_finance_router_tools(
            [("ifind_finance", _ifind_cap(20)), ("wind_finance", _wind_cap(10))],
            self.cooldowns,
        )
        discover_fn = built["finance_discover"][1]
        execute_fn = built["finance_execute"][1]

        def fake_ifind_open(*args, **kwargs):
            raise AssertionError("Backup iFinD must not be called when primary Wind succeeds")

        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]
        from mcp_gateway import wind as wind_mod
        with (
            patch.dict(os.environ, {"WIND_API_KEY": "w-key", "IFIND_MCP_TOKEN": "i-key"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch("mcp_gateway.ifind._SECURE_OPENER.open", side_effect=fake_ifind_open),
            patch.object(wind_mod.WindV3Gateway, "_post_jsonrpc") as mock_post,
        ):
            mock_post.side_effect = [
                ({"jsonrpc": "2.0", "id": 1, "result": {}}, {}),
                (None, {}),
                ({"jsonrpc": "2.0", "id": 3, "result": {"tools": [{"name": "get_stock_kline"}]}}, {}),
                ({"jsonrpc": "2.0", "id": 4, "result": {}}, {}),
                (None, {}),
                ({"jsonrpc": "2.0", "id": 6, "result": {"content": [{"type": "text", "text": "ok"}]}}, {}),
            ]
            disc = discover_fn({"question": "茅台日K线"})
            self.assertEqual(disc["active_source"], "wind")
            self.assertFalse(disc["fallback_used"])
            exec_res = execute_fn(
                {"source": "wind", "tool_name": "get_stock_kline", "arguments": {"windcode": "600519.SH"}}
            )
            self.assertEqual(exec_res["active_source"], "wind")
            self.assertFalse(exec_res["fallback_used"])

    def test_wind_429_auto_falls_back_to_ifind_and_persists_cooldown(self) -> None:
        built = build_finance_router_tools(
            [("ifind_finance", _ifind_cap(20)), ("wind_finance", _wind_cap(10))],
            self.cooldowns,
        )
        discover_fn = built["finance_discover"][1]
        execute_fn = built["finance_execute"][1]
        wind_calls = 0

        def fake_ifind_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(
                    json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode(),
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "ifind-sess-1"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            if method == "tools/list":
                return _FakeResponse(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": payload["id"],
                            "result": {"tools": [{"name": "ths_stock_quote", "description": "quote"}]},
                        }
                    ).encode()
                )
            if method == "tools/call":
                return _FakeResponse(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": payload["id"], "result": {"price": 1520.0}}
                    ).encode()
                )
            raise AssertionError(method)

        def wind_raise_429(*args, **kwargs):
            nonlocal wind_calls
            wind_calls += 1
            raise HTTPError("https://mcp.wind.com.cn/vserver_wind_tools/mcp/", 429, "Too Many Requests", {}, io.BytesIO(b""))

        public_addr = [(2, 1, 6, "", ("114.114.114.114", 0))]
        with (
            patch.dict(os.environ, {"WIND_API_KEY": "w-key", "IFIND_MCP_TOKEN": "i-key"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=public_addr),
            patch("mcp_gateway.ifind._SECURE_OPENER.open", side_effect=fake_ifind_open),
            patch("urllib.request.OpenerDirector.open", side_effect=wind_raise_429),
        ):
            disc1 = discover_fn({"question": "贵州茅台行情"})
            self.assertEqual(disc1["active_source"], "ifind")
            self.assertEqual(disc1["primary_source"], "wind")
            self.assertTrue(disc1["fallback_used"])
            self.assertEqual(disc1["domain"], "stock")
            self.assertEqual(disc1["tools"][0]["name"], "ths_stock_quote")
            self.assertIn("已自动递补切换至备份源 [ifind]", disc1["warning"])
            self.assertEqual(wind_calls, 1)

            # Second discover must skip Wind completely because wind_v3 is cooling down in CooldownStore
            disc2 = discover_fn({"question": "五粮液行情"})
            self.assertEqual(disc2["active_source"], "ifind")
            self.assertTrue(disc2["fallback_used"])
            self.assertEqual(wind_calls, 1)

            exec_res = execute_fn(
                {
                    "source": "ifind",
                    "domain": "stock",
                    "tool_name": "ths_stock_quote",
                    "arguments": {"thscode": "600519.SZ"},
                }
            )
            self.assertEqual(exec_res["active_source"], "ifind")
            self.assertTrue(exec_res["fallback_used"])
            self.assertEqual(exec_res["result"]["price"], 1520.0)

    def test_config_priority_swap_makes_ifind_primary_without_code_change(self) -> None:
        # Swap priority in config only: ifind=10, wind=20
        built = build_finance_router_tools(
            [("wind_finance", _wind_cap(20)), ("ifind_finance", _ifind_cap(10))],
            self.cooldowns,
        )
        discover_fn = built["finance_discover"][1]
        public_addr = [(2, 1, 6, "", ("114.114.114.114", 0))]

        def ifind_429(req, timeout=None):
            raise HTTPError(req.full_url, 429, "Quota full", {}, io.BytesIO(b""))

        with (
            patch.dict(os.environ, {"WIND_API_KEY": "w-key", "IFIND_MCP_TOKEN": "i-key"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=public_addr),
            patch("mcp_gateway.ifind._SECURE_OPENER.open", side_effect=ifind_429),
        ):
            from mcp_gateway import wind as wind_mod

            with patch.object(
                wind_mod.WindV3Gateway,
                "_post_jsonrpc",
                side_effect=[
                    ({"jsonrpc": "2.0", "id": 1, "result": {}}, {}),
                    (None, {}),
                    ({"jsonrpc": "2.0", "id": 3, "result": {"tools": [{"name": "wind_backup_tool"}]}}, {}),
                ],
            ):
                res = discover_fn({"question": "茅台行情", "domain": "stock"})
                self.assertEqual(res["primary_source"], "ifind")
                self.assertEqual(res["active_source"], "wind")
                self.assertTrue(res["fallback_used"])
                self.assertIn("已自动递补切换至备份源 [wind]", res["warning"])

    def test_execute_mid_flight_quota_error_returns_concise_switch_guidance(self) -> None:
        built = build_finance_router_tools(
            [("wind_finance", _wind_cap(10)), ("ifind_finance", _ifind_cap(20))],
            self.cooldowns,
        )
        tools = {name: ToolDefinition(schema=s, handler=h) for name, (s, h) in built.items()}
        server = McpServer(tools=tools)
        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

        def wind_429(*args, **kwargs):
            raise HTTPError("https://mcp.wind.com.cn/vserver_wind_tools/mcp/", 429, "Too Many Requests", {}, io.BytesIO(b""))

        with (
            patch.dict(os.environ, {"WIND_API_KEY": "w-key", "IFIND_MCP_TOKEN": "i-key"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch("urllib.request.OpenerDirector.open", side_effect=wind_429),
        ):
            resp = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "finance_execute",
                        "arguments": {"source": "wind", "tool_name": "get_stock_kline", "arguments": {}},
                    },
                }
            )
        payload = resp["result"]["structuredContent"]
        self.assertTrue(payload["isError"])
        self.assertIn("finance_discover", payload["message"])
        self.assertIn("ifind", payload["message"])
        self.assertLessEqual(len(payload["message"]), 300)

    def test_local_arg_validation_fails_fast_without_fallback(self) -> None:
        built = build_finance_router_tools(
            [("wind_finance", _wind_cap(10)), ("ifind_finance", _ifind_cap(20))],
            self.cooldowns,
        )
        discover_fn = built["finance_discover"][1]
        execute_fn = built["finance_execute"][1]
        with self.assertRaisesRegex(SearchError, "Unknown finance domain"):
            discover_fn({"question": "查行情", "domain": "invalid_domain"})
        with self.assertRaisesRegex(SearchError, "non-empty string"):
            discover_fn({"question": "   "})
        with self.assertRaisesRegex(SearchError, "Unknown finance source"):
            execute_fn({"source": "other", "tool_name": "x"})

    def test_unknown_tool_with_quota_in_name_is_not_misclassified(self) -> None:
        built = build_finance_router_tools(
            [("wind_finance", _wind_cap(10)), ("ifind_finance", _ifind_cap(20))],
            self.cooldowns,
        )
        execute_fn = built["finance_execute"][1]
        public_addr = [(2, 1, 6, "", ("114.114.114.114", 0))]

        def fake_ifind_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(
                    json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode(),
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "s1"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            return _FakeResponse(
                json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": [{"name": "ths_quote"}]}}).encode()
            )

        with (
            patch.dict(os.environ, {"IFIND_MCP_TOKEN": "i-key"}),
            patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=public_addr),
            patch("mcp_gateway.ifind._SECURE_OPENER.open", side_effect=fake_ifind_open),
        ):
            with self.assertRaisesRegex(SearchError, "Unknown tool 'get_quota_metric'") as ctx:
                execute_fn({"source": "ifind", "domain": "stock", "tool_name": "get_quota_metric"})
        self.assertNotIn("Call finance_discover", str(ctx.exception))

    def test_execute_without_source_uses_available_backup_when_primary_cooling(self) -> None:
        self.cooldowns.set("wind_v3", 3600, reason_type="quota", api_key="w-key")
        built = build_finance_router_tools(
            [("wind_finance", _wind_cap(10)), ("ifind_finance", _ifind_cap(20))],
            self.cooldowns,
        )
        execute_fn = built["finance_execute"][1]
        public_addr = [(2, 1, 6, "", ("114.114.114.114", 0))]

        def fake_ifind_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(
                    json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode(),
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "s1"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            if method == "tools/list":
                return _FakeResponse(
                    json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"tools": [{"name": "ths_quote"}]}}).encode()
                )
            return _FakeResponse(
                json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"price": 100.0}}).encode()
            )

        with (
            patch.dict(os.environ, {"WIND_API_KEY": "w-key", "IFIND_MCP_TOKEN": "i-key"}),
            patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=public_addr),
            patch("mcp_gateway.ifind._SECURE_OPENER.open", side_effect=fake_ifind_open),
        ):
            res = execute_fn({"domain": "stock", "tool_name": "ths_quote", "arguments": {}})
        self.assertEqual(res["active_source"], "ifind")
        self.assertEqual(res["result"]["price"], 100.0)


if __name__ == "__main__":
    unittest.main()
