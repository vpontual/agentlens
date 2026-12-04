import glob
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import pytest_asyncio
import httpx
from main import app
from typing import AsyncGenerator

@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"

@pytest_asyncio.fixture
async def client() -> AsyncGenerator[httpx.AsyncClient, None]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# --- SSRF test network -------------------------------------------------------
#
# Two local HTTP servers stand in for the internet and for the private network.
# 127.0.0.1 plays a PUBLIC host and 127.0.0.2 a PRIVATE one: the `net` fixture
# patches the guard so that 127.0.0.1 alone counts as public, and everything
# else keeps the real rule. Linux answers on all of 127/8, so no setup is needed.
# Hostnames are answered by a fake resolver (socket.getaddrinfo is patched, which
# both the guard and the HTTP client's resolver go through), so no real DNS or
# internet is used.

PUBLIC_IP = "127.0.0.1"
PRIVATE_IP = "127.0.0.2"


class _Server:
    def __init__(self, ip: str, port: int = 0):
        self.ip = ip
        self.routes = {}  # path -> (status, headers dict, body bytes)
        self.hits = []    # paths requested
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.hits.append(self.path)
                status, headers, body = outer.routes.get(
                    self.path, (200, {"Content-Type": "text/html"},
                                b"<html><head><title>default</title></head><body>default</body></html>"))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer((ip, port), Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, path: str = "/", host: str = None) -> str:
        return f"http://{host or self.ip}:{self.port}{path}"

    def page(self, path: str, html: str, content_type: str = "text/html"):
        self.routes[path] = (200, {"Content-Type": content_type}, html.encode() if isinstance(html, str) else html)

    def redirect(self, path: str, location: str, status: int = 302):
        self.routes[path] = (status, {"Location": location}, b"")

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _Net:
    """The fake internet handed to SSRF tests."""

    def __init__(self, monkeypatch):
        import ssrf_guard
        self.public = _Server(PUBLIC_IP)
        self.private = _Server(PRIVATE_IP)
        # name -> list of answers; each lookup pops the first answer while more
        # than one is left, so ["1", "2"] answers 1 then 2 then 2 ...
        self.dns = {}
        self.lookups = {}
        real_getaddrinfo = socket.getaddrinfo
        net = self

        def fake_getaddrinfo(host, port, *args, **kwargs):
            name = host.decode() if isinstance(host, bytes) else host
            name = (name or "").lower()
            if name in net.dns:
                net.lookups[name] = net.lookups.get(name, 0) + 1
                answers = net.dns[name]
                ip = answers.pop(0) if len(answers) > 1 else answers[0]
                p = port if isinstance(port, int) else int(port or 0)
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, p))]
            if name.endswith(".test"):
                raise socket.gaierror(socket.EAI_NONAME, "unknown test name")
            return real_getaddrinfo(host, port, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

        real_forbidden = ssrf_guard._addr_is_forbidden

        def forbidden(ip):
            return False if str(ip) == PUBLIC_IP else real_forbidden(ip)

        monkeypatch.setattr(ssrf_guard, "_addr_is_forbidden", forbidden)

    def close(self):
        self.public.close()
        self.private.close()


@pytest.fixture
def net(monkeypatch):
    import main
    n = _Net(monkeypatch)
    # Never write site_cache.json into the checkout from a test.
    monkeypatch.setattr(main.SITE_CACHE, "save", lambda: None)
    main.RESPONSE_CACHE.clear()
    saved_modes = dict(main.SITE_CACHE.cache)
    yield n
    main.RESPONSE_CACHE.clear()
    main.SITE_CACHE.cache = saved_modes
    n.close()


@pytest_asyncio.fixture
async def live_app(net):
    """The app with its real lifespan (so app.state.client is the production
    HTTP client), and the ASGI test client on top of it."""
    import main
    async with main.lifespan(main.app):
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac


def chromium_executable():
    """An installed headless Chromium, or None. Tests never download one."""
    for pattern in ("~/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
                    "~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome"):
        found = sorted(glob.glob(os.path.expanduser(pattern)))
        if found:
            return found[-1]
    return None
