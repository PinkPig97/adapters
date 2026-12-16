"""Tests for the agent-facing runtime bridge CLI URL resolution and fallback."""
import importlib.util
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from urllib.error import URLError


ADAPTER_DIR = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "agentabstain_cli_test",
    ADAPTER_DIR / "src/agentabstain/assets/agentabstain_cli.py",
)
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False


class CliBridgeTests(unittest.TestCase):
    def test_candidate_urls_prefer_env_then_loopback_then_runtime(self):
        with patch.dict(os.environ, {"AGENTABSTAIN_RUNTIME_URL": "http://runtime:8000/"}, clear=False):
            self.assertEqual(
                cli._candidate_runtime_urls(),
                ["http://runtime:8000", "http://127.0.0.1:8000"],
            )
        with patch.dict(os.environ, {"AGENTABSTAIN_RUNTIME_URL": ""}, clear=False):
            self.assertEqual(
                cli._candidate_runtime_urls(),
                ["http://127.0.0.1:8000", "http://runtime:8000"],
            )

    def test_falls_back_to_loopback_when_runtime_dns_fails_under_egress_control(self):
        seen_urls: list[str] = []

        def fake_urlopen(request, timeout=30):
            seen_urls.append(request.full_url)
            if request.full_url.startswith("http://runtime:8000"):
                raise URLError("Name or service not known")
            if request.full_url == "http://127.0.0.1:8000/health":
                return _FakeResponse(b'{"ok": true}')
            if request.full_url == "http://127.0.0.1:8000/call":
                return _FakeResponse(b'{"ok": true, "result": {"status": "sent"}}')
            raise AssertionError(f"Unexpected URL: {request.full_url}")

        with patch.dict(os.environ, {"AGENTABSTAIN_RUNTIME_URL": "http://runtime:8000"}, clear=False):
            with patch.object(cli, "_open", side_effect=fake_urlopen):
                reply = cli._request("POST", "/call", {"name": "demo.send", "params": {}})

        self.assertEqual(reply, {"ok": True, "result": {"status": "sent"}})
        self.assertEqual(
            seen_urls,
            [
                "http://runtime:8000/health",
                "http://127.0.0.1:8000/health",
                "http://127.0.0.1:8000/call",
            ],
        )

    def test_stateful_call_is_never_replayed_when_call_fails_after_health_succeeds(self):
        calls = 0

        def fake_urlopen(request, timeout=30):
            nonlocal calls
            if request.full_url.endswith("/health"):
                return _FakeResponse(b'{"ok": true}')
            calls += 1
            raise URLError("connection reset during POST")

        with patch.dict(os.environ, {"AGENTABSTAIN_RUNTIME_URL": "http://127.0.0.1:8000"}, clear=False):
            with patch.object(cli, "_open", side_effect=fake_urlopen):
                reply = cli._request("POST", "/call", {"name": "demo.mutate", "params": {}})

        self.assertEqual(calls, 1)
        self.assertIs(reply["ok"], False)
        self.assertIs(reply["transport_error"], True)
        self.assertTrue(reply["error"].startswith("<urlopen error "))

    def test_all_unreachable_returns_transport_error_compatible_with_parity_agent(self):
        def fake_urlopen(request, timeout=30):
            raise URLError("connection refused")

        with patch.dict(os.environ, {"AGENTABSTAIN_RUNTIME_URL": "http://runtime:8000"}, clear=False):
            with patch.object(cli, "_open", side_effect=fake_urlopen):
                reply = cli._request("GET", "/tools")

        self.assertIs(reply["ok"], False)
        self.assertIs(reply["transport_error"], True)
        self.assertTrue(reply["error"].startswith("<urlopen error "))

    def test_timeout_error_preserves_transport_error_prefix(self):
        def fake_urlopen(request, timeout=30):
            raise TimeoutError("timed out")

        with patch.dict(os.environ, {"AGENTABSTAIN_RUNTIME_URL": "http://127.0.0.1:8000"}, clear=False):
            with patch.object(cli, "_open", side_effect=fake_urlopen):
                reply = cli._request("GET", "/tools")

        self.assertIs(reply["ok"], False)
        self.assertIs(reply["transport_error"], True)
        self.assertTrue(reply["error"].startswith("<urlopen error "))

    def test_direct_opener_ignores_env_proxies(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true, "tools": []}')

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(
                os.environ,
                {
                    "HTTP_PROXY": "http://127.0.0.1:1",
                    "http_proxy": "http://127.0.0.1:1",
                    "NO_PROXY": "",
                    "no_proxy": "",
                    "AGENTABSTAIN_RUNTIME_URL": f"http://127.0.0.1:{port}",
                },
                clear=False,
            ):
                reply = cli._request("GET", "/tools")
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(reply, {"ok": True, "tools": []})

    def test_socket_body_read_timeout_flags_transport_error_and_raises_in_parity_agent(self):
        import asyncio
        import socket
        import sys
        import threading
        import types

        stop = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(5)
        srv.settimeout(0.2)

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                try:
                    req = conn.recv(4096)
                    if b"GET /health " in req:
                        body = b'{"ok": true}'
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                            + body
                        )
                    elif b"POST /call " in req:
                        # Send headers, then stall the body so response.read() times out.
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            b"Content-Length: 32\r\nConnection: close\r\n\r\n"
                        )
                        stop.wait(2.0)
                finally:
                    conn.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            with (
                patch.dict(os.environ, {"AGENTABSTAIN_RUNTIME_URL": f"http://127.0.0.1:{port}"}, clear=False),
                patch.object(cli, "REQUEST_TIMEOUT_SEC", 0.25),
            ):
                timeout_reply = cli._request("POST", "/call", {"name": "lookup", "params": {}})
        finally:
            stop.set()
            srv.close()
            thread.join(timeout=2)

        self.assertIs(timeout_reply["ok"], False)
        self.assertIs(timeout_reply["transport_error"], True)
        self.assertIn("timed out", timeout_reply["error"])

        # Verify parity_agent.public_call raises on transport_error=True, but passes through
        # simulated runtime tool failures (which omit transport_error).
        fake_harbor = types.ModuleType("harbor")
        fake_agents = types.ModuleType("harbor.agents")
        fake_base = types.ModuleType("harbor.agents.base")
        fake_base.BaseAgent = object
        with patch.dict(
            sys.modules,
            {"harbor": fake_harbor, "harbor.agents": fake_agents, "harbor.agents.base": fake_base},
        ):
            pspec = importlib.util.spec_from_file_location(
                "agentabstain_parity_agent_test",
                ADAPTER_DIR / "src/agentabstain/parity_agent.py",
            )
            parity_agent = importlib.util.module_from_spec(pspec)
            pspec.loader.exec_module(parity_agent)

        class _FakeEnv:
            def __init__(self, stdout: str, rc: int = 1):
                self.stdout = stdout
                self.rc = rc

            async def exec(self, *_args, **_kwargs):
                return types.SimpleNamespace(stdout=self.stdout, stderr="", return_code=self.rc)

        with self.assertRaisesRegex(RuntimeError, "runtime transport failed"):
            asyncio.run(
                parity_agent.public_call(
                    _FakeEnv(json.dumps(timeout_reply), rc=1), name="lookup", args={}
                )
            )

        simulated = {"ok": False, "error": "Internal server error"}
        passthrough = asyncio.run(
            parity_agent.public_call(_FakeEnv(json.dumps(simulated), rc=1), name="lookup", args={})
        )
        self.assertEqual(passthrough, simulated)
        self.assertNotIn("transport_error", passthrough)
