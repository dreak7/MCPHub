"""Unit tests for three-source finance routing (Wind + iFinD v1.6.0 + HiThink Financial-API)."""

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
from mcp_gateway.ifind import IFindGateway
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
            "fund": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-fund-mcp",
            "edb": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-edb-mcp",
            "news": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-news-mcp",
            "bond": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-bond-mcp",
            "global_stock": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-global-stock-mcp",
            "index": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-index-mcp",
            "future": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-futures-mcp",
            "enterprise": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/kuaicha-enterprise-mcp",
            "law": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-law-mcp",
            "market": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-mcp",
            "selfstock": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-selfstock-mcp",
            "help": "https://api-mcp.51ifind.com:8643/ds-mcp-servers/hexin-ifind-ds-help-mcp",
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
    def test_wind_failover_to_ifind_infers_edb_and_executes_without_explicit_domain(self, mock_open, _mock_dns) -> None:
        """When Wind cools down and domain is omitted, 10Y CGB yield / macro questions must route to iFinD edb, not stock."""
        self.cooldowns.set("wind_v3", 3600, reason_type="quota", api_key="wind-secret")
        urls_hit = []

        def fake_open(req, timeout=None):
            urls_hit.append(req.full_url)
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(
                    b'{"jsonrpc":"2.0","id":1,"result":{}}',
                    headers={"Content-Type": "application/json", "Mcp-Session-Id": "sess-edb"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if method == "tools/list":
                return _FakeResponse(
                    json.dumps({
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"tools": [{"name": "search_edb"}, {"name": "get_edb_data"}]},
                    }).encode()
                )
            if method == "tools/call":
                return _FakeResponse(
                    json.dumps({
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"content": [{"type": "text", "text": "2026-12-22 1.5207"}]},
                    }).encode()
                )
            raise AssertionError(method)

        mock_open.side_effect = fake_open
        tools = self._build_router()
        _, discover = tools["finance_discover"]
        _, execute = tools["finance_execute"]

        disc = discover({"question": "查询中国10年期国债收益率近1个月数据"})
        self.assertEqual(disc["active_source"], "ifind")
        self.assertTrue(disc["fallback_used"])
        self.assertEqual(disc["routing_mode"], "fallback")
        self.assertEqual(disc["domain"], "edb")
        self.assertEqual(disc["inferred_domain"], "edb")
        self.assertIn("search_edb", disc["usage_hint"])
        self.assertTrue(urls_hit[-1].endswith("/hexin-ifind-ds-edb-mcp"))

        # Even if caller omits domain in finance_execute, cached tool_name uniquely resolves to edb
        exe = execute({
            "source": "ifind",
            "tool_name": "get_edb_data",
            "arguments": {"query": "中债国债到期收益率 10年"},
        })
        self.assertEqual(exe["domain"], "edb")
        self.assertTrue(exe["fallback_used"])
        self.assertEqual(exe["routing_mode"], "fallback")

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_intent_inference_avoids_stock_shareholder_fund_collision(self, mock_open, _mock_dns) -> None:
        """Stock shareholder queries mentioning 养老保险基金/社保基金 must stay on stock, not misroute to fund."""
        self.cooldowns.set("wind_v3", 3600, reason_type="quota", api_key="wind-secret")

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            if payload["method"] == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s1"})
            if payload["method"] == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            return _FakeResponse(b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"get_stock_shareholders"}]}}')

        mock_open.side_effect = fake_open
        tools = self._build_router()
        _, discover = tools["finance_discover"]

        res = discover({"question": "鱼跃医疗前十大股东中基本养老保险基金持股变化"})
        self.assertEqual(res["active_source"], "ifind")
        self.assertEqual(res["domain"], "stock")
        self.assertNotIn("inferred_domain", res)

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_ifind_token_rotation_clears_cached_sessions_and_tools(self, mock_open, _mock_dns) -> None:
        init_count = {"n": 0}
        list_count = {"n": 0}

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                init_count["n"] += 1
                return _FakeResponse(
                    b'{"jsonrpc":"2.0","id":1,"result":{}}',
                    headers={"Mcp-Session-Id": f"sess-{init_count['n']}"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if method == "tools/list":
                list_count["n"] += 1
                return _FakeResponse(
                    json.dumps({
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {"tools": [{"name": f"tool_v{list_count['n']}"}]},
                    }).encode()
                )
            raise AssertionError(method)

        mock_open.side_effect = fake_open
        gw = IFindGateway(_ifind_cfg(20), self.cooldowns)

        r1 = gw.list_tools({"domain": "stock"})
        self.assertFalse(r1["cached"])
        self.assertEqual(r1["tools"][0]["name"], "tool_v1")

        # Same token hits cache
        r2 = gw.list_tools({"domain": "stock"})
        self.assertTrue(r2["cached"])
        self.assertEqual(list_count["n"], 1)

        # Rotating token clears both session and tool cache automatically
        os.environ["IFIND_MCP_TOKEN"] = "ifind-rotated-paid-token"
        r3 = gw.list_tools({"domain": "stock"})
        self.assertFalse(r3["cached"])
        self.assertEqual(r3["tools"][0]["name"], "tool_v2")
        self.assertEqual(init_count["n"], 2)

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

        res_idx = discover({"question": "同花顺概念成分股", "source": "hithink", "domain": "index"})
        self.assertEqual(res_idx["domain"], "a-share-index")
        self.assertEqual(res_idx["mapped_from_domain"], "index")
        self.assertEqual(urls_hit[-1], "https://fuyao.aicubes.cn/mcp/a-share-index")

        res_fut = discover({"question": "螺纹钢主力期货基差", "source": "hithink", "domain": "future"})
        self.assertEqual(res_fut["domain"], "futures")
        self.assertEqual(res_fut["mapped_from_domain"], "future")
        self.assertEqual(urls_hit[-1], "https://fuyao.aicubes.cn/mcp/futures")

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



    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_inferred_edb_does_not_leak_to_hithink_a_share_when_ifind_fails(self, mock_open, _mock_dns) -> None:
        self.cooldowns.set("wind_v3", 3600, reason_type="quota", api_key="wind-secret")

        def fake_open(req, timeout=None):
            if "api-mcp.51ifind.com" in req.full_url:
                raise HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))
            raise AssertionError(f"HiThink should NOT be called for inferred edb query: {req.full_url}")

        mock_open.side_effect = fake_open
        tools = self._build_router()
        _, discover = tools["finance_discover"]

        with self.assertRaises(SearchError) as ctx:
            discover({"question": "中国10年期国债收益率"})
        self.assertIn("does not support inferred domain 'edb'", str(ctx.exception))



    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_ifind_concurrency_gate_caps_tools_call_and_skips_tools_list(self, mock_open, _mock_dns) -> None:
        import concurrent.futures
        import threading
        import time

        active = {"n": 0, "peak": 0}
        lock = threading.Lock()

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s-conc"})
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if method == "tools/list":
                return _FakeResponse(
                    b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"get_stock_info"},{"name":"search_edb"}]}}'
                )
            with lock:
                active["n"] += 1
                active["peak"] = max(active["peak"], active["n"])
            time.sleep(0.08)
            with lock:
                active["n"] -= 1
            return _FakeResponse(b'{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"ok"}]}}')

        mock_open.side_effect = fake_open
        cfg = _ifind_cfg(20)
        cfg["max_concurrency"] = 2
        gw = IFindGateway(cfg, self.cooldowns)
        gw.list_tools({"domain": "stock"})
        gw.list_tools({"domain": "edb"})

        jobs = [("stock", "get_stock_info"), ("stock", "get_stock_info"), ("edb", "search_edb"), ("stock", "get_stock_info")]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(lambda j: gw.call_tool({"domain": j[0], "tool_name": j[1], "arguments": {}}), jobs))

        self.assertEqual(len(results), 4)
        self.assertLessEqual(active["peak"], 2)

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_ifind_http_400_invalid_args_does_not_destroy_session_or_retry(self, mock_open, _mock_dns) -> None:
        init_calls = {"n": 0}
        call_calls = {"n": 0}

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                init_calls["n"] += 1
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s-400"})
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if method == "tools/list":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"get_stock_info"}]}}')
            call_calls["n"] += 1
            raise HTTPError(
                req.full_url,
                400,
                "Bad Request",
                {},
                io.BytesIO(b'{"id":3,"error":{"code":-32602,"message":"Invalid arguments: Missing required argument: query"},"jsonrpc":"2.0"}'),
            )

        mock_open.side_effect = fake_open
        gw = IFindGateway(_ifind_cfg(20), self.cooldowns)
        with self.assertRaises(SearchError) as ctx:
            gw.call_tool({"domain": "stock", "tool_name": "get_stock_info", "arguments": {}})

        self.assertEqual(ctx.exception.error_code, "INVALID_ARGUMENT")
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(init_calls["n"], 1)
        self.assertEqual(call_calls["n"], 1)
        self.assertEqual(gw._sessions.get("stock"), "s-400")

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_ifind_empty_http_200_retries_once_then_succeeds(self, mock_open, _mock_dns) -> None:
        init_calls = {"n": 0}
        call_calls = {"n": 0}

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                init_calls["n"] += 1
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": f"s-{init_calls['n']}"})
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if method == "tools/list":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"get_stock_info"}]}}')
            call_calls["n"] += 1
            if call_calls["n"] == 1:
                return _FakeResponse(b"", status=200)
            return _FakeResponse(b'{"jsonrpc":"2.0","id":3,"result":{"content":[{"type":"text","text":"recovered"}]}}')

        mock_open.side_effect = fake_open
        gw = IFindGateway(_ifind_cfg(20), self.cooldowns)
        res = gw.call_tool({"domain": "stock", "tool_name": "get_stock_info", "arguments": {"query": "茅台"}})
        self.assertEqual(init_calls["n"], 2)
        self.assertEqual(call_calls["n"], 2)
        self.assertEqual(res["result"]["content"][0]["text"], "recovered")

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_ifind_iserror_429_respects_short_configured_cooldown(self, mock_open, _mock_dns) -> None:
        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s-429"})
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if method == "tools/list":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_edb"}]}}')
            return _FakeResponse(
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": 'call failed, status: 429, response: {"answer":"请求过于频繁，请降低频率"}'}],
                    },
                }).encode("utf-8")
            )

        mock_open.side_effect = fake_open
        cfg = _ifind_cfg(20)
        cfg["rate_limit_cooldown_seconds"] = 5
        gw = IFindGateway(cfg, self.cooldowns)
        with self.assertRaises(SearchError) as ctx:
            gw.call_tool({"domain": "edb", "tool_name": "search_edb", "arguments": {"query": "10年国债"}})

        self.assertEqual(ctx.exception.error_code, "BLOCKED_RATE_LIMIT")
        self.assertEqual(ctx.exception.retry_after, 5.0)

    @mock.patch("mcp_gateway.ifind.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("114.114.114.114", 0))])
    @mock.patch("mcp_gateway.ifind._SECURE_OPENER.open")
    def test_router_granularity_fixes_edb_explicit_domain_and_cached_eff_domain_backup(self, mock_open, _mock_dns) -> None:
        # 1. Wind EDB sub-quota cooled (global wind healthy) + explicit domain="edb" with non-keyword question -> pre-skips Wind
        self.cooldowns.set("wind_v3:edb", 3600, reason_type="quota", api_key="wind-secret")

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s-edb"})
            if method == "notifications/initialized":
                return _FakeResponse(b"", status=202)
            if method == "tools/list":
                return _FakeResponse(b'{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"search_edb"}]}}')
            # tools/call fails with 429 on ifind edb
            raise HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))

        mock_open.side_effect = fake_open
        tools = self._build_router()
        _, discover = tools["finance_discover"]
        _, execute = tools["finance_execute"]

        disc = discover({"question": "查询某自定义指标序列", "domain": "edb"})
        self.assertEqual(disc["active_source"], "ifind")
        self.assertEqual(disc["domain"], "edb")
        self.assertTrue(disc["fallback_used"])
        self.assertEqual(disc["routing_mode"], "fallback")

        # 2. execute omits domain (resolved via cached eff_domain="edb"); both Wind EDB & iFinD EDB unavailable ->
        #    MUST NOT recommend HiThink (which has no edb domain)!
        with self.assertRaises(SearchError) as ctx:
            execute({"source": "ifind", "tool_name": "search_edb", "arguments": {"query": "test"}})
        self.assertIn("No healthy backup finance source is currently available", str(ctx.exception))
        self.assertNotIn("hithink", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main()
