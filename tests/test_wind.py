"""Unit tests for mcp_gateway.wind (Wind v3 search-call-v1 adapter)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


def _load_wind_module():
    """Load wind.py either inside the real mcp_gateway package or standalone."""
    try:
        from mcp_gateway import wind as mod  # type: ignore
        return mod
    except ImportError:
        pass

    # Standalone test mode: stub minimal mcp_gateway.search symbols
    pkg = types.ModuleType("mcp_gateway")
    pkg.__path__ = [str(Path(__file__).resolve().parent)]
    search_mod = types.ModuleType("mcp_gateway.search")

    class SearchError(Exception):
        def __init__(self, message: str, *, retryable: bool) -> None:
            super().__init__(message)
            self.retryable = retryable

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

        # 1. initialize
        init_payload, init_headers = captured_requests[0]
        self.assertEqual(init_payload["method"], "initialize")
        self.assertEqual(init_headers["authorization"], "Bearer secret-wind-key")
        self.assertEqual(init_headers["user-agent"], "MCPHub-lite/3.0.0")

        # 2. notifications/initialized (no id, carries Mcp-Session-Id)
        notify_payload, notify_headers = captured_requests[1]
        self.assertEqual(notify_payload["method"], "notifications/initialized")
        self.assertNotIn("id", notify_payload)
        self.assertEqual(notify_headers["mcp-session-id"], "sess-xyz")
        self.assertEqual(notify_headers["mcp-protocol-version"], "2025-03-26")

        # 3. tools/call -> market_call_tool with JSON-stringified arguments and _meta
        call_payload, call_headers = captured_requests[2]
        self.assertEqual(call_headers["mcp-session-id"], "sess-xyz")
        self.assertEqual(call_payload["params"]["name"], "market_call_tool")
        self.assertEqual(call_payload["params"]["_meta"], {"clientVersion": "3.0.0"})
        inner_args = call_payload["params"]["arguments"]
        self.assertEqual(inner_args["toolName"], "get_stock_kline")
        self.assertIsInstance(inner_args["arguments"], str)
        self.assertEqual(json.loads(inner_args["arguments"]), {"windcode": "600519.SH", "aftype": "0"})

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

    def test_retry_once_on_call_timeout(self) -> None:
        gw = wind.WindV3Gateway(_base_cap_def(retry_on_call_timeout=1))
        call_count = 0

        def fake_open(req, timeout=None):
            nonlocal call_count
            payload = json.loads(req.data.decode("utf-8"))
            method = payload["method"]
            if method == "initialize":
                return _FakeResponse(json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": {}}).encode())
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

    def test_429_persists_cooldown_and_key_rotation_unfreezes(self) -> None:
        import io
        import tempfile
        from urllib.error import HTTPError
        from mcp_gateway.search import CooldownStore

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "provider-state.json"
            store = CooldownStore(state_path)
            gw = wind.WindV3Gateway(_base_cap_def(quota_cooldown_seconds=3600), cooldown_store=store)
            public_addr = [(2, 1, 6, "", ("1.1.1.1", 443))]

            def raise_429(req, timeout=None):
                raise HTTPError(req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b""))

            with (
                patch.dict(os.environ, {"WIND_API_KEY": "old-wind-key"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw._opener, "open", side_effect=raise_429),
            ):
                with self.assertRaisesRegex(SearchError, "429"):
                    gw.search_tools({"question": "茅台"})

            # A brand-new gateway reading the same persisted state must remain in cooldown
            store_reloaded = CooldownStore(state_path)
            gw_reloaded = wind.WindV3Gateway(_base_cap_def(quota_cooldown_seconds=3600), cooldown_store=store_reloaded)
            with patch.dict(os.environ, {"WIND_API_KEY": "old-wind-key"}):
                with self.assertRaisesRegex(SearchError, "quota cooldown"):
                    gw_reloaded.search_tools({"question": "茅台"})

            # Rotating WIND_API_KEY automatically unfreezes via CooldownStore
            ok_resp = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}).encode("utf-8")
            with (
                patch.dict(os.environ, {"WIND_API_KEY": "new-wind-key"}),
                patch("socket.getaddrinfo", return_value=public_addr),
                patch.object(gw_reloaded._opener, "open") as mock_open,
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
                res = gw_reloaded.search_tools({"question": "茅台"})
                self.assertEqual(res["upstream_tool"], "market_search_tools")


if __name__ == "__main__":
    unittest.main()