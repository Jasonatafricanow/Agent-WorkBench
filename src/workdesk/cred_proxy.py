"""Lightweight stdlib Credential-Injecting Proxy for Always-On executors (ADR-0007).

Keeps high-sensitivity upstream API keys and PATs strictly on the NAS side (in a `0600` config
file, never stored in SQLite and never exposed to local CLI subprocesses). Executors authenticate
with their existing WorkBench executor Bearer token and call:

    <METHOD> /proxy/<route_name>/<upstream_path>[?query]

Security boundaries enforced here:
- Executor authentication via `executors.resolve(db, Authorization)`.
- Strict route existence, HTTP method, and normalized path-prefix allowlists (403 on violation).
- SSRF guard blocking private/loopback/link-local/metadata IPs unless `allow_private_upstream=true`.
- Zero automatic redirect following (cross-host 3xx redirects blocked as 502 so injected headers
  can never leak across hosts).
- Sliding-window per-(principal, route) rate limiting (`rate_limit_per_min` -> 429).
- Response-body, response-header, and error-message secret redaction (`[REDACTED]`).
- Transactional audit trail written to `credential_uses` (Schema v0008) with zero secret values.
"""
from __future__ import annotations

import collections
import http.client
import ipaddress
import json
import os
import posixpath
import re
import socket
import ssl
import stat
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from . import executors
from .storage import utc_now, write_transaction

_ROUTE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_VALID_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
    "authorization", "accept-encoding",
})
_RESP_STRIP_HEADERS = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length",
    "authorization",
})
_AUTH_PREFIXES = ("bearer ", "token ", "basic ", "apikey ", "api-key ", "key ")
_MAX_REQ_BYTES = 2 * 1024 * 1024
_MAX_RESP_BYTES = 10 * 1024 * 1024


@dataclass(frozen=True)
class ProxyRoute:
    name: str
    upstream_base_url: str
    scheme: str
    host: str
    port: int
    base_path: str
    allowed_methods: frozenset[str]
    allowed_path_prefixes: tuple[str, ...]
    inject_headers: dict[str, str]
    rate_limit_per_min: int = 60
    timeout_seconds: int = 30
    allow_private_upstream: bool = False
    allowed_workspaces: frozenset[str] | None = None
    allowed_principals: frozenset[str] | None = None

    def secret_tokens(self) -> tuple[str, ...]:
        """Collect all sensitive substrings from inject_headers (longest first) for redaction."""
        tokens: set[str] = set()
        for val in self.inject_headers.values():
            s = str(val or "").strip()
            if len(s) >= 6:
                tokens.add(s)
            low = s.lower()
            for pref in _AUTH_PREFIXES:
                if low.startswith(pref):
                    bare = s[len(pref):].strip()
                    if len(bare) >= 6:
                        tokens.add(bare)
        return tuple(sorted(tokens, key=len, reverse=True))


@dataclass(frozen=True)
class ProxyConfig:
    routes: dict[str, ProxyRoute]

    def all_secret_tokens(self) -> tuple[str, ...]:
        tokens: set[str] = set()
        for r in self.routes.values():
            tokens.update(r.secret_tokens())
        return tuple(sorted(tokens, key=len, reverse=True))


def _normalize_prefix(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or not s.startswith("/") or "\x00" in s or "\\" in s or ".." in s:
        raise ValueError(f"invalid allowed_path_prefix: {raw!r}")
    trailing = s.endswith("/") and len(s) > 1
    norm = posixpath.normpath(s)
    if not norm.startswith("/"):
        norm = "/" + norm
    if trailing and not norm.endswith("/"):
        norm += "/"
    return norm


def parse_proxy_config(raw: dict[str, Any]) -> ProxyConfig:
    if not isinstance(raw, dict):
        raise ValueError("cred-proxy config must be a JSON object")
    raw_routes = raw.get("routes")
    if not isinstance(raw_routes, dict):
        raise ValueError("cred-proxy config must contain a 'routes' object")
    routes: dict[str, ProxyRoute] = {}
    for name, spec in raw_routes.items():
        rname = str(name or "").strip()
        if not _ROUTE_NAME_RE.fullmatch(rname):
            raise ValueError(f"invalid route name: {name!r}")
        if not isinstance(spec, dict):
            raise ValueError(f"route {rname!r} must be an object")
        base_url = str(spec.get("upstream_base_url") or "").strip().rstrip("/")
        parsed = urllib.parse.urlsplit(base_url)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError(f"route {rname!r} upstream_base_url must be http(s)://host[:port][/base]")
        port = parsed.port or (443 if scheme == "https" else 80)
        base_path = parsed.path.rstrip("/") if parsed.path and parsed.path != "/" else ""

        raw_methods = spec.get("allowed_methods")
        if not isinstance(raw_methods, list) or not raw_methods:
            raise ValueError(f"route {rname!r} requires a non-empty allowed_methods list")
        methods = frozenset(str(m).strip().upper() for m in raw_methods if str(m).strip())
        bad_m = methods - _VALID_METHODS
        if not methods or bad_m:
            raise ValueError(f"route {rname!r} has invalid HTTP methods: {sorted(bad_m)}")

        raw_prefixes = spec.get("allowed_path_prefixes")
        if not isinstance(raw_prefixes, list) or not raw_prefixes:
            raise ValueError(f"route {rname!r} requires a non-empty allowed_path_prefixes list")
        prefixes = tuple(_normalize_prefix(p) for p in raw_prefixes)

        raw_hdrs = spec.get("inject_headers") or {}
        if not isinstance(raw_hdrs, dict):
            raise ValueError(f"route {rname!r} inject_headers must be an object")
        inject_headers: dict[str, str] = {}
        for hk, hv in raw_hdrs.items():
            k = str(hk or "").strip()
            v = str(hv if hv is not None else "")
            if not k or any(ch in k for ch in "\r\n:") or any(ch in v for ch in "\r\n"):
                raise ValueError(f"route {rname!r} has invalid inject header {hk!r}")
            inject_headers[k] = v

        rate = spec.get("rate_limit_per_min", 60)
        if isinstance(rate, bool) or not isinstance(rate, int) or not (1 <= rate <= 6000):
            raise ValueError(f"route {rname!r} rate_limit_per_min must be int 1..6000")

        timeout_s = spec.get("timeout_seconds", 30)
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or not (1 <= timeout_s <= 300):
            raise ValueError(f"route {rname!r} timeout_seconds must be int 1..300")

        def _parse_optional_acl(field_name: str) -> frozenset[str] | None:
            raw_acl = spec.get(field_name)
            if raw_acl is None:
                return None
            if not isinstance(raw_acl, list):
                raise ValueError(f"route {rname!r} {field_name} must be a list of strings")
            vals: set[str] = set()
            for item in raw_acl:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError(f"route {rname!r} {field_name} contains invalid entry {item!r}")
                vals.add(item.strip())
            return frozenset(vals)

        allowed_workspaces = _parse_optional_acl("allowed_workspaces")
        allowed_principals = _parse_optional_acl("allowed_principals")

        routes[rname] = ProxyRoute(
            name=rname,
            upstream_base_url=base_url,
            scheme=scheme,
            host=parsed.hostname,
            port=port,
            base_path=base_path,
            allowed_methods=methods,
            allowed_path_prefixes=prefixes,
            inject_headers=inject_headers,
            rate_limit_per_min=rate,
            timeout_seconds=timeout_s,
            allow_private_upstream=bool(spec.get("allow_private_upstream", False)),
            allowed_workspaces=allowed_workspaces,
            allowed_principals=allowed_principals,
        )
    return ProxyConfig(routes=routes)


def load_proxy_config(path: str | Path, *, enforce_permissions: bool = True) -> ProxyConfig:
    """Load cred-proxy config JSON; on POSIX enforces owner-only permissions (0600/0400)."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"cred-proxy config not found: {p}")
    if enforce_permissions and os.name != "nt":
        mode = stat.S_IMODE(p.stat().st_mode)
        if mode & 0o077:
            raise PermissionError(
                f"cred-proxy config {p} has overly permissive mode {oct(mode)}; chmod 600 required"
            )
    raw = json.loads(p.read_text(encoding="utf-8"))
    return parse_proxy_config(raw)


def redact_text(text: str, secrets: tuple[str, ...]) -> str:
    out = text
    for tok in secrets:
        if tok and tok in out:
            out = out.replace(tok, "[REDACTED]")
    return out


def redact_bytes(data: bytes, secrets: tuple[str, ...]) -> bytes:
    if not data or not secrets:
        return data
    out = data
    for tok in secrets:
        tb = tok.encode("utf-8", errors="ignore")
        if tb and tb in out:
            out = out.replace(tb, b"[REDACTED]")
    return out


def _normalize_request_path(raw_path: str) -> str | None:
    """Validate and normalize an upstream path; returns None on traversal or injection attempts."""
    if not raw_path:
        return "/"
    if "\x00" in raw_path or "\\" in raw_path or "\r" in raw_path or "\n" in raw_path:
        return None
    unquoted = urllib.parse.unquote(raw_path)
    if "\x00" in unquoted or "\\" in unquoted or "\r" in unquoted or "\n" in unquoted:
        return None
    low_raw = raw_path.lower()
    if ".." in unquoted.split("/") or "%2e%2e" in low_raw or "//" in raw_path:
        return None
    if not raw_path.startswith("/"):
        return None
    trailing = raw_path.endswith("/") and len(raw_path) > 1
    norm = posixpath.normpath(raw_path)
    if not norm.startswith("/"):
        return None
    if trailing and not norm.endswith("/"):
        norm += "/"
    return norm


def _path_allowed(norm_path: str, prefixes: tuple[str, ...]) -> bool:
    for pref in prefixes:
        if pref == "/":
            return True
        if pref.endswith("/"):
            if norm_path == pref.rstrip("/") or norm_path.startswith(pref):
                return True
        else:
            if norm_path == pref or norm_path.startswith(pref + "/"):
                return True
    return False


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        clean = str(ip_str or "").split("%", 1)[0].strip()
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(not ip.is_global or ip.is_multicast)


def _assert_safe_upstream(route: ProxyRoute) -> str | None:
    """Block SSRF to non-global IPs (including 100.64.0.0/10 CGNAT/Tailscale) and return a pinned IP."""
    if route.allow_private_upstream:
        return None
    try:
        infos = socket.getaddrinfo(route.host, route.port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"upstream DNS resolution failed for {route.host}") from exc
    if not infos:
        raise ValueError(f"no addresses resolved for {route.host}")
    pinned_ip: str | None = None
    for info in infos:
        ip_str = info[4][0]
        if _is_disallowed_ip(ip_str):
            raise PermissionError(f"upstream host {route.host} resolves to disallowed non-public IP")
        if pinned_ip is None:
            pinned_ip = ip_str
    return pinned_ip


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection pinned to an already-validated IP literal to prevent DNS rebinding TOCTOU."""

    def __init__(self, host: str, port: int, *, pinned_ip: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self._tunnel()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to an already-validated IP while preserving TLS SNI & hostname check."""

    def __init__(
        self, host: str, port: int, *, pinned_ip: str, timeout: float, context: ssl.SSLContext
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self.sock = raw_sock
            self._tunnel()
            server_hostname = self._tunnel_host
        else:
            server_hostname = self.host
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)


class _SlidingWindowLimiter:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], collections.deque[float]] = {}

    def check_and_record(self, key: tuple[str, str], limit_per_min: int) -> tuple[bool, int]:
        now = self._clock()
        cutoff = now - 60.0
        with self._lock:
            dq = self._buckets.setdefault(key, collections.deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= limit_per_min:
                retry_after = max(1, int(60.0 - (now - dq[0])) + 1)
                return False, retry_after
            dq.append(now)
            return True, 0


class CredProxyApp:
    """Pure-stdlib credential-injecting reverse proxy core (testable directly or via HTTP server)."""

    def __init__(
        self,
        database: str | Path,
        config: ProxyConfig,
        *,
        clock: Callable[[], str] = utc_now,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db = str(database)
        self.config = config
        self.clock = clock
        self.limiter = _SlidingWindowLimiter(clock=monotonic_clock)

    def _record_audit(
        self,
        *,
        workspace_id: str,
        principal_id: str,
        route_name: str,
        host: str,
        method: str,
        path: str,
        status_code: int,
        task_id: str | None,
    ) -> str:
        use_id = f"cru-{uuid.uuid4().hex}"
        now = self.clock()
        clean_task = (task_id or "").strip()[:120] or None
        meta = json.dumps(
            {
                "principal_id": principal_id,
                "route_name": route_name,
                "method": method,
                "path": path[:200],
                "status_code": status_code,
                "task_id": clean_task,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        field_val = f"{method} {path} ({status_code})"[:300]
        with write_transaction(self.db) as conn:
            conn.execute(
                """INSERT INTO credential_uses(
                     id, workspace_id, item_ref, item_kind, item_tail, item_owner,
                     host, field, approval_ref, session_ref, recorded_by, used_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    use_id,
                    workspace_id,
                    f"cred-proxy:{route_name}",
                    "secret",
                    None,
                    principal_id,
                    host[:300],
                    field_val,
                    clean_task,
                    meta,
                    f"cred-proxy:{principal_id}",
                    now,
                ),
            )
        return use_id

    def dispatch(
        self,
        *,
        method: str,
        raw_target: str,
        headers: dict[str, str],
        body: bytes = b"",
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        """Handle one proxy request and return `(status_code, response_headers, response_body_bytes)`."""
        parsed = urllib.parse.urlsplit(raw_target)
        path = parsed.path or "/"
        query = parsed.query

        if method.upper() == "GET" and path == "/healthz":
            return 200, [("Content-Type", "application/json; charset=utf-8")], b'{"ok":true}'

        if not path.startswith("/proxy/"):
            return 404, [("Content-Type", "application/json; charset=utf-8")], b'{"code":"NOT_FOUND"}'

        hdr_ci = {k.lower(): v for k, v in headers.items()}
        auth = hdr_ci.get("authorization")
        actor = executors.resolve(self.db, auth)
        if actor is None:
            return 401, [("Content-Type", "application/json; charset=utf-8")], b'{"code":"UNAUTHORIZED"}'

        rest = path[len("/proxy/"):]
        route_name, sep, sub_path = rest.partition("/")
        route = self.config.routes.get(route_name)
        if route is None:
            return (
                403,
                [("Content-Type", "application/json; charset=utf-8")],
                json.dumps({"code": "FORBIDDEN", "message": "route not registered"}).encode("utf-8"),
            )

        if route.allowed_workspaces is not None and actor.workspace_id not in route.allowed_workspaces:
            return (
                403,
                [("Content-Type", "application/json; charset=utf-8")],
                json.dumps({"code": "FORBIDDEN", "message": "workspace not allowed for route"}).encode("utf-8"),
            )
        if route.allowed_principals is not None and actor.principal_id not in route.allowed_principals:
            return (
                403,
                [("Content-Type", "application/json; charset=utf-8")],
                json.dumps({"code": "FORBIDDEN", "message": "principal not allowed for route"}).encode("utf-8"),
            )

        up_method = method.upper()
        if up_method not in route.allowed_methods:
            return (
                403,
                [("Content-Type", "application/json; charset=utf-8")],
                json.dumps({"code": "FORBIDDEN", "message": "method not allowed"}).encode("utf-8"),
            )

        raw_upstream_path = ("/" + sub_path) if sep else "/"
        norm_path = _normalize_request_path(raw_upstream_path)
        if norm_path is None or not _path_allowed(norm_path, route.allowed_path_prefixes):
            return (
                403,
                [("Content-Type", "application/json; charset=utf-8")],
                json.dumps({"code": "FORBIDDEN", "message": "path not allowed"}).encode("utf-8"),
            )

        allowed_rl, retry_after = self.limiter.check_and_record(
            (actor.principal_id, route.name), route.rate_limit_per_min
        )
        if not allowed_rl:
            return (
                429,
                [
                    ("Content-Type", "application/json; charset=utf-8"),
                    ("Retry-After", str(retry_after)),
                ],
                json.dumps({"code": "RATE_LIMITED", "retry_after_seconds": retry_after}).encode("utf-8"),
            )

        task_id = hdr_ci.get("x-workbench-task-id")
        secrets = route.secret_tokens()

        try:
            pinned_ip = _assert_safe_upstream(route)
        except PermissionError as exc:
            self._record_audit(
                workspace_id=actor.workspace_id, principal_id=actor.principal_id,
                route_name=route.name, host=route.host, method=up_method,
                path=norm_path, status_code=403, task_id=task_id,
            )
            msg = redact_text(str(exc), secrets)
            return (
                403,
                [("Content-Type", "application/json; charset=utf-8")],
                json.dumps({"code": "SSRF_BLOCKED", "message": msg}).encode("utf-8"),
            )
        except ValueError as exc:
            self._record_audit(
                workspace_id=actor.workspace_id, principal_id=actor.principal_id,
                route_name=route.name, host=route.host, method=up_method,
                path=norm_path, status_code=502, task_id=task_id,
            )
            msg = redact_text(str(exc), secrets)
            return (
                502,
                [("Content-Type", "application/json; charset=utf-8")],
                json.dumps({"code": "UPSTREAM_ERROR", "message": msg}).encode("utf-8"),
            )

        # Build sanitized outbound headers: strip incoming executor auth, hop-by-hop, Connection-nominated
        # headers, and caller Accept-Encoding (force identity so secret redaction always sees plaintext).
        conn_nominated: set[str] = set()
        for k, v in headers.items():
            if k.lower() == "connection":
                for tok in str(v or "").split(","):
                    t = tok.strip().lower()
                    if t:
                        conn_nominated.add(t)

        out_headers: dict[str, str] = {}
        for k, v in headers.items():
            kl = k.lower()
            if kl in _HOP_BY_HOP or kl in conn_nominated or kl.startswith("x-workbench-"):
                continue
            out_headers[k] = v
        out_headers["Accept-Encoding"] = "identity"
        # Route-configured inject_headers overwrite any conflicting caller headers (case-insensitively)
        inject_lower = {k.lower() for k in route.inject_headers}
        out_headers = {k: v for k, v in out_headers.items() if k.lower() not in inject_lower}
        out_headers.update(route.inject_headers)
        if "accept-encoding" not in inject_lower:
            out_headers["Accept-Encoding"] = "identity"

        full_upstream_path = (route.base_path + norm_path) if route.base_path else norm_path
        if query:
            full_upstream_path = f"{full_upstream_path}?{query}"

        conn: http.client.HTTPConnection | None = None
        try:
            if route.scheme == "https":
                ctx = ssl.create_default_context()
                if pinned_ip is not None:
                    conn = _PinnedHTTPSConnection(
                        route.host, route.port, pinned_ip=pinned_ip, timeout=route.timeout_seconds, context=ctx
                    )
                else:
                    conn = http.client.HTTPSConnection(route.host, route.port, timeout=route.timeout_seconds, context=ctx)
            else:
                if pinned_ip is not None:
                    conn = _PinnedHTTPConnection(
                        route.host, route.port, pinned_ip=pinned_ip, timeout=route.timeout_seconds
                    )
                else:
                    conn = http.client.HTTPConnection(route.host, route.port, timeout=route.timeout_seconds)
            conn.request(up_method, full_upstream_path, body=(body if body else None), headers=out_headers)
            resp = conn.getresponse()
            status_code = resp.status
            raw_resp_headers = resp.getheaders()
            raw_resp_body = resp.read(_MAX_RESP_BYTES + 1)
        except (OSError, http.client.HTTPException) as exc:
            self._record_audit(
                workspace_id=actor.workspace_id, principal_id=actor.principal_id,
                route_name=route.name, host=route.host, method=up_method,
                path=norm_path, status_code=502, task_id=task_id,
            )
            safe_err = redact_text(f"upstream request failed: {exc}", secrets)
            return (
                502,
                [("Content-Type", "application/json; charset=utf-8")],
                json.dumps({"code": "UPSTREAM_ERROR", "message": safe_err}).encode("utf-8"),
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass

        # Never follow redirects automatically; explicitly block cross-host 3xx Location redirects
        if status_code in (301, 302, 303, 307, 308):
            loc = next((v for k, v in raw_resp_headers if k.lower() == "location"), "")
            if loc:
                loc_parsed = urllib.parse.urlsplit(loc)
                if loc_parsed.hostname and (
                    loc_parsed.hostname.lower() != route.host.lower()
                    or (loc_parsed.scheme and loc_parsed.scheme.lower() != route.scheme)
                    or ((loc_parsed.port or (443 if loc_parsed.scheme == "https" else 80)) != route.port)
                ):
                    self._record_audit(
                        workspace_id=actor.workspace_id, principal_id=actor.principal_id,
                        route_name=route.name, host=route.host, method=up_method,
                        path=norm_path, status_code=502, task_id=task_id,
                    )
                    return (
                        502,
                        [("Content-Type", "application/json; charset=utf-8")],
                        json.dumps({"code": "REDIRECT_BLOCKED", "message": "cross-host redirect blocked"}).encode("utf-8"),
                    )

        if len(raw_resp_body) > _MAX_RESP_BYTES:
            raw_resp_body = raw_resp_body[:_MAX_RESP_BYTES]

        clean_body = redact_bytes(raw_resp_body, secrets)
        resp_conn_nominated: set[str] = set()
        for k, v in raw_resp_headers:
            if k.lower() == "connection":
                for tok in str(v or "").split(","):
                    t = tok.strip().lower()
                    if t:
                        resp_conn_nominated.add(t)
        clean_headers: list[tuple[str, str]] = []
        for k, v in raw_resp_headers:
            kl = k.lower()
            if kl in _RESP_STRIP_HEADERS or kl in resp_conn_nominated:
                continue
            clean_headers.append((k, redact_text(v, secrets)))

        self._record_audit(
            workspace_id=actor.workspace_id,
            principal_id=actor.principal_id,
            route_name=route.name,
            host=route.host,
            method=up_method,
            path=norm_path,
            status_code=status_code,
            task_id=task_id,
        )
        return status_code, clean_headers, clean_body


def make_cred_proxy_handler(app: CredProxyApp):
    class ProxyHandler(BaseHTTPRequestHandler):
        server_version = "WorkBench-CredProxy/1"

        def log_message(self, fmt, *args):
            # Never log request lines, headers, or tokens
            pass

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > _MAX_REQ_BYTES:
                data = b'{"code":"TOO_LARGE"}'
                self.send_response(413)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            body = self.rfile.read(length) if length > 0 else b""
            hdrs = {k: v for k, v in self.headers.items()}
            status, resp_headers, resp_body = app.dispatch(
                method=self.command,
                raw_target=self.path,
                headers=hdrs,
                body=body,
            )
            self.send_response(status)
            has_cache = False
            for k, v in resp_headers:
                if k.lower() == "cache-control":
                    has_cache = True
                self.send_header(k, v)
            if not has_cache:
                self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(resp_body)

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_PATCH = _handle
        do_DELETE = _handle
        do_HEAD = _handle
        do_OPTIONS = _handle

    return ProxyHandler


def parse_bind_address(bind: str) -> tuple[str, int]:
    raw = (bind or "127.0.0.1:8795").strip()
    if raw.startswith("["):
        host, sep, port_str = raw[1:].partition("]:")
        if not sep:
            raise ValueError(f"invalid bind address: {bind!r}")
    else:
        host, sep, port_str = raw.rpartition(":")
        if not sep:
            raise ValueError(f"invalid bind address: {bind!r}; expected host:port")
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError(f"port out of range: {port}")
    return host or "127.0.0.1", port


def start_cred_proxy_server(
    app: CredProxyApp,
    *,
    host: str = "127.0.0.1",
    port: int = 8795,
) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_cred_proxy_handler(app))


def serve_cred_proxy(
    database: str | Path,
    config_path: str | Path,
    *,
    bind: str = "127.0.0.1:8795",
    enforce_permissions: bool = True,
) -> None:
    cfg = load_proxy_config(config_path, enforce_permissions=enforce_permissions)
    host, port = parse_bind_address(bind)
    app = CredProxyApp(database, cfg)
    server = start_cred_proxy_server(app, host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
