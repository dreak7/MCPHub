"""Unit tests for mcp_gateway.wind, CooldownStore cross-process sync, iFinD/server/router alignment."""

from __future__ import annotations

import concurrent.futures
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError


def _load_wind_module():
    """Load wind.py either inside the real mcp_gateway package or standalone."""
    try:
        from mcp_gateway import wind as mod  # type: ignore
        return mod
    except ImportError:
        pass

    pkg = types.ModuleType("mcp_gateway")
    pkg.__path__ = [str(Path(__file__).resolve().parent)]
    search_mod = types.ModuleType("mcp_gateway.search")

    class SearchError(Exception):
        def __init__(self, message: str, *, retryable: bool, status: int | None = None, **kwargs) -> None:
            super().__init__(message)
            self.retryable = retryable
            self.status = status
            for k, v in kwargs.items():
                setattr(self, k, v)

    class CooldownStore:
        def __init__(self) -> None:
            self.records: dict[str, tuple[float, str]] = {}

        def is_cooling_down(self, key: str) -> bool:
            return key in self.records

        def set_cooldown(self, key: str, seconds: float, reason: str = "") -> None:
            self.records[key] = (seconds, reason)

    search_mod.SearchError = SearchError
    search_mod.CooldownStore = CooldownStore
    sys.modules.setdefault("mcp_gateway", pkg)
    sys.modules.setdefault("mcp_gateway.search", search_mod)

    wind_path = Path(__file__).resolve().parent / "wind.py"
    spec = importlib.util.spec_from_file_location("mcp_gateway.wind", wind_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mcp_gateway.wind"] = mod
    spec.loader.exec_module(mod)
    return mod


wind = _load_wind_module()
SearchError = wind.SearchError


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self, n: int = -1) -> bytes:
        return self._body[:n] if n >= 0 else self._body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args) -> None:
        return None


def _base_cap_def(**overrides):
    cfg = {
        "mode": "remote_mcp_v3",
        "enabled": True,
        "endpoint": "https://mcp.wind.com.cn/vserver_wind_tools/mcp/",
        "env_key": "WIND_API_KEY",
        "auth_prefix": "Bearer ",
        "user_agent": "MCPHub-lite/3.0.0",
        "protocol_version": "2025-03-26",
        "client_version": "3.0.0",
        "init_timeout_seconds": 5,
        "notify_timeout_seconds": 5,
        "timeout_seconds": 10,
        "retry_on_call_timeout": 1,
        "quota_cooldown_seconds": 300,
        "rate_limit_cooldown_seconds": 120,
        "allowed_hosts": ["mcp.wind.com.cn"],
        "allowed_ports": [443],
    }
    cfg.update(overrides)
    return cfg


class WindV3GatewayTests(unittest.TestCase):
    def test_disabled_capability_returns_empty_tools(self) -> None:
        tools = wind.build_wind_tools(_base_cap_def(enabled=False))
        self.assertEqual(tools, {})

    def test_build_wind_tools_exposes_two_meta_tools(self) -> None:
        tools = wind.build_wind_tools(_base_cap_def())
        self.assertEqual(set(tools.keys()), {"wind_search_tools", "wind_call_tool"})
        search_schema, _ = tools["wind_search_tools"]
        call_schema, _ = tools["wind_call_tool"]
        self.assertEqual(search_schema["inputSchema"]["required"], ["question"])
        self.assertEqual(call_schema["inputSchema"]["required"], ["tool_name"])

    def test_static_security_checks(self) -> None:
        with self.assertRaises(SearchError):
            wind.WindV3Gateway(_base_cap_def(endpoint="http://mcp.wind.com.cn/vserver_wind_tools/mcp/"))
        with self.assertRaises(SearchError):
            wind.WindV3Gateway(_base_cap_def(endpoint="https://evil.example.com/mcp/"))
        with self.assertRaises(SearchError):
            wind.WindV3Gateway(_base_cap_def(endpoint="https://mcp.wind.com.cn:8443/mcp/"))
        with self.assertRaises(SearchError):
            wind.WindV3Gateway(_base_cap_def(endpoint="https://user:pass@mcp.wind.com.cn/mcp/"))
        with self.assertRaises(SearchError):
            wind.WindV3Gateway(_base_cap_def(user_agent="bad\nheader"))

    def test_ssrf_blocks_private_ip(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def())
        fake_addr = [(2, 1, 6, "", ("127.0.0.1", 443))]
        with patch.dict(os.environ, {"WIND_API_KEY": "test-key"}), patch("socket.getaddrinfo", return_value=fake_addr):
            with self.assertRaisesRegex(SearchError, "non-public IP"):
                gw.search_tools({"question": "贵州茅台财报"})

    def test_search_and_call_full_v3_handshake_with_sse(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def())
        captured_requests: list[tuple[dict, dict]] = []

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            headers = {k.lower(): v for k, v in req.header_items()}
            captured_requests.append((payload, headers))
            method = payload["method"]
            if method == "initialize":
                body = json.dumps({
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"protocolVersion": "2025-03-26", "capabilities": {}},
                }).encode("utf-8")
                return _FakeResponse(body, {"Content-Type": "application/json", "Mcp-Session-Id": "sess-xyz"})
            if method == "notifications/initialized":
                return _FakeResponse(b"", {"Content-Type": "application/json"})
            if method == "tools/call":
                sse = (
                    f'data: {json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"content": [{"type": "text", "text": "ok"}], "isError": False}})}\n\n'
                ).encode("utf-8")
                return _FakeResponse(sse, {"Content-Type": "text/event-stream"})
            raise AssertionError(f"Unexpected method: {method}")

        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with (
            patch.dict(os.environ, {"WIND_API_KEY": "secret-wind-key"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", side_effect=fake_open),
        ):
            out = gw.call_tool({"tool_name": "get_stock_kline", "arguments": {"windcode": "600519.SH", "aftype": "0"}})

        self.assertEqual(out["provider"], "wind_v3")
        self.assertEqual(len(captured_requests), 3)
        self.assertEqual(captured_requests[0][0]["method"], "initialize")
        self.assertEqual(captured_requests[0][1]["authorization"], "Bearer secret-wind-key")
        self.assertEqual(captured_requests[0][1]["user-agent"], "MCPHub-lite/3.0.0")
        self.assertEqual(captured_requests[1][0]["method"], "notifications/initialized")
        self.assertNotIn("id", captured_requests[1][0])
        self.assertEqual(captured_requests[1][1]["mcp-session-id"], "sess-xyz")
        self.assertEqual(captured_requests[1][1]["mcp-protocol-version"], "2025-03-26")
        self.assertEqual(captured_requests[2][0]["params"]["name"], "market_call_tool")
        self.assertEqual(captured_requests[2][0]["params"]["_meta"], {"clientVersion": "3.0.0"})

    def test_param_validation_rejects_prototype_pollution_and_nan(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def())
        with self.assertRaises(SearchError):
            gw.call_tool({"tool_name": "x", "arguments": {"__proto__": {"polluted": True}}})
        with self.assertRaises(SearchError):
            gw.call_tool({"tool_name": "x", "arguments": {"val": float("nan")}})
        with self.assertRaises(SearchError):
            gw.search_tools({"question": "茅台", "top_k": True})
        with self.assertRaises(SearchError):
            gw.search_tools({"question": "茅台", "top_k": 11})

    def test_retry_once_on_call_timeout_reinitializes_session(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def(retry_on_call_timeout=1))
        init_count = 0
        call_count = 0

        def fake_open(req, timeout=None):
            nonlocal init_count, call_count
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                init_count += 1
                return _FakeResponse(
                    json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode(),
                    {"Content-Type": "application/json"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            call_count += 1
            if call_count == 1:
                raise TimeoutError("read timed out")
            return _FakeResponse(
                json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"content": []}}).encode()
            )

        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with (
            patch.dict(os.environ, {"WIND_API_KEY": "k"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", side_effect=fake_open),
        ):
            res = gw.search_tools({"question": "A股行情", "top_k": 3})

        self.assertEqual(call_count, 2)
        self.assertEqual(init_count, 2)
        self.assertEqual(res["upstream_tool"], "market_search_tools")

    def test_response_size_limit_enforced(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def())
        oversized = b"x" * (wind._MAX_PROVIDER_RESPONSE_BYTES + 10)
        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with (
            patch.dict(os.environ, {"WIND_API_KEY": "k"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", return_value=_FakeResponse(oversized)),
        ):
            with self.assertRaisesRegex(SearchError, "5 MiB"):
                gw.search_tools({"question": "茅台"})

    def test_429_rate_limit_respects_retry_after_and_persists_short_cooldown(self) -> None:
        from mcp_gateway.search import CooldownStore

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "provider-state.json"
            store = CooldownStore(state_path)
            gw = wind.WindV3Gateway(
                _base_cap_def(quota_cooldown_seconds=3600, rate_limit_cooldown_seconds=120),
                cooldown_store=store,
            )
            public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

            def raise_429(req, timeout=None):
                raise HTTPError(req.full_url, 429, "Too Many Requests", {"Retry-After": "45"}, io.BytesIO(b""))

            with (
                patch.dict(os.environ, {"WIND_API_KEY": "old-wind-key"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw._opener, "open", side_effect=raise_429),
            ):
                with self.assertRaises(SearchError) as ctx:
                    gw.search_tools({"question": "茅台"})
                self.assertEqual(ctx.exception.error_code, "BLOCKED_RATE_LIMIT")
                self.assertEqual(ctx.exception.retry_after, 45.0)

            rec = store.get_record("wind_v3")
            assert rec is not None
            self.assertEqual(rec["reason_type"], "rate_limit")
            remaining = rec["until"] - time.time()
            self.assertTrue(30 <= remaining <= 46)

            store_reloaded = CooldownStore(state_path)
            gw_reloaded = wind.WindV3Gateway(_base_cap_def(quota_cooldown_seconds=3600), cooldown_store=store_reloaded)
            with patch.dict(os.environ, {"WIND_API_KEY": "old-wind-key"}):
                with self.assertRaises(SearchError) as ctx2:
                    gw_reloaded.search_tools({"question": "茅台"})
                self.assertEqual(ctx2.exception.error_code, "BLOCKED_RATE_LIMIT")
                self.assertIn("rate limit cooldown", str(ctx2.exception))

    def test_402_quota_cooldown_and_key_rotation_unfreezes(self) -> None:
        from mcp_gateway.search import CooldownStore

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "provider-state.json"
            store = CooldownStore(state_path)
            gw = wind.WindV3Gateway(_base_cap_def(quota_cooldown_seconds=3600), cooldown_store=store)
            public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

            def raise_402(req, timeout=None):
                raise HTTPError(req.full_url, 402, "Payment Required", {}, io.BytesIO(b"insufficient balance"))

            with (
                patch.dict(os.environ, {"WIND_API_KEY": "old-wind-key"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw._opener, "open", side_effect=raise_402),
            ):
                with self.assertRaises(SearchError) as ctx:
                    gw.search_tools({"question": "茅台"})
                self.assertEqual(ctx.exception.error_code, "BLOCKED_QUOTA")

            rec = store.get_record("wind_v3")
            assert rec is not None
            self.assertEqual(rec["reason_type"], "quota")

            with (
                patch.dict(os.environ, {"WIND_API_KEY": "new-wind-key"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw._opener, "open") as mock_open,
            ):
                def fake_open(req, timeout=None):
                    payload = json.loads(req.data.decode("utf-8"))
                    method = payload["method"]
                    if method == "initialize":
                        return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode("utf-8"))
                    if method == "notifications/initialized":
                        return _FakeResponse(b"")
                    return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"content": []}}).encode("utf-8"))

                mock_open.side_effect = fake_open
                res = gw.search_tools({"question": "茅台"})
                self.assertEqual(res["upstream_tool"], "market_search_tools")

    def test_edb_sub_quota_does_not_freeze_global_wind(self) -> None:
        from mcp_gateway.search import CooldownStore

        with tempfile.TemporaryDirectory() as tmp:
            store = CooldownStore(Path(tmp) / "provider-state.json")
            gw = wind.WindV3Gateway(_base_cap_def(quota_cooldown_seconds=86400), cooldown_store=store)
            public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

            def fake_open(req, timeout=None):
                payload = json.loads(req.data.decode("utf-8"))
                method = payload["method"]
                if method == "initialize":
                    return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode())
                if method == "notifications/initialized":
                    return _FakeResponse(b"")
                inner_name = payload["params"]["arguments"].get("toolName", "")
                if "edb" in inner_name:
                    return _FakeResponse(json.dumps({
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({
                                "code": "QUOTA_EXCEEDED",
                                "message": "本月 EDB 指标额度已用完。建议：可升级套餐获取更高额度，或等待下月配额重置后再使用。",
                            }, ensure_ascii=False)}],
                            "isError": True,
                        },
                    }).encode("utf-8"))
                return _FakeResponse(json.dumps({
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
                }).encode("utf-8"))

            with (
                patch.dict(os.environ, {"WIND_API_KEY": "k"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw._opener, "open", side_effect=fake_open),
            ):
                with self.assertRaises(SearchError) as ctx:
                    gw.call_tool({"tool_name": "edb_get_data", "arguments": {"ids": ["M001"]}})
                self.assertEqual(ctx.exception.error_code, "BLOCKED_SUB_QUOTA")
                self.assertEqual(ctx.exception.cooldown_scope, "edb")

                self.assertFalse(gw.is_scope_available("edb"))
                self.assertTrue(store.is_available("wind_v3", current_key="k"))
                res = gw.call_tool({"tool_name": "stock_get_realtime", "arguments": {"windCode": "600519.SH"}})
                self.assertEqual(res["provider"], "wind_v3")

    def test_concurrency_gate_enforces_serial_default_and_hard_cap_10(self) -> None:
        gw_capped = wind.WindV3Gateway(_base_cap_def(max_concurrency=99))
        self.assertEqual(gw_capped.max_concurrency, 10)

        with tempfile.TemporaryDirectory() as tmp:
            from mcp_gateway.search import CooldownStore

            store = CooldownStore(Path(tmp) / "provider-state.json")
            gw = wind.WindV3Gateway(_base_cap_def(max_concurrency=1), cooldown_store=store)
            public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

            counter_lock = threading.Lock()
            in_flight = 0
            in_flight_max = 0

            def fake_open(req, timeout=None):
                nonlocal in_flight, in_flight_max
                payload = json.loads(req.data.decode("utf-8"))
                method = payload["method"]
                if method == "initialize":
                    return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode())
                if method == "notifications/initialized":
                    return _FakeResponse(b"")
                with counter_lock:
                    in_flight += 1
                    in_flight_max = max(in_flight_max, in_flight)
                try:
                    time.sleep(0.05)
                finally:
                    with counter_lock:
                        in_flight -= 1
                return _FakeResponse(json.dumps({
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
                }).encode("utf-8"))

            with (
                patch.dict(os.environ, {"WIND_API_KEY": "k"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw._opener, "open", side_effect=fake_open),
            ):
                with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                    futs = [pool.submit(gw.search_tools, {"question": f"q{i}"}) for i in range(5)]
                    for f in futs:
                        f.result()

            self.assertEqual(in_flight_max, 1)

    def test_stateless_session_reuse_reduces_handshakes_and_clears_on_key_rotation(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def())  # default reuse_session=True
        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]
        methods: list[str] = []
        call_headers_seen: list[dict[str, str]] = []

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            headers = {k.lower(): v for k, v in req.header_items()}
            method = payload["method"]
            methods.append(method)
            if method == "initialize":
                # Mirror real Wind server: 200 OK with empty/absent Mcp-Session-Id
                return _FakeResponse(
                    json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {"protocolVersion": "2025-03-26"}}).encode(),
                    {"Content-Type": "application/json"},
                )
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            call_headers_seen.append(headers)
            return _FakeResponse(json.dumps({
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {"content": [{"type": "text", "text": "ok"}], "isError": False},
            }).encode("utf-8"))

        with (
            patch.dict(os.environ, {"WIND_API_KEY": "key-1"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", side_effect=fake_open),
        ):
            gw.search_tools({"question": "茅台"})
            gw.search_tools({"question": "五粮液"})
            self.assertEqual(methods.count("initialize"), 1)
            self.assertEqual(methods.count("tools/call"), 2)
            self.assertTrue(all("mcp-session-id" not in h for h in call_headers_seen))

        with (
            patch.dict(os.environ, {"WIND_API_KEY": "key-2"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", side_effect=fake_open),
        ):
            gw.search_tools({"question": "宁德时代"})
            self.assertEqual(methods.count("initialize"), 2)

    def test_403_distinguishes_rate_limit_from_quota_and_initialize_error_classified(self) -> None:
        from mcp_gateway.search import CooldownStore

        with tempfile.TemporaryDirectory() as tmp:
            store = CooldownStore(Path(tmp) / "provider-state.json")
            gw = wind.WindV3Gateway(
                _base_cap_def(quota_cooldown_seconds=3600, rate_limit_cooldown_seconds=120),
                cooldown_store=store,
            )
            public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

            def raise_403_rate(req, timeout=None):
                raise HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO("请求过于频繁，请稍后再试".encode("utf-8")))

            with (
                patch.dict(os.environ, {"WIND_API_KEY": "k1"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw._opener, "open", side_effect=raise_403_rate),
            ):
                with self.assertRaises(SearchError) as ctx:
                    gw.search_tools({"question": "茅台"})
                self.assertEqual(ctx.exception.error_code, "BLOCKED_RATE_LIMIT")

            rec = store.get_record("wind_v3")
            assert rec is not None
            self.assertEqual(rec["reason_type"], "rate_limit")

            store.clear("wind_v3")

            def init_rate_limit(req, timeout=None):
                payload = json.loads(req.data.decode("utf-8"))
                return _FakeResponse(json.dumps({
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "error": {"code": -32000, "message": "并发超限，请稍后重试"},
                }).encode("utf-8"))

            with (
                patch.dict(os.environ, {"WIND_API_KEY": "k1"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw._opener, "open", side_effect=init_rate_limit),
            ):
                with self.assertRaises(SearchError) as ctx2:
                    gw.search_tools({"question": "茅台"})
                self.assertEqual(ctx2.exception.error_code, "BLOCKED_RATE_LIMIT")
                self.assertFalse(store.is_available("wind_v3", current_key="k1"))

    def test_cooldown_store_cross_instance_sync_and_no_lost_updates(self) -> None:
        from mcp_gateway.search import CooldownStore

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "provider-state.json"
            store_a = CooldownStore(state_path)
            store_b = CooldownStore(state_path)

            store_a.set("wind_v3", 120, reason_type="rate_limit", api_key="k")
            self.assertFalse(store_b.is_available("wind_v3", current_key="k"))

            store_b.set("ifind:help", 120, reason_type="rate_limit", api_key="t")
            self.assertFalse(store_a.is_available("wind_v3", current_key="k"))
            self.assertFalse(store_a.is_available("ifind:help", current_key="t"))

    def test_router_skips_edb_cooled_wind_and_never_recommends_cooling_backup(self) -> None:
        from mcp_gateway.finance_router import FinanceRouterGateway, FinanceSource
        from mcp_gateway.search import CooldownStore

        with tempfile.TemporaryDirectory() as tmp:
            store = CooldownStore(Path(tmp) / "provider-state.json")
            wind_gw = wind.WindV3Gateway(_base_cap_def(), cooldown_store=store)

            class _FakeIFind:
                domains = {
                    "stock": "https://api-mcp.51ifind.com/stock",
                    "edb": "https://api-mcp.51ifind.com/edb",
                    "help": "https://api-mcp.51ifind.com/help",
                }

                def _check_domain_and_cooldown(self, domain: str) -> None:
                    if not store.is_available(f"ifind:{domain}", current_key="tok"):
                        raise SearchError("cooling down", retryable=True, status=429, error_code="BLOCKED_RATE_LIMIT")

                def list_tools(self, args: dict) -> dict:
                    return {"domain": args["domain"], "cached": False, "tool_count": 1, "tools": [{"name": "search_edb"}]}

                def call_tool(self, args: dict) -> dict:
                    raise SearchError(
                        "iFinD rate_limit exceeded for domain 'help' (cooldown 120s)",
                        retryable=True,
                        status=429,
                        error_code="BLOCKED_RATE_LIMIT",
                    )

            router = FinanceRouterGateway([
                FinanceSource("wind", "remote_mcp_v3", 10, _base_cap_def(), wind_gw, None),
                FinanceSource("ifind", "remote_mcp", 20, {}, _FakeIFind(), "stock"),
            ])

            with patch.dict(os.environ, {"WIND_API_KEY": "k"}):
                store.set("wind_v3:edb", 3600, reason_type="quota", api_key="k")
                res = router.discover({"question": "10年期国债收益率"})
                self.assertEqual(res["active_source"], "ifind")
                self.assertEqual(res["domain"], "edb")

                store.set("wind_v3", 3600, reason_type="quota", api_key="k")
                with self.assertRaises(SearchError) as ctx:
                    router.execute({"source": "ifind", "domain": "help", "tool_name": "get_help_info", "arguments": {}})
                self.assertNotIn("switch to backup [wind]", str(ctx.exception))
                self.assertIn("No healthy backup", str(ctx.exception))

    def test_ifind_403_rate_limit_and_retry_after_and_server_passthrough(self) -> None:
        from mcp_gateway.ifind import IFindGateway
        from mcp_gateway.search import CooldownStore
        from mcp_gateway.server import McpServer, ToolDefinition

        with tempfile.TemporaryDirectory() as tmp:
            store = CooldownStore(Path(tmp) / "provider-state.json")
            ifind_gw = IFindGateway(
                {
                    "env_key": "IFIND_MCP_TOKEN",
                    "domains": {"stock": "https://api-mcp.51ifind.com/stock"},
                    "allowed_hosts": ["api-mcp.51ifind.com"],
                    "allowed_ports": [443],
                    "quota_cooldown_seconds": 3600,
                    "rate_limit_cooldown_seconds": 120,
                },
                store,
            )
            public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

            def raise_403_rate(req, timeout=None):
                raise HTTPError(req.full_url, 403, "Forbidden", {"Retry-After": "30"}, io.BytesIO("请求过于频繁".encode("utf-8")))

            with (
                patch.dict(os.environ, {"IFIND_MCP_TOKEN": "tok-123"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch("mcp_gateway.ifind._SECURE_OPENER.open", side_effect=raise_403_rate),
            ):
                srv = McpServer(
                    tools={
                        "probe": ToolDefinition(
                            schema={"name": "probe", "inputSchema": {"type": "object"}},
                            handler=lambda args: ifind_gw.list_tools({"domain": "stock"}),
                        )
                    }
                )
                resp = srv.handle({
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "probe", "arguments": {}},
                })
                assert resp is not None
                sc = resp["result"]["structuredContent"]
                self.assertTrue(sc["isError"])
                self.assertEqual(sc["error_code"], "BLOCKED_RATE_LIMIT")
                self.assertTrue(sc["retryable"])
                self.assertEqual(sc["retry_after"], 30.0)
                rec = store.get_record("ifind:stock")
                assert rec is not None
                self.assertEqual(rec["reason_type"], "rate_limit")

    def test_search_normalizes_table_and_prevalidates_call_schema(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def())
        table_payload = {
            "columnNames": ["toolName", "score", "description", "params"],
            "rows": [[
                "stock_get_financials",
                0.96,
                "查询股票财务报表",
                json.dumps({
                    "type": "object",
                    "properties": {
                        "windCodes": {"type": "array", "items": {"type": "string"}},
                        "reportPeriod": {"type": "string"},
                        "currency": {"type": "string", "enum": ["CNY", "HKD", "USD"]},
                    },
                    "required": ["windCodes"],
                }),
            ]],
        }

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode())
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            return _FakeResponse(json.dumps({
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "structuredContent": table_payload,
                    "content": [{"type": "text", "text": json.dumps(table_payload, ensure_ascii=False)}],
                    "isError": False,
                },
            }).encode("utf-8"))

        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with (
            patch.dict(os.environ, {"WIND_API_KEY": "k"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", side_effect=fake_open),
        ):
            res = gw.search_tools({"question": "华测检测财务报表", "top_k": 5})

        self.assertEqual(res["tool_count"], 1)
        self.assertEqual(res["result"]["content"], [])
        with self.assertRaisesRegex(SearchError, "Missing required parameter"):
            gw.call_tool({"tool_name": "stock_get_financials", "arguments": {}})
        with self.assertRaisesRegex(SearchError, "did you mean 'windCodes'"):
            gw.call_tool({"tool_name": "stock_get_financials", "arguments": {"wind_codes": ["300012.SZ"]}})
        with self.assertRaisesRegex(SearchError, "Wrap single value in a JSON array"):
            gw.call_tool({"tool_name": "stock_get_financials", "arguments": {"windCodes": "300012.SZ"}})
        with self.assertRaisesRegex(SearchError, "Keep quotes around numeric strings"):
            gw.call_tool({"tool_name": "stock_get_financials", "arguments": {"windCodes": ["300012.SZ"], "reportPeriod": 20251231}})
        with self.assertRaisesRegex(SearchError, "must be one of"):
            gw.call_tool({"tool_name": "stock_get_financials", "arguments": {"windCodes": ["300012.SZ"], "currency": "EUR"}})

    def test_tool_error_preserves_message_and_does_not_cooldown_on_business_words(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def(quota_cooldown_seconds=3600))
        err_msg = "未识别到有效的金融标的:SMH.N；相近证券：SMH.O(VANECK半导体ETF)；分红次数参数无效"

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode())
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            return _FakeResponse(json.dumps({
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"code": "TOOL_ERROR", "message": err_msg}, ensure_ascii=False)}],
                    "isError": True,
                },
            }).encode("utf-8"))

        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with (
            patch.dict(os.environ, {"WIND_API_KEY": "k"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", side_effect=fake_open),
        ):
            with self.assertRaises(SearchError) as ctx:
                gw.call_tool({"tool_name": "stock_get_realtime", "arguments": {"windCode": "SMH.N"}})

        self.assertIn("SMH.O", str(ctx.exception))
        self.assertEqual(ctx.exception.error_code, "TOOL_ERROR")
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(gw._cooldown_until, 0.0)

    def test_permission_denied_does_not_cooldown_whole_provider(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def(quota_cooldown_seconds=3600))

        def fake_open(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode())
            if method == "notifications/initialized":
                return _FakeResponse(b"")
            return _FakeResponse(json.dumps({
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"code": "PERMISSION_DENIED", "message": "账号没有权限访问该工具"}, ensure_ascii=False)}],
                    "isError": True,
                },
            }).encode("utf-8"))

        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with (
            patch.dict(os.environ, {"WIND_API_KEY": "k"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", side_effect=fake_open),
        ):
            with self.assertRaises(SearchError) as ctx:
                gw.call_tool({"tool_name": "premium_tool", "arguments": {}})

        self.assertEqual(ctx.exception.error_code, "PERMISSION_DENIED")
        self.assertFalse(ctx.exception.retryable)
        self.assertIsNone(getattr(ctx.exception, "status", None))
        self.assertEqual(gw._cooldown_until, 0.0)

    def test_http_400_is_not_retryable_and_preserves_status(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def())
        public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

        def raise_400(req, timeout=None):
            raise HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"message":"invalid windCode"}'))

        with (
            patch.dict(os.environ, {"WIND_API_KEY": "k"}),
            patch("socket.getaddrinfo", return_value=public_addr),
            patch.object(gw._opener, "open", side_effect=raise_400),
        ):
            with self.assertRaises(SearchError) as ctx:
                gw.search_tools({"question": "测试"})

        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(getattr(ctx.exception, "status", None), 400)
        self.assertEqual(ctx.exception.error_code, "TOOL_ERROR")


if __name__ == "__main__":
    unittest.main()
