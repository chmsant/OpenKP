"""Proxy (act-for) mode.

ProxySwitch field names (Id, DisplayName, IsSelf, IsSelected, LinkUrl) and
the switch link format come from the 2026-11-26 live recon. Values here are
fabricated. The fake portal below models what recon showed: active chart is
server-side state that a GET of LinkUrl changes and ProxySwitch reports.
"""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from openkp import mcp_server
from openkp.scrapers.visit_notes import AvsPdfDownload
from openkp.scrapers import proxy
from openkp.scrapers.proxy import (
    ProxyContextError,
    ProxySelector,
    ProxySubject,
    fingerprint,
    parse_proxy_subjects,
    resolve_target,
)

KP = "https://healthy.kaiserpermanente.org"


def _link(eid: str) -> str:
    # Relative to /mychartcn/ProxySwitch, the shape Kaiser sends (live 2026-11-26).
    return f"inside.asp?mode=proxyswitch&action=switchcontext&src=0&eid={eid}"


class FakePortal:
    """Stateful stand-in for KaiserRequest against the proxy surfaces."""

    def __init__(self, charts=None, honor_switch=True, redirect_to=None):
        self.charts = charts or [("WP-self", "Alex Example", True), ("WP-kid", "Female Example", False),
                                 ("WP-kid2", "Sam Example", False)]
        self.active = "WP-self"
        self.honor_switch = honor_switch
        self.redirect_to = redirect_to
        self.calls: list[str] = []
        self.session_store = SimpleNamespace(generation=1)

    def _payload(self):
        return {"ProxySubjectList": [
            {"Id": i, "DisplayName": n, "IsSelf": s, "IsSelected": i == self.active, "LinkUrl": "#" if i == self.active else _link(i)}
            for i, n, s in self.charts]}

    async def get(self, url, params=None, headers=None, extra_cookies=None):
        self.calls.append(url)
        req = httpx.Request("GET", url if url.startswith("http") else KP + url)
        if url.endswith("/mychartcn/ProxySwitch"):
            return httpx.Response(200, json=self._payload(), request=req)
        parsed = urlparse(url)
        q = parse_qs(parsed.query)
        if parsed.path == "/mychartcn/inside.asp":
            if self.redirect_to:
                return httpx.Response(302, headers={"Location": self.redirect_to}, request=req)
            if q.get("mode") == ["self"]:
                if self.honor_switch:
                    self.active = "WP-self"
                return httpx.Response(302, headers={"Location": "/mychartcn/Home"}, request=req)
            # Live shape (2026-11-26): inside.asp sets a proxy-context cookie
            # and HandleRedirect applies the switch only if it gets it back.
            return httpx.Response(302, request=req, headers=[
                ("Location", "/mychartcn/Home/HandleRedirect"),
                ("Set-Cookie", f"ProxyRelationshipID={q['eid'][0]}; Path=/mychartcn"),
            ])
        if parsed.path == "/mychartcn/Home/HandleRedirect":
            eid = (extra_cookies or httpx.Cookies()).get("ProxyRelationshipID")
            if self.honor_switch and eid:
                self.active = eid
            return httpx.Response(302, headers={"Location": "/mychartcn/Home"}, request=req)
        if parsed.path == "/mychartcn/Home":
            return httpx.Response(200, text="home", request=req)
        return httpx.Response(404, request=req)


def _subjects():
    return parse_proxy_subjects(FakePortal()._payload())


# --- parsing and selection ---


def test_parse_skips_rows_without_id_and_odd_shapes():
    assert parse_proxy_subjects(None) == []
    assert parse_proxy_subjects({"ProxySubjectList": [None, {"DisplayName": "x"}, {"Id": "a"}]})[0].id == "a"


def test_fingerprint_is_sha256_hex():
    assert fingerprint("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_resolve_by_fingerprint_prefix():
    t = resolve_target(_subjects(), ProxySelector(id_sha256=fingerprint("WP-kid")[:16]))
    assert t.id == "WP-kid"


def test_resolve_rejects_short_prefix():
    with pytest.raises(ProxyContextError, match="16 hex"):
        resolve_target(_subjects(), ProxySelector(id_sha256=fingerprint("WP-kid")[:8]))


def test_resolve_by_exact_name_case_insensitive():
    assert resolve_target(_subjects(), ProxySelector(display_name="female EXAMPLE")).id == "WP-kid"


@pytest.mark.parametrize("sel", [ProxySelector(display_name="Female"), ProxySelector(display_name="Nobody"),
                                 ProxySelector(id_sha256="0" * 64)])
def test_resolve_no_match_is_error(sel):
    with pytest.raises(ProxyContextError, match="matched 0"):
        resolve_target(_subjects(), sel)


def test_resolve_ambiguous_name_is_error():
    subs = _subjects() + [ProxySubject("WP-x", "Female Example", False, False, _link("WP-x"))]
    with pytest.raises(ProxyContextError, match="matched 2"):
        resolve_target(subs, ProxySelector(display_name="Female Example"))


def test_resolve_refuses_self():
    with pytest.raises(ProxyContextError, match="own chart"):
        resolve_target(_subjects(), ProxySelector(display_name="Alex Example"))


def test_error_messages_never_include_raw_ids():
    with pytest.raises(ProxyContextError) as exc:
        resolve_target(_subjects(), ProxySelector(id_sha256=fingerprint("nope")))
    assert "WP-" not in str(exc.value)


# --- switch link validation ---


@pytest.mark.parametrize("link", [
    _link("WP-kid"),
    "/mychartcn/" + _link("WP-kid"),
    KP + "/mychartcn/" + _link("WP-kid"),
])
def test_valid_switch_links(link):
    assert proxy._validated_switch_url(link, "WP-kid").startswith(KP + "/mychartcn/inside.asp?")


def test_root_relative_inside_asp_is_refused():
    # /inside.asp (outside /mychartcn) isn't the switch endpoint.
    with pytest.raises(ProxyContextError, match="unexpected switch link"):
        proxy._validated_switch_url("/" + _link("WP-kid"), "WP-kid")


def test_switch_link_for_a_different_chart_is_refused():
    with pytest.raises(ProxyContextError, match="unexpected switch link"):
        proxy._validated_switch_url(_link("WP-other"), "WP-kid")


@pytest.mark.parametrize("link", [
    "https://evil.example/mychartcn/inside.asp?mode=proxyswitch&action=switchcontext&eid=x",
    "http://healthy.kaiserpermanente.org/mychartcn/" + _link("x"),
    "/mychartcn/other.asp?mode=proxyswitch&action=switchcontext&eid=x",
    "/mychartcn/inside.asp?mode=self",
    "/mychartcn/inside.asp?mode=proxyswitch&action=logout&eid=x",
    "#",
])
def test_invalid_switch_links_are_refused(link):
    with pytest.raises(ProxyContextError, match="unexpected switch link"):
        proxy._validated_switch_url(link, "x")


# --- ensure / verify ---


async def test_ensure_context_switches_and_verifies():
    portal = FakePortal()
    t = await proxy.ensure_context(portal, ProxySelector(id_sha256=fingerprint("WP-kid")))
    assert t.id == "WP-kid" and portal.active == "WP-kid"
    assert any("inside.asp" in c for c in portal.calls)


async def test_ensure_context_skips_switch_when_already_active():
    portal = FakePortal()
    portal.active = "WP-kid"
    await proxy.ensure_context(portal, ProxySelector(id_sha256=fingerprint("WP-kid")))
    assert not any("inside.asp" in c for c in portal.calls)


async def test_ensure_context_fails_closed_when_switch_does_not_take():
    portal = FakePortal(honor_switch=False)
    with pytest.raises(ProxyContextError, match="still reports a different active chart"):
        await proxy.ensure_context(portal, ProxySelector(id_sha256=fingerprint("WP-kid")))


async def test_redirect_off_kaiser_is_not_followed():
    portal = FakePortal(redirect_to="https://identityauth.kaiserpermanente.org/as/authorization.oauth2")
    with pytest.raises(ProxyContextError):
        await proxy.ensure_context(portal, ProxySelector(id_sha256=fingerprint("WP-kid")))
    assert not any("identityauth" in c for c in portal.calls)


async def test_assert_still_active_detects_drift():
    portal = FakePortal()
    t = await proxy.ensure_context(portal, ProxySelector(id_sha256=fingerprint("WP-kid")))
    portal.active = "WP-self"
    with pytest.raises(ProxyContextError, match="changed while the tool ran"):
        await proxy.assert_still_active(portal, t)


# --- server gating ---


class _NoNetworkStore:
    """Session store that fails any attempt to authenticate or talk to Kaiser."""

    generation = 1

    def __init__(self, *a, **kw):
        pass

    async def get_session(self):
        raise RuntimeError("network forbidden in this test")


@pytest.fixture
def proxy_env(monkeypatch, tmp_path):
    monkeypatch.setattr("openkp.config.load_dotenv", lambda *a, **kw: None)
    monkeypatch.setenv("KP_USERNAME", "a@example.com")
    monkeypatch.setenv("KP_PASSWORD", "x")
    monkeypatch.setenv("OPENKP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENKP_ACT_FOR_ID_SHA256", fingerprint("WP-kid"))
    monkeypatch.setattr(mcp_server, "_session_store", None)
    # If the gate ever lets a tool through, it hits this and fails fast
    # instead of reaching a real login.
    monkeypatch.setattr(mcp_server, "SessionStore", _NoNetworkStore)
    return tmp_path


@pytest.mark.parametrize("tool, kwargs", [
    ("get_profile", {}), ("list_problems", {}), ("list_allergies", {}),
    ("list_message_recipients", {}), ("list_message_topics", {}),
    ("track_refill_order", {"order_number": "1"}),
    ("request_refill", {"medication_id": "m", "confirm": True}),
    ("send_message", {"recipient_id": "r", "topic_value": "101", "subject": "s", "body": "b", "confirm": True}),
])
async def test_unlisted_tools_refuse_in_proxy_mode(proxy_env, tool, kwargs):
    with pytest.raises(RuntimeError, match="disabled here"):
        await getattr(mcp_server, tool)(**kwargs)


async def test_pharmacy_medications_refuse_and_point_to_chart_list(proxy_env):
    with pytest.raises(RuntimeError, match="list_chart_medications"):
        await mcp_server.list_medications()


def _wire_portal(monkeypatch, portal: FakePortal, store):
    monkeypatch.setattr(mcp_server, "KaiserRequest", lambda s, **kw: portal)
    monkeypatch.setattr(mcp_server, "SessionStore", lambda *a, **kw: store)


async def test_proxy_read_switches_runs_and_reverifies(proxy_env, monkeypatch):
    portal = FakePortal()
    store = SimpleNamespace(generation=1, data_dir=proxy_env)
    _wire_portal(monkeypatch, portal, store)
    seen = {}

    async def read(client):
        seen["active_during_read"] = client.active
        return "data"

    assert await mcp_server._proxy_read(read) == "data"
    assert seen["active_during_read"] == "WP-kid"
    assert (proxy_env / mcp_server.PROXY_MARKER_FILE).exists()


async def test_proxy_read_discards_result_after_silent_relogin(proxy_env, monkeypatch):
    """Re-login detected by the generation counter alone, even when the
    post-call chart check would pass (for example the re-login landed on
    the right chart by chance, but the read in between hit the holder's)."""
    portal = FakePortal()
    store = SimpleNamespace(generation=1, data_dir=proxy_env)
    _wire_portal(monkeypatch, portal, store)

    async def read(client):
        store.generation += 1  # KaiserRequest re-authenticated mid-call
        return "possibly the holder's data"

    with pytest.raises(ProxyContextError, match="signed in again"):
        await mcp_server._proxy_read(read)


async def test_proxy_read_discards_result_when_chart_drifts(proxy_env, monkeypatch):
    portal = FakePortal()
    _wire_portal(monkeypatch, portal, SimpleNamespace(generation=1, data_dir=proxy_env))

    async def read(client):
        client.active = "WP-kid2"
        return "someone else's data"

    with pytest.raises(ProxyContextError, match="changed while the tool ran"):
        await mcp_server._proxy_read(read)


async def test_list_immunizations_is_allowed_in_proxy_mode(proxy_env, monkeypatch):
    portal = FakePortal()
    _wire_portal(monkeypatch, portal, SimpleNamespace(generation=1, data_dir=proxy_env))

    class _R:
        def model_dump(self):
            return {"total_count": 1}

    async def fake_fetch(client):
        assert client.active == "WP-kid"
        return _R()

    monkeypatch.setattr(mcp_server, "fetch_immunizations", fake_fetch)
    assert await mcp_server.list_immunizations() == {"total_count": 1}


class _Dump:
    def __init__(self, data):
        self.data = data

    def model_dump(self):
        return self.data


async def test_visit_tools_are_allowed_in_proxy_mode(proxy_env, monkeypatch):
    portal = FakePortal()
    _wire_portal(monkeypatch, portal, SimpleNamespace(generation=1, data_dir=proxy_env))

    async def fake_past(client, **kw):
        assert client.active == "WP-kid"
        return _Dump({"total_count": 1})

    async def fake_notes(client, csn):
        assert client.active == "WP-kid" and csn == "csn-1"
        return _Dump({"csn": csn})

    monkeypatch.setattr(mcp_server, "fetch_past_visits", fake_past)
    monkeypatch.setattr(mcp_server, "fetch_visit_notes", fake_notes)
    assert await mcp_server.list_past_visits() == {"total_count": 1}
    assert await mcp_server.read_visit_notes("csn-1") == {"csn": "csn-1"}


async def test_avs_download_saves_into_the_proxy_profile(proxy_env, monkeypatch):
    portal = FakePortal()
    portal.session_store = SimpleNamespace(generation=1, data_dir=proxy_env)
    _wire_portal(monkeypatch, portal, portal.session_store)

    async def fake_download(client, csn, download_dir):
        assert client.active == "WP-kid"
        assert download_dir == proxy_env / "downloads"
        return AvsPdfDownload(status="no_pdf_available")

    monkeypatch.setattr(mcp_server, "_download_visit_avs_pdf", fake_download)
    assert (await mcp_server.download_visit_avs_pdf("csn-1"))["status"] == "no_pdf_available"


async def test_avs_download_is_removed_when_the_chart_check_fails(proxy_env, monkeypatch):
    portal = FakePortal()
    portal.session_store = SimpleNamespace(generation=1, data_dir=proxy_env)
    _wire_portal(monkeypatch, portal, portal.session_store)
    saved = proxy_env / "downloads" / "AVS.pdf"

    async def fake_download(client, csn, download_dir):
        download_dir.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(b"%PDF")
        client.active = "WP-kid2"  # chart drifted during the call
        return AvsPdfDownload(status="downloaded", path=str(saved))

    monkeypatch.setattr(mcp_server, "_download_visit_avs_pdf", fake_download)
    with pytest.raises(ProxyContextError):
        await mcp_server.download_visit_avs_pdf("csn-1")
    assert not saved.exists()


async def test_list_proxy_targets_returns_fingerprints_not_ids(proxy_env, monkeypatch):
    portal = FakePortal()
    _wire_portal(monkeypatch, portal, SimpleNamespace(generation=1, data_dir=proxy_env))
    out = await mcp_server.list_proxy_targets()
    assert "WP-" not in str(out)
    kid = next(t for t in out["targets"] if t["display_name"] == "Female Example")
    assert kid["id_sha256"] == fingerprint("WP-kid")
    assert kid["configured_target"] is True
    assert portal.active == "WP-self"  # listing never switches


def test_normal_profile_refuses_a_proxy_data_dir(monkeypatch, tmp_path):
    monkeypatch.setattr("openkp.config.load_dotenv", lambda *a, **kw: None)
    monkeypatch.setenv("KP_USERNAME", "a@example.com")
    monkeypatch.setenv("KP_PASSWORD", "x")
    monkeypatch.setenv("OPENKP_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENKP_ACT_FOR_ID_SHA256", raising=False)
    (tmp_path / mcp_server.PROXY_MARKER_FILE).write_text("x")
    with pytest.raises(RuntimeError, match="belongs to a proxy"):
        mcp_server._get_session_store()


def test_whoami_reports_acting_for_without_full_fingerprint(proxy_env):
    out = mcp_server.whoami()
    assert out["acting_for"].startswith("chart with id fingerprint ")
    assert fingerprint("WP-kid") not in out["acting_for"]


def test_bad_fingerprint_config_is_rejected(proxy_env, monkeypatch):
    monkeypatch.setenv("OPENKP_ACT_FOR_ID_SHA256", "not-hex")
    with pytest.raises(RuntimeError, match="16 to 64 hex"):
        mcp_server.whoami()


# --- KaiserRequest carries hop cookies on top of the session's ---


def test_request_jar_adds_extra_cookies_on_top_of_session_cookies():
    from openkp.scrapers.request import _jar

    session = [{"name": "S", "value": "sess", "domain": ".kaiserpermanente.org", "path": "/"}]
    extra = httpx.Cookies()
    extra.set("ProxyRelationshipID", "hop", domain="healthy.kaiserpermanente.org", path="/mychartcn")
    jar = _jar(session, extra)
    names = {c.name: c.value for c in jar.jar}
    assert names == {"S": "sess", "ProxyRelationshipID": "hop"}
    assert {c.name for c in _jar(session, None).jar} == {"S"}


# --- request URLs (which can carry a dependent's eid) stay out of the logs ---


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_http_library_request_urls_are_not_logged(level, caplog):
    import logging

    from openkp import mcp_server

    mcp_server._configure_logging(level)
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("httpx").info("HTTP Request: GET %s", "https://x/inside.asp?eid=WP-secret")
        logging.getLogger("httpcore.http11").debug("send_request_headers eid=WP-secret")
    assert "WP-secret" not in caplog.text



# --- labs, messages, chart medications (live-verified 2026-11-26) ---


@pytest.mark.parametrize("tool, fetch_attr, kwargs, expect", [
    ("list_lab_results", "fetch_lab_results", {}, []),
    ("read_lab_result", "fetch_lab_result", {"order_key": "k"}, {"order_key": "k"}),
    ("list_messages", "fetch_messages", {}, []),
    ("read_message", "fetch_message", {"thread_id": "t"}, {"id": "t"}),
    ("list_chart_medications", "fetch_chart_medications", {}, {"total_count": 0}),
])
async def test_chart_reads_are_allowed_in_proxy_mode(proxy_env, monkeypatch, tool, fetch_attr, kwargs, expect):
    portal = FakePortal()
    _wire_portal(monkeypatch, portal, SimpleNamespace(generation=1, data_dir=proxy_env))

    async def fake_fetch(client, *a, **kw):
        assert client.active == "WP-kid"
        return [] if isinstance(expect, list) else _Dump(expect)

    monkeypatch.setattr(mcp_server, fetch_attr, fake_fetch)
    assert await getattr(mcp_server, tool)(**kwargs) == expect


@pytest.mark.parametrize("tool, scraper_attr, kwargs", [
    ("download_lab_result_pdf", "_download_lab_result_pdf", {"order_key": "k"}),
    ("download_message_attachment", "_download_message_attachment", {"dcs_id": "d"}),
    ("download_visit_avs_pdf", "_download_visit_avs_pdf", {"csn": "c"}),
])
async def test_proxy_downloads_save_in_profile_and_are_removed_on_drift(
    proxy_env, monkeypatch, tool, scraper_attr, kwargs
):
    portal = FakePortal()
    portal.session_store = SimpleNamespace(generation=1, data_dir=proxy_env)
    _wire_portal(monkeypatch, portal, portal.session_store)
    saved = proxy_env / "downloads" / "doc.pdf"
    drift = {"on": False}

    async def fake_download(client, *a, download_dir=None, **kw):
        assert client.active == "WP-kid"
        assert download_dir == proxy_env / "downloads"
        download_dir.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(b"%PDF")
        if drift["on"]:
            client.active = "WP-kid2"
        return SimpleNamespace(status="downloaded", path=str(saved), model_dump=lambda: {"status": "downloaded"})

    monkeypatch.setattr(mcp_server, scraper_attr, fake_download)
    assert (await getattr(mcp_server, tool)(**kwargs))["status"] == "downloaded"
    assert saved.exists()
    drift["on"] = True
    with pytest.raises(ProxyContextError):
        await getattr(mcp_server, tool)(**kwargs)
    assert not saved.exists()



# --- read_visit_notes leaves out raw HTML unless asked ---


@pytest.mark.parametrize("include_html", [False, True])
async def test_read_visit_notes_html_is_opt_in(monkeypatch, tmp_path, include_html):
    monkeypatch.setattr("openkp.config.load_dotenv", lambda *a, **kw: None)
    monkeypatch.setenv("KP_USERNAME", "a@example.com")
    monkeypatch.setenv("KP_PASSWORD", "x")
    monkeypatch.setenv("OPENKP_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(mcp_server, "_get_session_store", lambda: SimpleNamespace(generation=1, data_dir=tmp_path))
    monkeypatch.setattr(mcp_server, "KaiserRequest", lambda store, **kw: SimpleNamespace(session_store=store))
    from openkp.scrapers.visit_notes import VisitNote, VisitNotesResponse

    async def fake_fetch(client, csn):
        note = VisitNote(note_type="Progress Notes", content_text="text", content_html="<p>text</p>")
        avs = VisitNote(note_type="After Visit Summary", content_text="avs", content_html="<p>avs</p>")
        return VisitNotesResponse(csn=csn, notes=[note], after_visit_summary=avs)

    monkeypatch.setattr(mcp_server, "fetch_visit_notes", fake_fetch)
    out = await mcp_server.read_visit_notes("c", include_html=include_html)
    assert out["notes"][0]["content_text"] == "text"
    assert out["after_visit_summary"]["content_text"] == "avs"
    html = (out["notes"][0]["content_html"], out["after_visit_summary"]["content_html"])
    assert html == (("<p>text</p>", "<p>avs</p>") if include_html else (None, None))


# --- ProxySwitch behind a redirect (live 2026-12-15) ---


class SyncHeaderPortal(FakePortal):
    """ProxySwitch answers 302 to ProxySyncHeader first. The redirect URL is
    live, and so is the shape: ProxySyncHeader sets cookies and sends the
    browser back to ProxySwitch."""

    def __init__(self, sync_location=None, **kwargs):
        super().__init__(**kwargs)
        self.sync_location = sync_location

    async def get(self, url, params=None, headers=None, extra_cookies=None):
        req = httpx.Request("GET", url)
        path = urlparse(url).path
        synced = (extra_cookies or httpx.Cookies()).get("synced")
        if path == "/mychartcn/ProxySwitch" and not synced:
            self.calls.append(url)
            location = self.sync_location or "/mychartcn/ProxySwitch/ProxySyncHeader?state=ProxySwitch%3fnoCache%3d0.5"
            return httpx.Response(302, headers={"Location": location}, request=req)
        if path == "/mychartcn/ProxySwitch/ProxySyncHeader":
            self.calls.append(url)
            assert params is None
            return httpx.Response(302, request=req, headers=[
                ("Location", "/mychartcn/ProxySwitch?noCache=0.5"),
                ("Set-Cookie", "synced=1; Path=/mychartcn"),
            ])
        if path == "/mychartcn/ProxySwitch":
            assert headers["Accept"] == "application/json"
            url = KP + path
        return await super().get(url, params=params, headers=headers, extra_cookies=extra_cookies)


async def test_chart_list_follows_sync_header_redirect():
    portal = SyncHeaderPortal()
    target = await proxy.ensure_context(portal, ProxySelector(display_name="Female Example"))
    assert target.id == portal.active == "WP-kid"


@pytest.mark.parametrize("location", ["https://evil.example/x", "/mychartcn/ProxySwitch"])
async def test_chart_list_redirect_off_host_or_loop_is_error(location):
    portal = SyncHeaderPortal(sync_location=location)
    with pytest.raises(ProxyContextError, match="redirected"):
        await proxy.fetch_proxy_subjects(portal)
    assert all(u.startswith(KP) for u in portal.calls)
    assert len(portal.calls) <= proxy.MAX_REDIRECTS + 1


@pytest.mark.parametrize("carry", [True, False])
async def test_client_carries_cookies_only_when_asked(monkeypatch, carry):
    from openkp.scrapers import request as request_mod

    sent: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req.headers.get("cookie", ""))
        return httpx.Response(200, headers={"Set-Cookie": "chart=kid; Path=/mychartcn"})

    real = httpx.AsyncClient
    monkeypatch.setattr(request_mod.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    cookies = [{"name": "chart", "value": "self", "domain": "healthy.kaiserpermanente.org", "path": "/mychartcn"}]

    class Store:
        async def get_session(self):
            return SimpleNamespace(cookies=cookies, user_agent="ua")

    client = request_mod.KaiserRequest(Store(), carry_cookies=carry)
    await client.get("/mychartcn/a")
    await client.post("/mychartcn/b")
    assert sent == ["chart=self", "chart=kid" if carry else "chart=self"]
