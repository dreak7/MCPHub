"""Unit tests for three-source finance routing (Wind + iFinD + HiThink Financial-API)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

from mcp_gateway.finance_router import build_finance_router_tools
from mcp_gateway.search import CooldownStore, SearchError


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


def _wind_cfg(priority: int = 10) -> dict:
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
        "rate_limit_cooldown_seconds": 120,
        "quota_cooldown_seconds": 86400,
        "allowed_hosts": ["mcp.wind.com.cn"],
        "allowed_ports": [443],
    }


def _ifind_cfg(priority: int = 20) -> dict:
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
        "rate_limit_cooldown_seconds": 120,
        "quota_cooldown_seconds": 3600,
        "allowed_hosts": ["api-mcp.51ifind.com"],
        "allowed_ports": [443, 8643],
        "domains": {
            "stock": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-stock-mcp",
            "edb": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-edb-mcp",
            "fund": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-fund-mcp",
            "future": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-future-mcp",
        },
    }


def _hithink_cfg(priority: int = 30) -> dict:
    return {
        "source_id": "hithink",
        "display_name": "HiThink",
        "provider_prefix": "hithink",
        "mode": "remote_mcp",
        "enabled": True,
        "priority": priority,
        "env_key": "HITHINK_FINANCE_API_KEY",
        "auth_header": "X-api-key",
        "auth_prefix": "",
        "require_session_id": False,
        "default_domain": "a-share",
        "user_agent": "MCPHub-lite/3.0.0",
        "init_timeout_seconds": 5,
        "notify_timeout_seconds": 5,
        "timeout_seconds": 10,
        "rate_limit_cooldown_seconds": 120,
        "quota_cooldown_seconds": 86400,
        "allowed_hosts": ["fuyao.aicubes.cn"],
        "allowed_ports": [443],
        "domains": {
            "a-share": "https://fuyao.aicubes.cn/mcp/a-share",
            "a-share-index": "https://fuyao.aicubes.cn/mcp/a-share-index",
            "meta": "https://fuyao.aicubes.cn/mcp/meta",
            "fund": "https://fuyao.aicubes.cn/mcp/fund",
            "futures": "https://fuyao.aicubes.cn/mcp/futures",
            "options": "https://fuyao.aicubes.cn/mcp/options",
        },
    }


class TestThreeSourceFinanceRouter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self._tmp.name) / "provider-state.json"
        self.cooldowns = CooldownStore(self.state_path)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "WIND_API_KEY": "wind-secret",
                "IFIND_MCP_TOKEN": "ifind-secret",
                "HITHINK_FINANCE_API_KEY": "hithink-secret",
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _build_router(self, expose_direct: bool = False):
        caps = [
            ("wind_finance", _wind_cfg(10)),
            ("ifind_finance", _ifind_cfg(20)),
            ("hithink_finance", _hithink_cfg(30)),
        ]
        return build_finance_router_tools(caps, self.cooldowns, expose_direct_tools=expose_direct)

    def test_schema_registers_three_sources_and_distinct_direct_tools(self) -> None:
        tools = self._build_router(expose_direct=True)
        self.assertEqual(
            set(tools.keys()),
            {
                "finance_discover",
                "finance_execute",
                "wind_search_tools",
                "wind_call_tool",
                "ifind_list_tools",
                "ifind_call_tool",
                "hithink_list_tools",
                "hithink_call_tool",
            },
        )
        discover_schema, _ = tools["finance_discover"]
        execute_schema, _ = tools["finance_execute"]
        self.assertEqual(discover_schema["inputSchema"]["properties"]["source"]["enum"], ["wind", "ifind", "hithink"])
        self.assertEqual(execute_schema["inputSchema"]["properties"]["source"]["enum"], ["wind", "ifind", "hithink"])
        self.assertIn("a-share", discover_schema["inputSchema"]["properties"]["domain"]["enum"])
        self.assertIn("a-share-index", discover_schema["inputSchema"]["properties"]["domain"]["enum"])
        self.assertIn("edb", discover_schema["inputSchema"]["properties"]["domain"]["enum"])
        self.assertIn("core-item", discover_schema["inputSchema"]["properties"]["source"]["description"])

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_targeted_hithink_supplement_consistent_fallback_flag(self, mock_open, _mock_dns) -> None:
        seen = []

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            headers = {k.lower(): v for k, v in req.header_items()}
            seen.append((req.full_url, payload["method"], headers))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(
                    json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-03-26"}}).encode(),
                    headers={"Content-Type": "application/json"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if method == "tools/list":
                return _FakeResponse(
                    json.dumps({
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"tools": [{"name": "get_a_share_financials_income_statements", "description": "Core income statement"}]},
                    }).encode()
                )
            if method == "tools/call":
                return _FakeResponse(
                    json.dumps({
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"content": [{"type": "text", "text": '{"thscode":"300012.SZ","operating_income":6621000000}'}]},
                    }).encode()
                )
            raise AssertionError(method)

        mock_open.side_effect = fake_open
        tools = self._build_router()
        _, discover = tools["finance_discover"]
        _, execute = tools["finance_execute"]

        # Wind is healthy; explicit source="hithink" must report fallback_used=False & routing_mode="supplemental" on BOTH discover and execute
        disc = discover({"question": "华测检测多期利润表", "source": "hithink", "domain": "a-share"})
        self.assertEqual(disc["active_source"], "hithink")
        self.assertFalse(disc["fallback_used"])
        self.assertEqual(disc["routing_mode"], "supplemental")
        self.assertEqual(disc["domain"], "a-share")
        self.assertEqual(disc["tools"][0]["name"], "get_a_share_financials_income_statements")

        exe = execute({
            "source": "hithink",
            "tool_name": "get_a_share_financials_income_statements",
            "arguments": {"thscode": "300012.SZ"},
        })
        self.assertEqual(exe["active_source"], "hithink")
        self.assertEqual(exe["domain"], "a-share")
        self.assertFalse(exe["fallback_used"])
        self.assertEqual(exe["routing_mode"], "supplemental")

        for url, method, headers in seen:
            self.assertEqual(url, "https://fuyao.aicubes.cn/mcp/a-share")
            self.assertEqual(headers["x-api-key"], "hithink-secret")
            self.assertNotIn("authorization", headers)
            if method != "initialize":
                self.assertEqual(headers.get("mcp-protocol-version"), "2025-03-26")

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_domain_synonyms_including_future_and_strict_isolation(self, mock_open, _mock_dns) -> None:
        urls_hit = []

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            urls_hit.append(req.full_url)
            if payload["method"] == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}')
            if payload["method"] == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            return _FakeResponse(
                b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"demo_tool"}]}}'
            )

        mock_open.side_effect = fake_open
        tools = self._build_router()
        _, discover = tools["finance_discover"]

        # index -> a-share-index
        res_idx = discover({"question": "同花顺概念成分股", "source": "hithink", "domain": "index"})
        self.assertEqual(res_idx["domain"], "a-share-index")
        self.assertEqual(res_idx["mapped_from_domain"], "index")
        self.assertEqual(urls_hit[-1], "https://fuyao.aicubes.cn/mcp/a-share-index")

        # future -> futures on HiThink
        res_fut = discover({"question": "螺纹钢主力期货基差", "source": "hithink", "domain": "future"})
        self.assertEqual(res_fut["domain"], "futures")
        self.assertEqual(res_fut["mapped_from_domain"], "future")
        self.assertEqual(urls_hit[-1], "https://fuyao.aicubes.cn/mcp/futures")

        # edb rejected cleanly on HiThink
        with self.assertRaises(SearchError) as ctx:
            discover({"question": "中国GDP", "source": "hithink", "domain": "edb"})
        self.assertIn("source 'hithink'", str(ctx.exception))
        self.assertIn("a-share-index", str(ctx.exception))

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_three_tier_auto_failover_sets_fallback_true_on_both_discover_and_execute(self, mock_open, _mock_dns) -> None:
        self.cooldowns.set("wind_v3", 3600, reason_type="quota", api_key="wind-secret")

        def fake_open(req, timeout=None):
            if "api-mcp.51ifind.com" in req.full_url:
                raise HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
            payload = json.loads(req.data.decode("utf-8"))
            if payload["method"] == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}')
            if payload["method"] == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if payload["method"] == "tools/list":
                return _FakeResponse(
                    b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"get_a_share_prices_snapshot"}]}}'
                )
            return _FakeResponse(
                b'{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"{\"price\":1500}"}]}}'
            )

        mock_open.side_effect = fake_open
        tools = self._build_router()
        _, discover = tools["finance_discover"]
        _, execute = tools["finance_execute"]

        res = discover({"question": "贵州茅台最新股价", "domain": "stock"})
        self.assertEqual(res["active_source"], "hithink")
        self.assertTrue(res["fallback_used"])
        self.assertEqual(res["routing_mode"], "fallback")
        self.assertEqual(res["domain"], "a-share")
        self.assertEqual(res["mapped_from_domain"], "stock")
        self.assertEqual(len(res["provider_failures"]), 2)

        exe = execute({"source": "hithink", "domain": "a-share", "tool_name": "get_a_share_prices_snapshot", "arguments": {}})
        self.assertTrue(exe["fallback_used"])
        self.assertEqual(exe["routing_mode"], "fallback")

        # Macro EDB domain MUST NOT silently fall back to HiThink's a-share domain
        with self.assertRaises(SearchError) as ctx:
            discover({"question": "中国CPI同比", "domain": "edb"})
        self.assertIn("Unknown domain 'edb' for source 'hithink'", str(ctx.exception))

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_execute_backup_hint_skips_cooled_primary_and_recommends_hithink(self, mock_open, _mock_dns) -> None:
        self.cooldowns.set("wind_v3", 3600, reason_type="quota", api_key="wind-secret")

        def raise_429(req, timeout=None):
            raise HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))

        mock_open.side_effect = raise_429
        tools = self._build_router()
        _, execute = tools["finance_execute"]

        with self.assertRaises(SearchError) as ctx:
            execute({"source": "ifind", "domain": "stock", "tool_name": "get_stock_summary", "arguments": {}})
        self.assertIn("backup [hithink]", str(ctx.exception))
        self.assertFalse(self.cooldowns.is_available("ifind:stock", current_key="ifind-secret"))
        self.assertTrue(self.cooldowns.is_available("hithink:a-share", current_key="hithink-secret"))


if __name__ == "__main__":
    unittest.main()
