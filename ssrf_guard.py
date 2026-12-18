"""Block requests to internal addresses.

agentlens fetches any URL it is handed and runs with `network_mode: host`, so
before this it could be pointed at anything reachable from the docker host:
Postgres on :5433, the veepass API, a router admin page. It would return the
body. It validated only the URL scheme.

That matters more than it would for a normal service, because two of its
callers are LLM agent tools (llama_rider's `agentlens` tool and vcode's
`web_fetch`). A prompt injection in any page an agent reads can name a
follow-up URL, so "who can call agentlens" is not the same question as "what
URLs can reach it".

Requiring authentication would not fix that: the agents are legitimate callers
and would hold valid credentials. Restricting the *destination* is the fix.

Empirically safe: over the 7 days before this was written agentlens parsed 244
distinct hosts and **zero** private addresses.

Careful with split-horizon DNS. VP's own hostnames resolve to private IPs
(`agentlens.casavp.com`, `llm-api.casarp.us`, `finance.casavp.com` -> 10.x), so
a blanket private-range block would refuse them. `AGENTLENS_ALLOW_HOSTS` exists
for exactly that: a comma-separated hostname allowlist. A listed host skips the
address check only when it is the host the caller asked for; reached through a
redirect or as a subresource of another site's page, it is judged like any
other name.

What this module enforces, and where:

* `_addr_is_forbidden`: the address rule (private, loopback, link-local,
  CGNAT, benchmark, documentation, multicast, reserved; IPv4-mapped IPv6 judged
  by its v4 address; NAT64, 6to4 and Teredo refused outright).
* `vet_url`: one URL -> the vetted addresses to connect to. The ONLY place a
  name is resolved for a fetch.
* `guarded_get` / `guarded_get_sync`: GET with redirects followed by hand (at
  most `MAX_REDIRECTS`), every hop vetted before it is requested.
* `PinnedAsyncTransport` / `PinnedSyncTransport`: an httpx transport whose
  sockets go only to the addresses `vet_url` returned for the current request
  (a context variable). The URL, Host header and TLS server name keep the
  hostname; only the TCP destination is pinned, so a name cannot answer one
  address to the check and another to the fetch (DNS rebinding). A connection
  with no pin is refused, so a code path that forgets the guard fails closed.
* `HostVerdicts` and `BrowserProxy`: the same rule for headless Chromium. A
  page.route handler alone is not enough: Playwright does not call it for the
  target of a server-side redirect (checked against Playwright 1.61), so every
  browser request also goes through a local proxy that vets and pins it.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import ipaddress
import logging
import os
import secrets
import socket
import threading
from typing import Callable, Dict, List, Optional, Tuple

import httpcore
import httpx

logger = logging.getLogger("agentlens.ssrf")

# Hostnames permitted to resolve to private addresses. Comma-separated.
ALLOW_HOSTS = {
    h.strip().lower().rstrip(".")
    for h in os.environ.get("AGENTLENS_ALLOW_HOSTS", "").split(",")
    if h.strip()
}

MAX_REDIRECTS = 5
ALLOWED_SCHEMES = ("http", "https")


class BlockedTarget(Exception):
    """The URL resolves somewhere we refuse to fetch."""


class RedirectRefused(BlockedTarget):
    """A redirect chain was too long or pointed at something unusable."""


# --- the address rule ------------------------------------------------------------

# Explicit, so the rule does not drift with the Python version's idea of
# is_private / is_global (3.13 changed both).
_FORBIDDEN_V4 = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8",          # "this network"
    "10.0.0.0/8",
    "100.64.0.0/10",      # carrier-grade NAT: Twingate, Tailscale
    "127.0.0.0/8",
    "169.254.0.0/16",     # link-local, cloud metadata
    "172.16.0.0/12",
    "192.0.0.0/24",       # IETF protocol assignments
    "192.0.2.0/24",       # TEST-NET-1
    "192.88.99.0/24",     # 6to4 relay anycast
    "192.168.0.0/16",
    "198.18.0.0/15",      # benchmarking
    "198.51.100.0/24",    # TEST-NET-2
    "203.0.113.0/24",     # TEST-NET-3
    "224.0.0.0/4",        # multicast
    "240.0.0.0/4",        # reserved, incl. 255.255.255.255
)]
_FORBIDDEN_V6 = [ipaddress.ip_network(n) for n in (
    "::/96",              # unspecified, loopback, IPv4-compatible (deprecated)
    "64:ff9b::/96",       # NAT64: no NAT64 here; refused whatever it embeds
    "64:ff9b:1::/48",     # local-use NAT64
    "100::/64",           # discard-only
    "2001::/32",          # Teredo: refused whatever it embeds
    "2001:db8::/32",      # documentation
    "2002::/16",          # 6to4: refused whatever it embeds
    "fc00::/7",           # unique local
    "fe80::/10",          # link-local
    "fec0::/10",          # site-local (deprecated)
    "ff00::/8",           # multicast
)]


def _addr_is_forbidden(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip).split("%", 1)[0])
    except ValueError:
        # Unparseable: refuse rather than guess.
        return True
    if addr.version == 6 and addr.ipv4_mapped is not None:
        # ::ffff:10.0.0.1 and its hex spelling ::ffff:a00:1 reach 10.0.0.1.
        addr = addr.ipv4_mapped
    nets = _FORBIDDEN_V4 if addr.version == 4 else _FORBIDDEN_V6
    if any(addr in n for n in nets):
        return True
    # Belt and braces for anything the lists above miss.
    return (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    )


# --- resolving and vetting a URL ---------------------------------------------------

def _norm_host(host: str) -> str:
    return (host or "").lower().rstrip(".")


def _resolve(host: str) -> List[str]:
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as exc:
        raise BlockedTarget(f"could not resolve {host}") from exc
    ips: List[str] = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise BlockedTarget(f"could not resolve {host}")
    return ips


def _parse(url) -> httpx.URL:
    try:
        return url if isinstance(url, httpx.URL) else httpx.URL(str(url))
    except (httpx.InvalidURL, TypeError, ValueError) as exc:
        raise BlockedTarget(f"unparseable URL: {exc}") from exc


def connect_host(url: httpx.URL) -> str:
    """The host string httpcore hands to connect_tcp for this URL."""
    return url.raw_host.decode("ascii")


def vet_url(url, *, allow_listed: bool = True,
            resolve: Callable[[str], List[str]] = None) -> List[str]:
    """Return the addresses `url` may be fetched from, or raise BlockedTarget.

    Resolves the hostname rather than pattern-matching the string: `10.0.0.1`,
    `0x0a000001`, a hostname with an A record pointing inside, and a DNS name
    that returns both a public and a private address are all the same attack,
    and only resolution catches them all. Every returned address must be
    acceptable: one internal answer is enough to refuse.

    `allow_listed`: whether AGENTLENS_ALLOW_HOSTS may exempt this host. Callers
    pass False for any host other than the one originally asked for.

    The URL is parsed with httpx's parser, the same one the fetch uses, so the
    guard and the client cannot disagree about which host a URL names.
    """
    u = _parse(url)
    if u.scheme not in ALLOWED_SCHEMES:
        raise BlockedTarget(f"refusing URL scheme {u.scheme or '(none)'!r}")
    host = connect_host(u)
    if not host:
        raise BlockedTarget("URL has no host")

    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        literal = True
    except ValueError:
        literal = False

    if allow_listed and _norm_host(host) in ALLOW_HOSTS:
        return [host] if literal else (resolve or _resolve)(host)

    if literal:
        if _addr_is_forbidden(host):
            raise BlockedTarget(f"refusing to fetch internal address {host}")
        return [host]

    ips = (resolve or _resolve)(host)
    for ip in ips:
        if _addr_is_forbidden(ip):
            raise BlockedTarget(f"{host} resolves to internal address {ip}")
    return ips


def check_url(url: str) -> Dict[str, List[str]]:
    """Raise BlockedTarget if `url` points at an internal address. Otherwise
    return {host: vetted addresses}; pass it on as `vetted=` to guarded_get or
    HostVerdicts so the fetch connects to these addresses instead of resolving
    the name a second time."""
    u = _parse(url)
    return {connect_host(u): vet_url(u)}


# --- pinning: sockets go only to vetted addresses ------------------------------------

# host (as httpcore passes it to connect_tcp) -> vetted addresses, for the
# request being sent in this task/thread.
_PINS: contextvars.ContextVar[Dict[str, List[str]]] = contextvars.ContextVar("agentlens_pins", default={})


def _pinned(host: str) -> List[str]:
    ips = _PINS.get().get(host)
    if not ips:
        raise httpcore.ConnectError(f"agentlens: refusing a connection to {host} that the SSRF guard did not vet")
    return ips


class AsyncPinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, inner: Optional[httpcore.AsyncNetworkBackend] = None):
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        last: Optional[Exception] = None
        for ip in _pinned(host):
            try:
                return await self._inner.connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                                     socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise last  # type: ignore[misc]

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("agentlens: unix sockets are not fetched")

    async def sleep(self, seconds):
        await self._inner.sleep(seconds)


class SyncPinnedBackend(httpcore.NetworkBackend):
    def __init__(self, inner: Optional[httpcore.NetworkBackend] = None):
        self._inner = inner or httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        last: Optional[Exception] = None
        for ip in _pinned(host):
            try:
                return self._inner.connect_tcp(ip, port, timeout=timeout, local_address=local_address,
                                               socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise last  # type: ignore[misc]

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise httpcore.ConnectError("agentlens: unix sockets are not fetched")

    def sleep(self, seconds):
        self._inner.sleep(seconds)


_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=5.0)


class PinnedAsyncTransport(httpx.AsyncHTTPTransport):
    """httpx's transport with the connection pool rebuilt on a pinned network
    backend. httpx 0.27 has no public hook for the backend, so `_pool` is
    replaced after construction; tests/test_ssrf.py fails if that stops working
    (test_pinned_client_refuses_an_unvetted_connection)."""

    def __init__(self, verify=True, network_backend: Optional[httpcore.AsyncNetworkBackend] = None):
        super().__init__(verify=verify, trust_env=False, limits=_LIMITS)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=verify, trust_env=False),
            max_connections=_LIMITS.max_connections,
            max_keepalive_connections=_LIMITS.max_keepalive_connections,
            keepalive_expiry=_LIMITS.keepalive_expiry,
            http1=True, http2=False,
            network_backend=AsyncPinnedBackend(network_backend),
        )


class PinnedSyncTransport(httpx.HTTPTransport):
    def __init__(self, verify=True, network_backend: Optional[httpcore.NetworkBackend] = None):
        super().__init__(verify=verify, trust_env=False, limits=_LIMITS)
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=verify, trust_env=False),
            max_connections=_LIMITS.max_connections,
            max_keepalive_connections=_LIMITS.max_keepalive_connections,
            keepalive_expiry=_LIMITS.keepalive_expiry,
            http1=True, http2=False,
            network_backend=SyncPinnedBackend(network_backend),
        )


def make_async_client(**kwargs) -> httpx.AsyncClient:
    """The only kind of async client that should fetch a caller's URL.
    Redirects off (guarded_get follows them), proxies from the environment
    ignored (a proxy would do its own resolving)."""
    verify = kwargs.pop("verify", True)
    return httpx.AsyncClient(transport=PinnedAsyncTransport(verify=verify), follow_redirects=False,
                             trust_env=False, **kwargs)


def make_sync_client(**kwargs) -> httpx.Client:
    verify = kwargs.pop("verify", True)
    return httpx.Client(transport=PinnedSyncTransport(verify=verify), follow_redirects=False,
                        trust_env=False, **kwargs)


# --- GET with redirects followed by hand ----------------------------------------------

def _redirect_target(resp: httpx.Response) -> httpx.URL:
    location = resp.headers.get("location", "")
    try:
        nxt = resp.url.join(location)
    except (httpx.InvalidURL, ValueError) as exc:
        raise RedirectRefused(f"unusable redirect Location {location[:200]!r}") from exc
    if nxt.scheme not in ALLOWED_SCHEMES:
        raise RedirectRefused(f"refusing redirect to URL scheme {nxt.scheme or '(none)'!r}")
    return nxt


def _hop(origin_host: str, url: httpx.URL, resolve=None) -> List[str]:
    return vet_url(url, allow_listed=(_norm_host(connect_host(url)) == origin_host), resolve=resolve)


async def guarded_get(client: httpx.AsyncClient, url, *, max_redirects: int = MAX_REDIRECTS,
                      trailing_slash_only: bool = False,
                      vetted: Optional[Dict[str, List[str]]] = None, **kwargs) -> httpx.Response:
    """GET `url`, following at most `max_redirects` redirects, each hop vetted
    and pinned before it is requested. Raises BlockedTarget on a refusal.

    `vetted`: check_url's answer for this URL. Used only for the original
    host (the only host it can have vetted), so that host is resolved once.
    """
    current = _parse(url)
    origin_host = _norm_host(connect_host(current))
    for hop in range(max_redirects + 1):
        host = connect_host(current)
        if vetted and _norm_host(host) == origin_host and vetted.get(host):
            ips = vetted[host]
        else:
            ips = await asyncio.to_thread(_hop, origin_host, current)
        token = _PINS.set({connect_host(current): ips})
        try:
            resp = await client.get(current, follow_redirects=False, **kwargs)
        finally:
            _PINS.reset(token)
        if not resp.has_redirect_location:
            return resp
        if hop == max_redirects:
            raise RedirectRefused(f"more than {max_redirects} redirects")
        target = _redirect_target(resp)
        if trailing_slash_only and (current.query or current.path.endswith("/") or
                                    str(target) != str(current) + "/"):
            raise RedirectRefused("Only a canonical trailing slash may follow an HTML refresh")
        current = target
    raise AssertionError("unreachable")


def guarded_get_sync(client: httpx.Client, url, *, max_redirects: int = MAX_REDIRECTS,
                     **kwargs) -> httpx.Response:
    current = _parse(url)
    origin_host = _norm_host(connect_host(current))
    for hop in range(max_redirects + 1):
        ips = _hop(origin_host, current)
        token = _PINS.set({connect_host(current): ips})
        try:
            resp = client.get(current, follow_redirects=False, **kwargs)
        finally:
            _PINS.reset(token)
        if not resp.has_redirect_location:
            return resp
        if hop == max_redirects:
            raise RedirectRefused(f"more than {max_redirects} redirects")
        current = _redirect_target(resp)
    raise AssertionError("unreachable")


# --- the browser path ------------------------------------------------------------------

_NO_NETWORK_SCHEMES = ("data", "blob", "about")


class HostVerdicts:
    """Per-page verdicts: host -> vetted addresses or a refusal, resolved once
    for the life of the page. One lookup per host, and every later connection
    to that host goes to the same addresses (no rebinding within the page).

    `page_host` is the host the caller asked for; only it may use the allow-list.
    """

    def __init__(self, page_host: str, resolve: Callable[[str], List[str]] = None,
                 vetted: Optional[Dict[str, List[str]]] = None):
        self.page_host = _norm_host(page_host)
        self._resolve = resolve
        self._by_host: Dict[str, Tuple[Optional[List[str]], Optional[str]]] = {}
        for host, ips in (vetted or {}).items():
            if _norm_host(host) == self.page_host and ips:
                self._by_host[self.page_host] = (list(ips), None)
        self.refused: List[str] = []
        # The route handler resolves in worker threads; one lock keeps it to
        # one lookup per host.
        self._lock = threading.Lock()

    def _verdict(self, url: httpx.URL) -> Tuple[Optional[List[str]], Optional[str]]:
        host = _norm_host(connect_host(url))
        with self._lock:
            return self._verdict_locked(host, url)

    def _verdict_locked(self, host: str, url: httpx.URL) -> Tuple[Optional[List[str]], Optional[str]]:
        if host not in self._by_host:
            try:
                as_http = url.copy_with(scheme={"ws": "http", "wss": "https"}.get(url.scheme, url.scheme))
                ips = vet_url(as_http, allow_listed=(host == self.page_host), resolve=self._resolve)
                self._by_host[host] = (ips, None)
            except BlockedTarget as exc:
                self._by_host[host] = (None, str(exc))
        return self._by_host[host]

    def knows(self, url: str) -> bool:
        try:
            return _norm_host(connect_host(_parse(url))) in self._by_host
        except BlockedTarget:
            return True

    def refusal(self, url: str) -> Optional[str]:
        """Why the browser must not request `url`, or None."""
        scheme = str(url).split(":", 1)[0].lower()
        if scheme in _NO_NETWORK_SCHEMES:
            return None
        try:
            u = _parse(url)
        except BlockedTarget as exc:
            reason = str(exc)
        else:
            if u.scheme not in ("http", "https", "ws", "wss"):
                reason = f"refusing URL scheme {u.scheme!r}"
            else:
                reason = self._verdict(u)[1]
        if reason:
            self.refused.append(f"{url}: {reason}")
        return reason

    def addresses(self, host: str, port: int, scheme: str) -> List[str]:
        """Vetted addresses for a proxy request, or raise BlockedTarget."""
        hostpart = f"[{host}]" if ":" in host else host
        u = _parse(f"{scheme}://{hostpart}:{port}/")
        ips, reason = self._verdict(u)
        if reason:
            self.refused.append(f"{scheme}://{hostpart}:{port}: {reason}")
            raise BlockedTarget(reason)
        return ips  # type: ignore[return-value]


class BrowserProxy:
    """A local HTTP proxy that every headless-Chromium request goes through.

    Each browser context gets its own credentials (a random token), which map
    to that page's HostVerdicts, so the allow-list exemption and the per-host
    address pins are per page. For CONNECT (https, wss) the tunnel is opened to
    a vetted address only. For plain http the request line is rewritten to
    origin form and the upstream connection carries this one request.

    Binds 127.0.0.1 only, and a request without a live token gets 407, so
    another local process cannot use it as a way around the guard.
    """

    def __init__(self):
        self._server: Optional[asyncio.base_events.Server] = None
        self._sessions: Dict[str, HostVerdicts] = {}
        self._lock: Optional[asyncio.Lock] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.port: Optional[int] = None

    async def start(self) -> int:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            # First start, or a new event loop (tests): a listener on a dead
            # loop would accept nothing, so start over on this one.
            self._loop, self._lock, self._server = loop, asyncio.Lock(), None
        async with self._lock:
            if self._server is None:
                self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
                self.port = self._server.sockets[0].getsockname()[1]
        return self.port  # type: ignore[return-value]

    async def close(self):
        if self._server is not None and self._loop is asyncio.get_running_loop():
            self._server.close()
            await self._server.wait_closed()
        self._server, self._loop = None, None

    def open_session(self, verdicts: HostVerdicts) -> str:
        token = secrets.token_urlsafe(24)
        self._sessions[token] = verdicts
        return token

    def close_session(self, token: str):
        self._sessions.pop(token, None)

    def _session(self, headers: Dict[str, str]) -> Optional[HostVerdicts]:
        auth = headers.get("proxy-authorization", "")
        if not auth.lower().startswith("basic "):
            return None
        try:
            user = base64.b64decode(auth[6:].strip()).decode("utf-8", "replace").split(":", 1)[0]
        except Exception:
            return None
        return self._sessions.get(user)

    @staticmethod
    async def _reply(writer, status: str, extra: str = ""):
        body = status.encode()
        writer.write(f"HTTP/1.1 {status}\r\n{extra}Content-Type: text/plain\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        try:
            await writer.drain()
        except ConnectionError:
            pass

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        upstream_writer = None
        try:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 30)
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
                return
            lines = head.decode("latin-1").split("\r\n")
            try:
                method, target, version = lines[0].split(" ", 2)
            except ValueError:
                return await self._reply(writer, "400 Bad Request")
            headers: Dict[str, str] = {}
            kept: List[str] = []
            for line in lines[1:]:
                if not line or ":" not in line:
                    continue
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
                if not name.strip().lower().startswith("proxy-") and name.strip().lower() != "connection":
                    kept.append(line)

            verdicts = self._session(headers)
            if verdicts is None:
                return await self._reply(writer, "407 Proxy Authentication Required",
                                         'Proxy-Authenticate: Basic realm="agentlens"\r\n')

            if method.upper() == "CONNECT":
                hostport = _parse(f"https://{target}/")
                host, port, scheme = connect_host(hostport), hostport.port or 443, "https"
            else:
                try:
                    u = _parse(target)
                except BlockedTarget:
                    return await self._reply(writer, "400 Bad Request")
                if u.scheme != "http":
                    return await self._reply(writer, "403 Forbidden")
                host, port, scheme = connect_host(u), u.port or 80, "http"

            try:
                ips = await asyncio.to_thread(verdicts.addresses, host, port, scheme)
            except BlockedTarget as exc:
                logger.info(f"browser proxy refused {method} {target}: {exc}")
                return await self._reply(writer, "403 Forbidden")

            upstream_reader = None
            for ip in ips:
                try:
                    upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(ip, port), 15)
                    break
                except (OSError, asyncio.TimeoutError):
                    continue
            if upstream_reader is None:
                return await self._reply(writer, "502 Bad Gateway")

            if method.upper() == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                path = u.raw_path.decode("ascii") or "/"
                upstream_writer.write((f"{method} {path} {version}\r\n" + "\r\n".join(kept)
                                       + "\r\nConnection: close\r\n\r\n").encode("latin-1"))
                await upstream_writer.drain()

            # When either side is done, the exchange is over: a plain-http
            # upstream carries one request (Connection: close), and a tunnel
            # ends when either end closes.
            tasks = [asyncio.create_task(_pipe(reader, upstream_writer)),
                     asyncio.create_task(_pipe(upstream_reader, writer))]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
        except Exception as exc:  # a proxy connection must never take the server down
            logger.debug(f"browser proxy connection error: {exc}")
        finally:
            for w in (upstream_writer, writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:
                        pass


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except Exception:
            pass
