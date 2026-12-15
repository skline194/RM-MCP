"""Remote mode: Streamable HTTP behind Cloudflare Access.

stdio stays the default (`RM_MCP_TRANSPORT` unset or `stdio`), and nothing in
this module runs in stdio mode, so an existing stdio install behaves exactly as
before. Setting `RM_MCP_TRANSPORT=streamable-http` (alias `http`) starts a
stateless, JSON-response Streamable HTTP server on 127.0.0.1:8790 by default.

Every request except `GET /healthz` must carry a valid Cloudflare Access JWT in
`Cf-Access-Jwt-Assertion`. The token is checked against the team's signing keys
(`https://<team>.cloudflareaccess.com/cdn-cgi/access/certs`), the issuer, the
application AUD, and the expiry. A missing or invalid token gets 401.

Remote mode also:
- drops the financial tool families (vendor bills, credit cards, checks/banks)
  and the tools that read a local file path, so a remote caller can never post
  money or read files off the server;
- caps each tool call at RM_MCP_TOOL_TIMEOUT_SECONDS (default 85, below
  Cloudflare's 100-second idle cut-off).
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import threading
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import jwt

log = logging.getLogger("rm-mcp.remote")

TRANSPORT_ENV = "RM_MCP_TRANSPORT"
STDIO = "stdio"
STREAMABLE_HTTP = "streamable-http"
_TRANSPORT_ALIASES = {
    "": STDIO,
    "stdio": STDIO,
    "http": STREAMABLE_HTTP,
    "streamable-http": STREAMABLE_HTTP,
    "streamable_http": STREAMABLE_HTTP,
}

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8790
MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"
ACCESS_JWT_HEADER = "cf-access-jwt-assertion"
DEFAULT_TOOL_TIMEOUT_SECONDS = 85.0
# Cloudflare closes a proxied response that sends nothing for 100 seconds.
MAX_TOOL_TIMEOUT_SECONDS = 95.0
DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024

# Never registered in remote mode. Lucy's role cannot post money anyway; this
# makes it impossible from the remote endpoint even if RM permissions change.
# rm_create_charge (add-only tenant ledger charges) is deliberately NOT here: Steve
# approved exposing it remotely on 2026-12-14. It keeps every guardrail (dry run by
# default, requested_by + approved_by, charge_guard add-only POST /Charges, duplicate
# check, audit log). Nothing else was opened up.
FINANCIAL_TOOLS = frozenset(
    {
        # vendor bills / GL
        "rm_search_bills",
        "rm_get_bill",
        "rm_list_gl_accounts",
        "rm_create_vendor_bill",
        "rm_attach_bill_file",
        "rm_update_vendor_bill",
        # credit card transactions
        "rm_list_credit_cards",
        "rm_get_credit_card_transaction",
        "rm_create_credit_card_transaction",
        "rm_attach_credit_card_file",
        "rm_update_credit_card_transaction",
        # checks / banks
        "rm_list_banks",
        "rm_get_check",
        "rm_create_check",
        "rm_attach_check_file",
        "rm_update_check",
    }
)
# These take `file_path` on the server's own disk. A remote caller has no files
# there, and allowing it would let a caller upload any readable server file
# (credentials included) to Rent Manager. A content-upload variant is a follow-up.
LOCAL_FILE_TOOLS = frozenset(
    {
        "rm_upload_unit_image",
        "rm_upload_history_attachment",
        "rm_attach_vendor_file",
        "rm_attach_work_order_photo",
    }
)
REMOTE_EXCLUDED_TOOLS = FINANCIAL_TOOLS | LOCAL_FILE_TOOLS


class RemoteConfigError(ValueError):
    """Remote mode is misconfigured; the server refuses to start."""


class AccessDenied(Exception):
    """A request's Cloudflare Access token is missing or invalid."""


def get_transport(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    raw = (env.get(TRANSPORT_ENV) or "").strip().lower()
    try:
        return _TRANSPORT_ALIASES[raw]
    except KeyError:
        raise RemoteConfigError(
            f"{TRANSPORT_ENV}={raw!r} is not supported. Use 'stdio' (default) or "
            "'streamable-http'. Legacy SSE is intentionally not offered."
        ) from None


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def normalize_team_url(value: str) -> str:
    """'kline', 'kline.cloudflareaccess.com' or a full URL -> https://kline.cloudflareaccess.com"""
    v = (value or "").strip().rstrip("/")
    if not v:
        return ""
    if v.startswith("http://"):
        raise RemoteConfigError("CF_ACCESS_TEAM_DOMAIN must use https")
    v = v.removeprefix("https://")
    if "/" in v:
        raise RemoteConfigError("CF_ACCESS_TEAM_DOMAIN must be a host, not a path")
    if "." not in v:
        v = f"{v}.cloudflareaccess.com"
    return f"https://{v}"


def _csv(value: str | None) -> tuple[str, ...]:
    return tuple(p.strip() for p in (value or "").split(",") if p.strip())


@dataclass(frozen=True)
class RemoteSettings:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    public_hosts: tuple[str, ...] = ()
    team_url: str = ""
    audiences: tuple[str, ...] = ()
    allowed_common_names: tuple[str, ...] = ()
    dev_auth_bypass: bool = False
    tool_timeout_seconds: float = DEFAULT_TOOL_TIMEOUT_SECONDS
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    excluded_tools: frozenset[str] = field(default=REMOTE_EXCLUDED_TOOLS)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "RemoteSettings":
        env = os.environ if env is None else env
        try:
            port = int(env.get("RM_MCP_PORT") or DEFAULT_PORT)
            timeout = float(env.get("RM_MCP_TOOL_TIMEOUT_SECONDS") or DEFAULT_TOOL_TIMEOUT_SECONDS)
            max_body = int(env.get("RM_MCP_MAX_BODY_BYTES") or DEFAULT_MAX_BODY_BYTES)
        except ValueError as exc:
            raise RemoteConfigError(f"Bad numeric remote setting: {exc}") from None
        settings = cls(
            host=(env.get("RM_MCP_HOST") or DEFAULT_HOST).strip(),
            port=port,
            public_hosts=tuple(h.lower() for h in _csv(env.get("RM_MCP_PUBLIC_HOSTS"))),
            team_url=normalize_team_url(env.get("CF_ACCESS_TEAM_DOMAIN", "")),
            audiences=_csv(env.get("CF_ACCESS_AUD")),
            allowed_common_names=_csv(env.get("CF_ACCESS_ALLOWED_CLIENT_IDS")),
            dev_auth_bypass=(env.get("RM_MCP_DEV_AUTH_BYPASS") or "").strip() == "1",
            tool_timeout_seconds=timeout,
            max_body_bytes=max_body,
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if not (0 < self.port < 65536):
            raise RemoteConfigError(f"RM_MCP_PORT out of range: {self.port}")
        if not (0 < self.tool_timeout_seconds <= MAX_TOOL_TIMEOUT_SECONDS):
            raise RemoteConfigError(
                f"RM_MCP_TOOL_TIMEOUT_SECONDS must be in (0, {MAX_TOOL_TIMEOUT_SECONDS:g}]; "
                "Cloudflare cuts responses idle for 100 s."
            )
        if self.max_body_bytes <= 0:
            raise RemoteConfigError("RM_MCP_MAX_BODY_BYTES must be positive")
        if self.dev_auth_bypass:
            if not is_loopback(self.host):
                raise RemoteConfigError(
                    "RM_MCP_DEV_AUTH_BYPASS=1 is only allowed when RM_MCP_HOST is a loopback address."
                )
            return
        if not self.team_url or not self.audiences:
            raise RemoteConfigError(
                "Remote mode needs CF_ACCESS_TEAM_DOMAIN and CF_ACCESS_AUD. Refusing to start "
                "an unauthenticated HTTP server."
            )

    @property
    def auth_mode(self) -> str:
        return "dev-bypass" if self.dev_auth_bypass else "cloudflare-access"


# --- Cloudflare Access JWT -------------------------------------------------


def _default_fetch(url: str) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "rm-mcp"})
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - fixed https URL
        return json.loads(resp.read().decode("utf-8"))


class AccessJWTVerifier:
    """Verify Cloudflare Access application tokens (RS256) with a cached JWKS.

    Keys are cached for `ttl` seconds. An unknown `kid` (Cloudflare rotated keys)
    triggers one refetch, at most every `min_refetch_seconds`, so a flood of junk
    tokens cannot hammer the certs endpoint.
    """

    def __init__(
        self,
        team_url: str,
        audiences: Iterable[str],
        *,
        allowed_common_names: Iterable[str] = (),
        fetch: Callable[[str], dict[str, Any]] | None = None,
        ttl: float = 3600.0,
        min_refetch_seconds: float = 30.0,
        leeway: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not team_url or not list(audiences):
            raise RemoteConfigError("Access verifier needs a team URL and at least one AUD")
        self.team_url = team_url.rstrip("/")
        self.certs_url = f"{self.team_url}/cdn-cgi/access/certs"
        self.audiences = list(audiences)
        self.allowed_common_names = frozenset(allowed_common_names)
        self._fetch = fetch or _default_fetch
        self._ttl = ttl
        self._min_refetch = min_refetch_seconds
        self._leeway = leeway
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None

    def _refresh(self) -> None:
        data = self._fetch(self.certs_url)
        keys: dict[str, Any] = {}
        for jwk in (data or {}).get("keys", []):
            kid = jwk.get("kid")
            if not kid or jwk.get("kty") != "RSA":
                continue
            try:
                keys[kid] = jwt.PyJWK(jwk, algorithm="RS256").key
            except jwt.PyJWTError:
                continue
        if not keys:
            raise AccessDenied("Access signing keys could not be loaded")
        self._keys = keys
        self._fetched_at = self._clock()

    def _key_for(self, kid: str) -> Any:
        with self._lock:
            now = self._clock()
            stale = self._fetched_at is None or now - self._fetched_at > self._ttl
            if stale:
                self._refresh()
            key = self._keys.get(kid)
            if key is None and self._fetched_at is not None and now - self._fetched_at >= self._min_refetch:
                self._refresh()
                key = self._keys.get(kid)
            if key is None:
                raise AccessDenied("Token signed with an unknown key")
            return key

    def verify(self, token: str) -> dict[str, Any]:
        if not token:
            raise AccessDenied("Missing Cf-Access-Jwt-Assertion")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AccessDenied("Malformed token") from None
        if header.get("alg") != "RS256":
            raise AccessDenied("Unexpected token algorithm")
        kid = header.get("kid")
        if not kid:
            raise AccessDenied("Token has no key id")
        key = self._key_for(kid)
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.audiences,
                issuer=self.team_url,
                leeway=self._leeway,
                options={"require": ["exp", "iat", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise AccessDenied(f"Token rejected: {exc.__class__.__name__}") from None
        if self.allowed_common_names:
            if claims.get("common_name") not in self.allowed_common_names:
                raise AccessDenied("Service token is not on the allow list")
        return claims


def identity_of(claims: Mapping[str, Any]) -> str:
    """Who called, for logs. Service tokens carry common_name; users carry email."""
    return str(claims.get("common_name") or claims.get("email") or claims.get("sub") or "unknown")


# --- ASGI middleware -------------------------------------------------------


async def _send_json(send: Callable, status: int, payload: dict[str, Any], *, head: bool = False) -> None:
    body = json.dumps(payload).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b"" if head else body})


class AccessAuthMiddleware:
    """Health endpoint + Cloudflare Access check in front of the MCP app."""

    def __init__(self, app: Any, settings: RemoteSettings, verifier: AccessJWTVerifier | None) -> None:
        if verifier is None and not settings.dev_auth_bypass:
            raise RemoteConfigError("An Access verifier is required unless the dev bypass is on")
        self.app = app
        self.settings = settings
        self.verifier = verifier

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        if path == HEALTH_PATH and method in ("GET", "HEAD"):
            await _send_json(
                send,
                200,
                {"ok": True, "service": "rm-mcp", "transport": STREAMABLE_HTTP, "auth": self.settings.auth_mode},
                head=method == "HEAD",
            )
            return

        if self.settings.dev_auth_bypass:
            client_host = (scope.get("client") or ("", 0))[0]
            if not is_loopback(client_host):
                await _send_json(send, 401, {"ok": False, "error": "dev bypass accepts loopback clients only"})
                return
            who = "dev-bypass"
        else:
            token = ""
            for name, value in scope.get("headers", []):
                if name.lower() == ACCESS_JWT_HEADER.encode():
                    token = value.decode("latin-1").strip()
                    break
            if not token:
                log.warning("401 %s %s: missing Access token", method, path)
                await _send_json(send, 401, {"ok": False, "error": "Cloudflare Access token required"})
                return
            try:
                import anyio.to_thread

                claims = await anyio.to_thread.run_sync(self.verifier.verify, token)  # type: ignore[union-attr]
            except AccessDenied as exc:
                log.warning("401 %s %s: %s", method, path, exc)
                await _send_json(send, 401, {"ok": False, "error": "Cloudflare Access token invalid"})
                return
            except Exception:  # noqa: BLE001 - certs fetch failure, etc.
                log.exception("401 %s %s: Access verification error", method, path)
                await _send_json(send, 401, {"ok": False, "error": "Cloudflare Access token could not be verified"})
                return
            who = identity_of(claims)
        scope.setdefault("state", {})["rm_mcp_identity"] = who
        log.info("access ok: %s %s %s", who, method, path)
        await self.app(scope, receive, send)


# --- tool guards -----------------------------------------------------------


def _timeout_payload(name: str, seconds: float) -> str:
    return json.dumps(
        {
            "ok": False,
            "error": {
                "type": "ToolTimeout",
                "message": f"{name} did not finish within {seconds:g} seconds.",
                "note": (
                    "The Rent Manager call may still finish in the background. For a live write, do not "
                    "retry under a new idempotency_key. Retrying with the SAME key replays the result, "
                    "or reports idempotency_uncertain until someone checks Rent Manager. For reads, narrow "
                    "the request (one property, a shorter window) and try again."
                ),
            },
        }
    )


def with_deadline(fn: Callable[..., Any], name: str, seconds: float) -> Callable[..., Any]:
    """Run a sync tool in a daemon thread and stop waiting after `seconds`."""

    def guarded(*args: Any, **kwargs: Any) -> Any:
        box: dict[str, Any] = {}
        started = time.monotonic()

        def run() -> None:
            try:
                box["result"] = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
                box["error"] = exc

        worker = threading.Thread(target=run, name=f"rm-tool-{name}", daemon=True)
        worker.start()
        worker.join(seconds)
        elapsed = time.monotonic() - started
        if worker.is_alive():
            log.warning("tool %s timed out after %.1fs (still running in background)", name, elapsed)
            return _timeout_payload(name, seconds)
        log.info("tool %s finished in %.2fs", name, elapsed)
        if "error" in box:
            raise box["error"]
        return box.get("result")

    guarded.__name__ = getattr(fn, "__name__", name)
    guarded.__doc__ = getattr(fn, "__doc__", None)
    guarded.__wrapped__ = fn  # type: ignore[attr-defined]
    return guarded


def apply_remote_tool_policy(server: Any, settings: RemoteSettings) -> list[str]:
    """Drop excluded tools and wrap the rest with the deadline. Returns removed names."""
    removed = []
    for name in sorted(settings.excluded_tools):
        if server._tool_manager.get_tool(name) is not None:
            server.remove_tool(name)
            removed.append(name)
    for tool in server._tool_manager.list_tools():
        if tool.is_async or getattr(tool.fn, "__wrapped__", None) is not None:
            continue
        tool.fn = with_deadline(tool.fn, tool.name, settings.tool_timeout_seconds)
    return removed


# --- app assembly ----------------------------------------------------------


def transport_security_for(settings: RemoteSettings) -> Any:
    from mcp.server.transport_security import TransportSecuritySettings

    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    for h in settings.public_hosts:
        hosts += [h, f"{h}:*"]
        origins += [f"https://{h}"]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins
    )


def build_http_app(server: Any, settings: RemoteSettings, verifier: AccessJWTVerifier | None = None) -> Any:
    """Stateless, JSON-response Streamable HTTP app wrapped in the Access check."""
    removed = apply_remote_tool_policy(server, settings)
    log.info("remote mode: %d tools exposed, %d withheld", len(server._tool_manager.list_tools()), len(removed))
    if verifier is None and not settings.dev_auth_bypass:
        verifier = AccessJWTVerifier(
            settings.team_url, settings.audiences, allowed_common_names=settings.allowed_common_names
        )
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=True,
        stateless_http=True,
        max_request_body_size=settings.max_body_bytes,
        transport_security=transport_security_for(settings),
        host=settings.host,
    )
    return AccessAuthMiddleware(app, settings, verifier)


def run_http(server: Any, settings: RemoteSettings | None = None) -> None:  # pragma: no cover - blocking
    import uvicorn

    settings = settings or RemoteSettings.from_env()
    if settings.dev_auth_bypass:
        log.warning("RM_MCP_DEV_AUTH_BYPASS=1: no Access check, loopback clients only. Never use in production.")
    app = build_http_app(server, settings)
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info", proxy_headers=False)
