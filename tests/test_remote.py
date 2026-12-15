"""Remote mode: transport switch, Cloudflare Access JWT, /healthz, tool policy.

No Rent Manager calls. Keys are generated locally; the JWKS fetch is injected.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp.server.mcpserver import MCPServer
from starlette.testclient import TestClient

from rm_mcp import remote
from rm_mcp.remote import (
    AccessDenied,
    AccessJWTVerifier,
    RemoteConfigError,
    RemoteSettings,
    build_http_app,
    get_transport,
)

TEAM = "https://kline-test.cloudflareaccess.com"
AUD = "aud-rm-mcp-test"
REPO = Path(__file__).resolve().parents[1]
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _keypair(kid: str):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return key, jwk


RELEASE_SLOW = threading.Event()
KEY_A, JWK_A = _keypair("kid-a")
KEY_B, JWK_B = _keypair("kid-b")


def _token(key=KEY_A, kid="kid-a", **overrides):
    now = int(time.time())
    claims = {
        "aud": [AUD],
        "iss": TEAM,
        "iat": now,
        "nbf": now,
        "exp": now + 600,
        "type": "app",
        "common_name": "client-id-123.access",
        "sub": "",
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


class FakeCerts:
    def __init__(self, *jwks):
        self.jwks = list(jwks)
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        return {"keys": list(self.jwks), "public_cert": {}, "public_certs": []}


def _verifier(fetch=None, **kw):
    return AccessJWTVerifier(TEAM, [AUD], fetch=fetch or FakeCerts(JWK_A), **kw)


class TransportSwitchTests(unittest.TestCase):
    def test_default_is_stdio(self):
        self.assertEqual(get_transport({}), "stdio")
        self.assertEqual(get_transport({"RM_MCP_TRANSPORT": ""}), "stdio")
        self.assertEqual(get_transport({"RM_MCP_TRANSPORT": " STDIO "}), "stdio")

    def test_http_aliases(self):
        for value in ("http", "streamable-http", "streamable_http", "Streamable-HTTP"):
            self.assertEqual(get_transport({"RM_MCP_TRANSPORT": value}), "streamable-http")

    def test_sse_and_junk_refused(self):
        for value in ("sse", "websocket", "tcp"):
            with self.assertRaises(RemoteConfigError):
                get_transport({"RM_MCP_TRANSPORT": value})

    def test_main_stdio_unchanged(self):
        from rm_mcp import server

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RM_MCP_TRANSPORT", None)
            with mock.patch.object(server.mcp, "run") as run, mock.patch("rm_mcp.remote.run_http") as http:
                server.main()
        run.assert_called_once_with(transport="stdio")
        http.assert_not_called()

    def test_main_http_uses_remote(self):
        from rm_mcp import server

        with mock.patch.dict(os.environ, {"RM_MCP_TRANSPORT": "streamable-http"}):
            with mock.patch.object(server.mcp, "run") as run, mock.patch("rm_mcp.remote.run_http") as http:
                server.main()
        run.assert_not_called()
        http.assert_called_once_with(server.mcp)

    def test_remote_tool_list_has_create_charge_and_other_exclusions_unchanged(self):
        from rm_mcp import server

        names = {t.name for t in server.mcp._tool_manager.list_tools()}
        remote_names = names - remote.REMOTE_EXCLUDED_TOOLS
        self.assertIn("rm_create_charge", remote_names)
        self.assertIn("rm_list_charge_types", remote_names)
        # Exactly these stay withheld in remote mode. Adding to or removing from this set is a decision for Steve.
        expected_excluded = {
            "rm_search_bills", "rm_get_bill", "rm_list_gl_accounts", "rm_create_vendor_bill",
            "rm_attach_bill_file", "rm_update_vendor_bill",
            "rm_list_credit_cards", "rm_get_credit_card_transaction", "rm_create_credit_card_transaction",
            "rm_attach_credit_card_file", "rm_update_credit_card_transaction",
            "rm_list_banks", "rm_get_check", "rm_create_check", "rm_attach_check_file", "rm_update_check",
            "rm_upload_unit_image", "rm_upload_history_attachment", "rm_attach_vendor_file",
            "rm_attach_work_order_photo",
        }
        self.assertEqual(set(remote.REMOTE_EXCLUDED_TOOLS), expected_excluded)
        self.assertEqual(len(remote_names), 58)
        # Still no delete/void/close tools anywhere.
        for n in names:
            self.assertFalse(any(w in n.lower() for w in ("delete", "void", "close")), n)

    def test_stdio_tool_set_untouched_by_import(self):
        from rm_mcp import server

        names = {t.name for t in server.mcp._tool_manager.list_tools()}
        # Importing remote must not strip anything from the stdio server.
        self.assertTrue(remote.REMOTE_EXCLUDED_TOOLS <= names)
        self.assertEqual(len(names), 78)
        for tool in server.mcp._tool_manager.list_tools():
            self.assertIsNone(getattr(tool.fn, "__wrapped__", None), tool.name)


class SettingsTests(unittest.TestCase):
    def test_defaults_bind_loopback_8790(self):
        s = RemoteSettings.from_env({"CF_ACCESS_TEAM_DOMAIN": "kline-test", "CF_ACCESS_AUD": AUD})
        self.assertEqual((s.host, s.port), ("127.0.0.1", 8790))
        self.assertEqual(s.team_url, TEAM)
        self.assertEqual(s.audiences, (AUD,))
        self.assertEqual(s.tool_timeout_seconds, 85.0)

    def test_team_domain_forms(self):
        for v in ("kline-test", "kline-test.cloudflareaccess.com", TEAM, TEAM + "/"):
            self.assertEqual(remote.normalize_team_url(v), TEAM)
        with self.assertRaises(RemoteConfigError):
            remote.normalize_team_url("http://kline-test.cloudflareaccess.com")

    def test_refuses_to_start_without_access_config(self):
        with self.assertRaises(RemoteConfigError):
            RemoteSettings.from_env({})
        with self.assertRaises(RemoteConfigError):
            RemoteSettings.from_env({"CF_ACCESS_TEAM_DOMAIN": "kline-test"})

    def test_dev_bypass_only_on_loopback(self):
        s = RemoteSettings.from_env({"RM_MCP_DEV_AUTH_BYPASS": "1"})
        self.assertTrue(s.dev_auth_bypass)
        with self.assertRaises(RemoteConfigError):
            RemoteSettings.from_env({"RM_MCP_DEV_AUTH_BYPASS": "1", "RM_MCP_HOST": "0.0.0.0"})

    def test_timeout_capped_below_cloudflare_cutoff(self):
        base = {"CF_ACCESS_TEAM_DOMAIN": "kline-test", "CF_ACCESS_AUD": AUD}
        with self.assertRaises(RemoteConfigError):
            RemoteSettings.from_env({**base, "RM_MCP_TOOL_TIMEOUT_SECONDS": "120"})


class AccessJWTTests(unittest.TestCase):
    def test_accepts_valid_service_token(self):
        claims = _verifier().verify(_token())
        self.assertEqual(claims["common_name"], "client-id-123.access")

    def test_rejects_wrong_audience(self):
        with self.assertRaises(AccessDenied):
            _verifier().verify(_token(aud=["some-other-app"]))

    def test_rejects_wrong_issuer(self):
        with self.assertRaises(AccessDenied):
            _verifier().verify(_token(iss="https://evil.cloudflareaccess.com"))

    def test_rejects_expired(self):
        old = int(time.time()) - 3600
        with self.assertRaises(AccessDenied):
            _verifier().verify(_token(iat=old - 600, nbf=old - 600, exp=old))

    def test_rejects_missing_exp(self):
        with self.assertRaises(AccessDenied):
            _verifier().verify(_token(exp=None))

    def test_rejects_forged_signature(self):
        # Signed by key B but claiming key A's kid.
        with self.assertRaises(AccessDenied):
            _verifier().verify(_token(key=KEY_B, kid="kid-a"))

    def test_rejects_hs256_and_none(self):
        hs = jwt.encode({"aud": AUD, "iss": TEAM, "exp": int(time.time()) + 60, "iat": int(time.time())},
                        "x" * 40, algorithm="HS256", headers={"kid": "kid-a"})
        for bad in (hs, "e30.e30.", "not-a-jwt"):
            with self.assertRaises(AccessDenied):
                _verifier().verify(bad)

    def test_unknown_kid_refetches_once_then_accepts_rotated_key(self):
        certs = FakeCerts(JWK_A)
        clock = [1000.0]
        v = _verifier(fetch=certs, clock=lambda: clock[0], min_refetch_seconds=30)
        v.verify(_token())
        self.assertEqual(len(certs.calls), 1)
        certs.jwks = [JWK_A, JWK_B]  # Cloudflare rotated
        clock[0] += 31
        v.verify(_token(key=KEY_B, kid="kid-b"))
        self.assertEqual(len(certs.calls), 2)
        self.assertEqual(certs.calls[0], TEAM + "/cdn-cgi/access/certs")

    def test_unknown_kid_refetch_is_rate_limited(self):
        certs = FakeCerts(JWK_A)
        clock = [1000.0]
        v = _verifier(fetch=certs, clock=lambda: clock[0], min_refetch_seconds=30)
        v.verify(_token())
        for _ in range(5):
            with self.assertRaises(AccessDenied):
                v.verify(_token(key=KEY_B, kid="kid-zzz"))
        self.assertEqual(len(certs.calls), 1)

    def test_common_name_allow_list(self):
        v = _verifier(allowed_common_names=["client-id-123.access"])
        v.verify(_token())
        with self.assertRaises(AccessDenied):
            v.verify(_token(common_name="someone-else.access"))


def _toy_server():
    srv = MCPServer(name="toy")

    @srv.tool()
    def echo(text: str) -> str:
        """Echo."""
        return text

    @srv.tool()
    def slow() -> str:
        """Sleeps."""
        RELEASE_SLOW.wait(5)
        return "late"

    @srv.tool()
    def rm_create_check() -> str:
        """Financial; must be withheld remotely."""
        return "never"

    @srv.tool()
    def rm_upload_unit_image(file_path: str) -> str:
        """Local file; must be withheld remotely."""
        return "never"

    return srv


def _settings(**kw):
    base = dict(team_url=TEAM, audiences=(AUD,), public_hosts=("rm-mcp.klinepm.com",), tool_timeout_seconds=0.5)
    base.update(kw)
    return RemoteSettings(**base)


def _rpc(method, params=None, rid=1):
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}


INIT = _rpc(
    "initialize",
    {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
)


class HttpAppTests(unittest.TestCase):
    def _client(self, settings=None, verifier=None, client_addr=("127.0.0.1", 50000)):
        settings = settings or _settings()
        if verifier is None and not settings.dev_auth_bypass:
            verifier = _verifier()
        app = build_http_app(_toy_server(), settings, verifier)
        return TestClient(app, base_url="https://rm-mcp.klinepm.com", client=client_addr)

    def test_healthz_needs_no_token_and_leaks_nothing(self):
        with self._client() as c:
            r = c.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"ok": True, "service": "rm-mcp", "transport": "streamable-http",
                                    "auth": "cloudflare-access"})

    def test_missing_token_is_401_not_redirect(self):
        with self._client() as c:
            r = c.post("/mcp", json=INIT, headers=MCP_HEADERS, follow_redirects=False)
        self.assertEqual(r.status_code, 401)

    def test_invalid_token_is_401(self):
        with self._client() as c:
            for bad in (_token(aud=["x"]), _token(key=KEY_B, kid="kid-a"), "garbage"):
                r = c.post("/mcp", json=INIT, headers={**MCP_HEADERS, "Cf-Access-Jwt-Assertion": bad})
                self.assertEqual(r.status_code, 401, bad[:20])

    def test_valid_token_initialize_list_and_call(self):
        h = {**MCP_HEADERS, "Cf-Access-Jwt-Assertion": _token()}
        with self._client() as c:
            r = c.post("/mcp", json=INIT, headers=h)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.headers["content-type"].startswith("application/json"))
            self.assertNotIn("mcp-session-id", {k.lower() for k in r.headers})  # stateless
            r = c.post("/mcp", json=_rpc("tools/list", rid=2), headers=h)
            names = {t["name"] for t in r.json()["result"]["tools"]}
            self.assertEqual(names, {"echo", "slow"})
            r = c.post("/mcp", json=_rpc("tools/call", {"name": "echo", "arguments": {"text": "hi"}}, 3), headers=h)
            self.assertEqual(r.json()["result"]["content"][0]["text"], "hi")
            r = c.post("/mcp", json=_rpc("tools/call", {"name": "rm_create_check", "arguments": {}}, 4), headers=h)
            body = r.json()
            self.assertTrue("error" in body or body["result"].get("isError"), body)

    def test_tool_deadline_returns_timeout_payload(self):
        h = {**MCP_HEADERS, "Cf-Access-Jwt-Assertion": _token()}
        with self._client() as c:
            t0 = time.monotonic()
            r = c.post("/mcp", json=_rpc("tools/call", {"name": "slow", "arguments": {}}), headers=h)
            took = time.monotonic() - t0
        payload = json.loads(r.json()["result"]["content"][0]["text"])
        self.assertEqual(payload["error"]["type"], "ToolTimeout")
        self.assertIn("idempotency_key", payload["error"]["note"])
        self.assertLess(took, 1.8)
        # Let the abandoned worker finish so no thread outlives this test.
        RELEASE_SLOW.set()
        for t in threading.enumerate():
            if t.name == "rm-tool-slow":
                t.join(5)

    def test_unknown_host_header_rejected(self):
        h = {**MCP_HEADERS, "Cf-Access-Jwt-Assertion": _token()}
        app = build_http_app(_toy_server(), _settings(), _verifier())
        with TestClient(app, base_url="https://evil.example.com") as c:
            r = c.post("/mcp", json=INIT, headers=h)
        self.assertEqual(r.status_code, 421)

    def test_dev_bypass_loopback_only(self):
        s = _settings(team_url="", audiences=(), dev_auth_bypass=True, public_hosts=())
        app = build_http_app(_toy_server(), s, None)
        with TestClient(app, base_url="http://127.0.0.1:8790", client=("127.0.0.1", 5)) as c:
            self.assertEqual(c.post("/mcp", json=INIT, headers=MCP_HEADERS).status_code, 200)
            self.assertEqual(c.get("/healthz").json()["auth"], "dev-bypass")
        with TestClient(build_http_app(_toy_server(), s, None), base_url="http://127.0.0.1:8790",
                        client=("203.0.113.9", 5)) as c:
            self.assertEqual(c.post("/mcp", json=INIT, headers=MCP_HEADERS).status_code, 401)


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RealServerSubprocessTests(unittest.TestCase):
    """Start the real rm_mcp server in HTTP mode (dev bypass, loopback) and list its tools.

    tools/list needs no Rent Manager login, so this makes no RM calls.
    """

    def test_real_server_http_mode(self):
        import httpx

        port = _free_port()
        env = {
            **os.environ,
            "RM_MCP_TRANSPORT": "streamable-http",
            "RM_MCP_DEV_AUTH_BYPASS": "1",
            "RM_MCP_PORT": str(port),
            "RM_USERNAME": "unused",
            "RM_PASSWORD": "unused",
            "RM_TOKEN_CACHE": "/nonexistent-dir-for-test/token.json",
        }
        proc = subprocess.Popen([sys.executable, "-m", "rm_mcp"], cwd=REPO, env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            base = f"http://127.0.0.1:{port}"
            for _ in range(100):
                try:
                    if httpx.get(base + "/healthz", timeout=0.5).status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            else:
                self.fail("server did not come up: " + proc.stderr.read1().decode(errors="replace")[-2000:])
            r = httpx.post(base + "/mcp", json=_rpc("tools/list"), headers=MCP_HEADERS, timeout=10)
            self.assertEqual(r.status_code, 200, r.text)
            names = {t["name"] for t in r.json()["result"]["tools"]}
            self.assertFalse(names & remote.REMOTE_EXCLUDED_TOOLS)
            self.assertEqual(len(names), 78 - len(remote.REMOTE_EXCLUDED_TOOLS))
            for keep in ("rm_create_work_order", "rm_update_work_order", "rm_add_note", "rm_create_task",
                         "rm_update_unit_udf", "rm_rent_roll", "rm_auth_status"):
                self.assertIn(keep, names)
            r = httpx.post(base + "/mcp", json=_rpc("tools/call", {"name": "rm_write_matrix_status", "arguments": {}}),
                           headers=MCP_HEADERS, timeout=10)
            self.assertTrue(json.loads(r.json()["result"]["content"][0]["text"])["ok"])
        finally:
            proc.terminate()
            proc.wait(timeout=10)
