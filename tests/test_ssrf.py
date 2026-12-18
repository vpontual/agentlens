"""SSRF guard: address ranges, redirects, DNS rebinding, the allow-list, the
browser path and the YouTube caption fetch.

The `net` fixture (conftest.py) runs two local servers: 127.0.0.1 plays a public
host and 127.0.0.2 a private one. Every test that says "the private server was
not hit" checks the server's own request log, not agentlens's answer.
"""

import sys
import types

import httpx
import pytest

import main
import ssrf_guard
from tests.conftest import PRIVATE_IP, PUBLIC_IP, _Server, chromium_executable

HTML = "<html><head><title>{t}</title></head><body><main><p>{t} body text</p></main></body></html>"


# --- 1. address ranges ---------------------------------------------------------

@pytest.mark.parametrize("ip", [
    # already refused before this change (kept as regression guards)
    "10.0.0.1", "127.0.0.1", "169.254.169.254", "192.168.1.1", "172.16.0.1",
    "0.0.0.0", "224.0.0.1", "255.255.255.255", "::1", "fc00::1", "fe80::1",
    # carrier-grade NAT (Twingate and Tailscale hand these out)
    "100.64.0.1", "100.100.100.100", "100.127.255.254",
    # benchmarking range
    "198.18.0.1", "198.19.255.254",
    # IPv4-mapped IPv6, dotted and hex forms, judged by the v4 address
    "::ffff:10.0.0.1", "::ffff:a00:1", "::ffff:7f00:1", "::ffff:100.64.0.1", "::ffff:c612:1",
    # IPv4-compatible (deprecated) form
    "::10.0.0.1",
    # NAT64, 6to4 and Teredo: refused outright, whatever they embed
    "64:ff9b::a00:1", "64:ff9b::808:808", "64:ff9b:1::1",
    "2002:a00:1::1", "2002:808:808::1",
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    # documentation and other non-routable space
    "192.0.2.1", "198.51.100.1", "203.0.113.1", "240.0.0.1", "2001:db8::1",
    # garbage
    "not-an-ip",
])
def test_forbidden_addresses(ip):
    assert ssrf_guard._addr_is_forbidden(ip), ip


@pytest.mark.parametrize("ip", [
    "8.8.8.8", "1.1.1.1", "93.184.215.14", "100.63.255.255", "100.128.0.1",
    "198.17.255.255", "198.20.0.1", "2606:4700:4700::1111", "::ffff:8.8.8.8",
])
def test_public_addresses_allowed(ip):
    assert not ssrf_guard._addr_is_forbidden(ip), ip


@pytest.mark.parametrize("url", [
    "http://100.64.0.1/", "http://[::ffff:a00:1]/", "http://[::ffff:10.0.0.1]:5433/",
    "http://198.18.0.1/",
])
def test_check_url_refuses_new_ranges_as_literals(url):
    with pytest.raises(ssrf_guard.BlockedTarget):
        ssrf_guard.check_url(url)


# --- 2. redirects through the real fetch path ------------------------------------

@pytest.mark.asyncio
async def test_redirect_to_private_address_is_refused(net, live_app):
    net.private.page("/secret", HTML.format(t="SECRET"))
    net.public.redirect("/go", net.private.url("/secret"))
    resp = await live_app.get("/parse", params={"url": net.public.url("/go")})
    assert resp.status_code == 403, resp.text
    assert "Blocked" in resp.json()["detail"]
    assert net.private.hits == []


@pytest.mark.asyncio
async def test_redirect_to_private_hostname_is_refused(net, live_app):
    net.dns["db.test"] = [PRIVATE_IP]
    net.public.redirect("/go", f"http://db.test:{net.private.port}/secret", status=301)
    resp = await live_app.get("/parse", params={"url": net.public.url("/go")})
    assert resp.status_code == 403
    assert net.private.hits == []


@pytest.mark.asyncio
async def test_five_redirects_followed_sixth_refused(net, live_app):
    for i in range(6):
        net.public.redirect(f"/r{i}", f"/r{i + 1}")
    net.public.page("/r6", HTML.format(t="end of chain"))
    # /r1 -> ... -> /r6 is five redirects: allowed.
    ok = await live_app.get("/parse", params={"url": net.public.url("/r1")})
    assert ok.status_code == 200, ok.text
    assert "end of chain" in ok.json()["content"]
    # /r0 -> ... -> /r6 is six: refused.
    bad = await live_app.get("/parse", params={"url": net.public.url("/r0")})
    assert bad.status_code != 200
    assert "redirect" in bad.json()["detail"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["file:///etc/passwd", "gopher://127.0.0.2:5433/", "ftp://example.com/x"])
async def test_redirect_to_non_http_scheme_is_refused(net, live_app, location):
    net.public.redirect("/go", location)
    resp = await live_app.get("/parse", params={"url": net.public.url("/go")})
    assert resp.status_code == 403, resp.text
    assert "scheme" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_relative_and_cross_host_public_redirects_still_work(net, live_app):
    # http://public.test/a -> /b (relative) -> //www.public.test:port/c (scheme-relative,
    # another public host) -> c is the page. Ordinary sites do this all the time.
    net.dns["public.test"] = [PUBLIC_IP]
    net.dns["www.public.test"] = [PUBLIC_IP]
    net.public.redirect("/a", "/b")
    net.public.redirect("/b", f"//www.public.test:{net.public.port}/c", status=301)
    net.public.page("/c", HTML.format(t="landed"))
    resp = await live_app.get("/parse", params={"url": f"http://public.test:{net.public.port}/a"})
    assert resp.status_code == 200, resp.text
    assert "landed" in resp.json()["content"]
    assert net.public.hits == ["/a", "/b", "/c"]


@pytest.mark.asyncio
async def test_pdf_redirect_to_private_is_refused(net, live_app):
    net.private.page("/secret.pdf", b"%PDF-1.4 secret", content_type="application/pdf")
    net.public.redirect("/doc.pdf", net.private.url("/secret.pdf"))
    resp = await live_app.get("/parse", params={"url": net.public.url("/doc.pdf")})
    assert resp.status_code == 403, resp.text
    assert net.private.hits == []


@pytest.mark.asyncio
async def test_agent_manifest_refuses_private_target_and_redirect(net, live_app):
    net.private.page("/", HTML.format(t="SECRET"))
    net.public.redirect("/go", net.private.url("/"))
    direct = await live_app.get("/agent-manifest", params={"url": net.private.url("/")})
    assert direct.status_code == 403, direct.text
    redirected = await live_app.get("/agent-manifest", params={"url": net.public.url("/go")})
    assert redirected.status_code == 403, redirected.text
    assert net.private.hits == []


@pytest.mark.asyncio
async def test_batch_parse_reports_blocked_redirect_per_line(net, live_app):
    net.public.redirect("/go", net.private.url("/"))
    net.public.page("/fine", HTML.format(t="fine"))
    resp = await live_app.post("/batch-parse", json={"urls": [net.public.url("/go"), net.public.url("/fine")]})
    lines = [main.json.loads(l) for l in resp.text.splitlines() if l.strip()]
    assert lines[0]["status_code"] == 403 and "Blocked" in lines[0]["error"]
    assert "fine" in lines[1]["content"]
    assert net.private.hits == []


# --- 3. DNS rebinding ------------------------------------------------------------

@pytest.mark.asyncio
async def test_dns_rebinding_is_pinned_to_the_vetted_address(net, live_app):
    # The name answers public the first time and private every time after.
    # Only one lookup may happen, and the connection must go to its answer.
    net.dns["rebind.test"] = [PUBLIC_IP, PRIVATE_IP]
    net.public.page("/", HTML.format(t="public side"))
    # The private side listens on the same port, so a second resolution would
    # land on it.
    rebound = _Server(PRIVATE_IP, port=net.public.port)
    rebound.page("/", HTML.format(t="SECRET"))
    try:
        resp = await live_app.get("/parse", params={"url": f"http://rebind.test:{net.public.port}/"})
        assert rebound.hits == [], "the fetch re-resolved the name and reached the private address"
        assert resp.status_code == 200, resp.text
        assert "public side" in resp.json()["content"]
        assert net.lookups["rebind.test"] == 1
    finally:
        rebound.close()


@pytest.mark.asyncio
async def test_pinned_client_refuses_an_unvetted_connection(net, live_app):
    # Defence in depth: the production client must not open a connection to a
    # host the guard has not vetted for this request, even if some code path
    # forgets to call the guard.
    net.private.page("/", HTML.format(t="SECRET"))
    with pytest.raises(httpx.HTTPError):
        await main.app.state.client.get(net.private.url("/"))
    assert net.private.hits == []


@pytest.mark.asyncio
async def test_https_keeps_hostname_for_sni_and_host_header(net):
    # The pin swaps only the TCP destination: the URL, the Host header and the TLS
    # server_hostname must still carry the name.
    import httpcore
    seen = {}

    class FakeStream(httpcore.AsyncNetworkStream):
        async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            seen["sni"] = server_hostname
            raise httpcore.ConnectError("stop after recording the TLS hostname")

        async def aclose(self):
            pass

    class FakeNetwork(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            seen["ip"], seen["port"] = host, port
            return FakeStream()

    net.dns["tls.test"] = [PUBLIC_IP]
    transport = ssrf_guard.PinnedAsyncTransport(verify=False, network_backend=FakeNetwork())
    async with httpx.AsyncClient(transport=transport, trust_env=False) as c:
        with pytest.raises(httpx.ConnectError):
            await ssrf_guard.guarded_get(c, "https://tls.test/")
    assert seen == {"ip": PUBLIC_IP, "port": 443, "sni": "tls.test"}


# --- 5. status code of a refusal ------------------------------------------------

@pytest.mark.asyncio
async def test_blocked_target_is_http_403_with_reason(net, live_app):
    resp = await live_app.get("/parse", params={"url": net.private.url("/")})
    assert resp.status_code == 403
    assert "internal address" in resp.json()["detail"]
    post = await live_app.post("/parse", json={"url": "http://10.0.153.99:5433/"})
    assert post.status_code == 403


# --- 6. allow-list --------------------------------------------------------------

@pytest.mark.asyncio
async def test_allow_listed_host_still_works_directly(net, live_app, monkeypatch):
    monkeypatch.setattr(ssrf_guard, "ALLOW_HOSTS", {"inside.test"})
    net.dns["inside.test"] = [PRIVATE_IP]
    net.private.page("/", HTML.format(t="own service"))
    net.private.redirect("/old", "/")  # a redirect within the allow-listed host
    resp = await live_app.get("/parse", params={"url": f"http://inside.test:{net.private.port}/old"})
    assert resp.status_code == 200, resp.text
    assert "own service" in resp.json()["content"]


@pytest.mark.asyncio
async def test_redirect_into_allow_listed_host_is_refused(net, live_app, monkeypatch):
    monkeypatch.setattr(ssrf_guard, "ALLOW_HOSTS", {"inside.test"})
    net.dns["inside.test"] = [PRIVATE_IP]
    net.private.page("/admin", HTML.format(t="SECRET"))
    net.public.redirect("/go", f"http://inside.test:{net.private.port}/admin")
    resp = await live_app.get("/parse", params={"url": net.public.url("/go")})
    assert resp.status_code == 403, resp.text
    assert net.private.hits == []


# --- response cache --------------------------------------------------------------

@pytest.mark.asyncio
async def test_cached_entry_does_not_bypass_the_guard(net, live_app):
    net.dns["flip.test"] = [PUBLIC_IP]
    net.public.page("/", HTML.format(t="cached page"))
    url = f"http://flip.test:{net.public.port}/"
    first = await live_app.get("/parse", params={"url": url})
    assert first.status_code == 200
    net.dns["flip.test"] = [PRIVATE_IP]  # the name now points inside
    second = await live_app.get("/parse", params={"url": url})
    assert second.status_code == 403


# --- YouTube caption fetch --------------------------------------------------------

def test_youtube_caption_redirect_to_private_is_refused(net, monkeypatch):
    net.private.page("/caption", '{"events":[{"segs":[{"utf8":"SECRET CAPTION"}]}]}', content_type="application/json")
    net.public.redirect("/timedtext", net.private.url("/caption"))
    caption_url = net.public.url("/timedtext")

    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False):
            return {"subtitles": {"en": [{"ext": "json3", "url": caption_url}]}}

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))
    assert main.YoutubePattern._transcript_via_ytdlp("abcdefghijk") is None
    assert net.private.hits == []


def test_youtube_caption_public_fetch_still_works(net, monkeypatch):
    net.public.page("/caption", '{"events":[{"segs":[{"utf8":"hello "},{"utf8":"world"}]}]}', content_type="application/json")
    net.public.redirect("/timedtext", "/caption")
    caption_url = net.public.url("/timedtext")

    class FakeYDL:
        def __init__(self, opts): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def extract_info(self, url, download=False):
            return {"subtitles": {"en": [{"ext": "json3", "url": caption_url}]}}

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))
    assert main.YoutubePattern._transcript_via_ytdlp("abcdefghijk") == "hello world"


# --- 4. browser path ---------------------------------------------------------------

def test_browser_route_decision():
    looked_up = []

    def resolve(host):
        looked_up.append(host)
        return {"public.test": ["8.8.8.8"], "inside.test": ["10.0.0.5"], "cdn.test": ["1.1.1.1"]}[host]

    verdicts = ssrf_guard.HostVerdicts(page_host="public.test", resolve=resolve)
    assert verdicts.refusal("http://public.test/") is None
    assert verdicts.refusal("https://cdn.test/app.js") is None
    assert verdicts.refusal("https://cdn.test/other.js") is None
    assert verdicts.refusal("http://10.0.153.99:5433/") is not None
    assert verdicts.refusal("http://[::ffff:a00:1]/") is not None
    assert verdicts.refusal("http://inside.test/") is not None
    assert verdicts.refusal("file:///etc/passwd") is not None
    assert verdicts.refusal("data:text/plain,hi") is None
    assert verdicts.refusal("blob:https://public.test/uuid") is None
    # one lookup per host for the life of the page
    assert looked_up.count("cdn.test") == 1


def test_browser_route_decision_allow_list_only_for_page_host(monkeypatch):
    monkeypatch.setattr(ssrf_guard, "ALLOW_HOSTS", {"inside.test"})
    resolve = lambda host: {"inside.test": ["10.0.0.5"], "public.test": ["8.8.8.8"]}[host]
    own = ssrf_guard.HostVerdicts(page_host="inside.test", resolve=resolve)
    assert own.refusal("http://inside.test/app.js") is None
    other = ssrf_guard.HostVerdicts(page_host="public.test", resolve=resolve)
    assert other.refusal("http://inside.test/app.js") is not None


@pytest.fixture
def real_browser(monkeypatch):
    exe = chromium_executable()
    if not exe:
        pytest.skip("no Playwright Chromium installed (tests never download one)")

    class Pool(main.BrowserPool):
        async def get_browser(self):
            async with self._get_lock():
                if self._browser is None:
                    from playwright.async_api import async_playwright
                    self._playwright = await async_playwright().start()
                    self._browser = await self._playwright.chromium.launch(headless=True, executable_path=exe)
                return self._browser

    pool = Pool()
    monkeypatch.setattr(main, "BROWSER_POOL", pool)
    if hasattr(main, "BROWSER_PROXY"):  # a fresh proxy on this test's event loop
        monkeypatch.setattr(main, "BROWSER_PROXY", ssrf_guard.BrowserProxy())
    yield pool


@pytest.mark.asyncio
async def test_browser_does_not_follow_redirect_or_load_subresource_inside(net, real_browser):
    try:
        net.private.page("/secret", HTML.format(t="SECRET"))
        net.public.redirect("/go", net.private.url("/secret"))
        net.public.page("/page", HTML.format(t="public page").replace(
            "</body>", f'<img src="{net.private.url("/pixel.png")}"><script src="{net.private.url("/x.js")}"></script></body>'))

        html, *_ = await main.fetch_browser(net.public.url("/page"))
        assert "public page" in html  # positive control: the browser works
        with pytest.raises(ssrf_guard.BlockedTarget):
            await main.fetch_browser(net.public.url("/go"))
        assert net.private.hits == []
    finally:
        await real_browser.close()


@pytest.mark.asyncio
async def test_browser_rebinding_is_pinned(net, real_browser):
    try:
        net.dns["rebind.test"] = [PUBLIC_IP, PRIVATE_IP, PRIVATE_IP]
        net.public.page("/", HTML.format(t="public side"))
        html, *_ = await main.fetch_browser(f"http://rebind.test:{net.public.port}/")
        assert "public side" in html
        assert net.lookups["rebind.test"] == 1
    finally:
        await real_browser.close()


@pytest.mark.asyncio
async def test_browser_parser_differential_is_caught(net, real_browser):
    # httpx reads "127.0.0.2\@127.0.0.1" as userinfo + the public host; Chromium
    # reads the backslash as a slash and goes to 127.0.0.2. The browser layers
    # judge the URL Chromium actually requests.
    try:
        net.private.page("/", HTML.format(t="SECRET"))
        url = f"http://{PRIVATE_IP}:{net.private.port}\\@{PUBLIC_IP}:{net.public.port}/"
        with pytest.raises(ssrf_guard.BlockedTarget):
            await main.fetch_browser(url)
        assert net.private.hits == []
    finally:
        await real_browser.close()


# --- the browser proxy on its own ----------------------------------------------------

async def _proxy_exchange(port: int, raw: bytes) -> bytes:
    import asyncio
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(raw)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    return data


@pytest.mark.asyncio
async def test_browser_proxy_requires_a_live_token_and_refuses_internal_targets(net):
    import base64
    proxy = ssrf_guard.BrowserProxy()
    port = await proxy.start()
    try:
        net.public.page("/", HTML.format(t="via proxy"))
        net.private.page("/", HTML.format(t="SECRET"))
        get_private = f"GET {net.private.url('/')} HTTP/1.1\r\nHost: {PRIVATE_IP}\r\n".encode()
        # no credentials: 407, nothing fetched
        assert b" 407 " in await _proxy_exchange(port, get_private + b"\r\n")
        token = proxy.open_session(ssrf_guard.HostVerdicts(page_host=PUBLIC_IP))
        auth = b"Proxy-Authorization: Basic " + base64.b64encode(f"{token}:x".encode()) + b"\r\n"
        # plain http to an internal address: 403
        assert b" 403 " in await _proxy_exchange(port, get_private + auth + b"\r\n")
        # CONNECT to an internal address: 403
        connect = f"CONNECT {PRIVATE_IP}:{net.private.port} HTTP/1.1\r\n".encode()
        assert b" 403 " in await _proxy_exchange(port, connect + auth + b"\r\n")
        # the public page goes through
        get_public = f"GET {net.public.url('/')} HTTP/1.1\r\nHost: {PUBLIC_IP}\r\n".encode()
        assert b"via proxy" in await _proxy_exchange(port, get_public + auth + b"\r\n")
        # a closed session is a dead token
        proxy.close_session(token)
        assert b" 407 " in await _proxy_exchange(port, get_public + auth + b"\r\n")
        assert net.private.hits == []
    finally:
        await proxy.close()
