"""A download the ENGINE took is kept: by browser_download, and by a
browser_navigate to a url that answers with a file.

Since invisible-playwright 20f8a43 (2026-10-30) Juggler takes every download
itself, into the engine's own directory, and raises a page `download` event;
Firefox's landing area, which browser_download watched, stays empty. Measured
2026-11-11 on Indeed for Employers: "Download resume" (a fetch, a blob URL, a
synthetic click on a zero-size anchor) answered "neither saved a file nor
showed one", and a navigation to the resume API raised "Page.goto: Download is
starting". Both files were in the engine's `invpw-downloads-*`. The unit tests
hold the arbitration with doubles; the e2e ones the real engine.
"""
from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from invisible_playwright_mcp.mcp import actions
from invisible_playwright_mcp.mcp.session import StealthSession
from invisible_playwright.async_api import Error

from test_a_downloaded_file_is_kept import (PDF, _Response, _Session, _Viewer, _download,
                                            _with_browser)


@pytest.fixture
def root(tmp_path):
    out = tmp_path / "down"
    out.mkdir()
    return out


@pytest.fixture
def env(root, monkeypatch, tmp_path):
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(root))
    monkeypatch.setattr(actions, "SAVED_COPY_GRACE_S", 0.3)
    monkeypatch.setattr(actions, "_POLL_S", 0.05)
    landing = tmp_path / "landing"
    landing.mkdir()
    return root, landing


class _EngineDownload:
    def __init__(self, path, *, name="Resume.pdf", url="blob:https://employers.example/1",
                 failure=None, delay=0.0):
        self._path, self.suggested_filename, self.url = path, name, url
        self._impl_obj = SimpleNamespace(_artifact=SimpleNamespace(absolute_path=str(path)))
        self._failure, self._delay = failure, delay
        self.deleted = self.cancelled = False

    async def path(self):
        await asyncio.sleep(self._delay)
        return self._path

    async def failure(self):
        return self._failure

    async def delete(self):
        self.deleted = True
        Path(self._path).unlink(missing_ok=True)

    async def cancel(self):
        self.cancelled = True


class _HearingSession(_Session):
    """A session that hears the engine's downloads, as StealthSession does."""

    def __init__(self, landing, effect):
        super().__init__(landing, effect)
        self.download_count = 0
        self.download_events = []
        self.download_started = None
        self.background_downloads = {}
        self.download_slots = asyncio.Semaphore(2)

    def take(self, download):
        StealthSession._on_download(self, download)

    def downloads_since(self, count):
        return StealthSession.downloads_since(self, count)


def _artifact(tmp_path, body=b"%PDF-1.4 engine", name="6cc31745-uuid"):
    engine_dir = tmp_path / "invpw-downloads-x" / "default"
    engine_dir.mkdir(parents=True, exist_ok=True)
    path = engine_dir / name
    path.write_bytes(body)
    return path


def test_a_download_the_engine_took_is_kept_and_its_copy_dropped(env, tmp_path):
    root, landing = env
    made = []

    async def blob_click(page):
        d = _EngineDownload(str(_artifact(tmp_path)), delay=0.1)
        made.append(d)
        page.session.take(d)

    s = _HearingSession(landing, blob_click)
    out = _download(s, x=1490, y=572)
    assert out["saved"] == str(root / "Resume.pdf")
    assert out["from"] == "the browser's download"
    assert out["url"] == "blob:https://employers.example/1"
    assert (root / "Resume.pdf").read_bytes() == b"%PDF-1.4 engine"
    assert made[0].deleted


def test_a_download_from_before_the_click_is_not_taken(env, tmp_path):
    root, landing = env

    async def nothing(page):
        pass

    s = _HearingSession(landing, nothing)
    s.take(_EngineDownload(str(_artifact(tmp_path))))
    with pytest.raises(RuntimeError, match="neither saved a file nor showed one"):
        _download(s, selector="#x", timeout_seconds=0.3)
    assert list(root.iterdir()) == []


def test_an_unnamed_engine_download_gets_an_extension_from_its_bytes(env, tmp_path):
    root, landing = env

    async def click(page):
        page.session.take(_EngineDownload(str(_artifact(tmp_path)), name=""))

    out = _download(_HearingSession(landing, click), selector="#dl")
    assert out["filename"] == "download.pdf" and out["mime"] == "application/pdf"


def _click_session(landing, engine, length=None):
    async def click(page):
        if length is not None:
            for listener in page.context.listeners:
                listener(_Response(engine.url, {"content-length": str(length)}, navigation=False))
        page.session.take(engine)
    return _HearingSession(landing, click)


@pytest.mark.parametrize("same_device", [True, False])
def test_engine_commit_never_replaces_and_only_copies_across_devices(env, tmp_path,
                                                                     monkeypatch, same_device):
    root, landing = env
    source = _artifact(tmp_path)
    original = source.stat()
    body = source.read_bytes()
    (root / "Resume.pdf").write_bytes(b"existing")
    if not same_device:
        monkeypatch.setattr(actions, "_same_device", lambda *_: False)
    monkeypatch.setattr(actions, "DOWNLOAD_MAX_BYTES", 4)
    engine = _EngineDownload(source)
    out = _download(_click_session(landing, engine), selector="#x", max_bytes=len(body))
    target = Path(out["saved"])
    assert target == root / "Resume (1).pdf" and (root / "Resume.pdf").read_bytes() == b"existing"
    assert target.read_bytes() == body and out["sha256"] == hashlib.sha256(body).hexdigest()
    assert os.path.samestat(original, target.stat()) == same_device
    assert target.stat().st_nlink == 1 and not source.exists() and engine.deleted
    if os.name == "posix":
        assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("explicit", [False, True])
def test_engine_size_refusal_reports_the_actual_limit_and_cleans_up(env, tmp_path, monkeypatch, explicit):
    root, landing = env
    monkeypatch.setenv("INVISIBLE_MCP_DOWNLOAD_MAX_BYTES", "32")
    monkeypatch.setattr(actions, "DOWNLOAD_MAX_BYTES", 4)
    source = _artifact(tmp_path)
    engine = _EngineDownload(source)
    with pytest.raises(RuntimeError, match=rf"{6 if explicit else 4}-byte limit; max_bytes.*32-byte ceiling"):
        _download(_click_session(landing, engine), selector="#dl", max_bytes=6 if explicit else None)
    assert engine.deleted and engine.cancelled and not source.exists() and not list(root.iterdir())


@pytest.mark.parametrize("limit", [0, -1, 33])
def test_invalid_size_is_refused_before_click(env, monkeypatch, limit):
    _, landing = env
    monkeypatch.setenv("INVISIBLE_MCP_DOWNLOAD_MAX_BYTES", "32")
    session = _Session(landing, None)
    with pytest.raises(ValueError, match="32-byte ceiling"):
        _download(session, selector="#dl", max_bytes=limit)
    assert session.page().clicks == []


@pytest.mark.parametrize("case", ["declared size", "declared space", "cross-device space", "truncated"])
def test_known_length_and_copy_space_are_checked_before_saving(env, tmp_path, monkeypatch, case):
    root, landing = env
    source = _artifact(tmp_path, b"123")
    engine = _EngineDownload(source, delay=0 if case == "truncated" else 60)
    monkeypatch.setenv("INVISIBLE_MCP_DOWNLOAD_RESERVE_BYTES", "10")
    monkeypatch.setattr(actions, "_free_bytes", lambda _: 12)
    if case == "cross-device space":
        monkeypatch.setattr(actions, "_same_device", lambda *_: False)
    length = {"declared size": 99, "declared space": 6, "cross-device space": None, "truncated": 5}[case]
    error = {"declared size": "8-byte limit", "truncated": "incomplete"}.get(case, "disk space")
    with pytest.raises(RuntimeError, match=error):
        _download(_click_session(landing, engine, length), selector="#dl", max_bytes=8, timeout_seconds=1)
    assert engine.cancelled and engine.deleted and not source.exists() and not list(root.iterdir())


async def test_slow_engine_handoff_status_and_idempotent_result(env, tmp_path, monkeypatch):
    root, landing = env
    monkeypatch.setenv(actions.FILE_HOST_ENV, "browser-box")
    source = _artifact(tmp_path)
    body = source.read_bytes()
    engine = _EngineDownload(source, delay=0.15)
    session = _click_session(landing, engine)
    hold = json.loads(await actions.download(session, "#dl", timeout_seconds=0.02))
    key = hold["download_id"]
    assert hold["status"] == "in_progress" and hold["bytes_so_far"] == len(body)
    assert hold["free_bytes"] > 0 and hold["max_bytes"] == 200 << 20
    assert hold["url"] == engine.url and "browser_download_status" in hold["notes"][0]
    assert "host" in hold and "fetch" not in hold and not list(root.iterdir())
    assert json.loads(await actions.download_status(session))["jobs"][0]["status"] == "in_progress"
    other = _HearingSession(landing, None)
    with pytest.raises(ValueError, match="unknown download_id"):
        await actions.download_status(other, key, cancel=True)
    for wait in [-1, 291]:
        with pytest.raises(ValueError, match="290"):
            await actions.download_status(session, key, wait)
    assert json.loads(await actions.download_status(session, key))["status"] == "in_progress"
    saved = await actions.download_status(session, key, 1)
    assert saved == await actions.download_status(session, key)
    out = json.loads(saved)
    assert out["saved"] == str(root / "Resume.pdf") and out["size"] == len(body)
    assert out["sha256"] == hashlib.sha256(body).hexdigest() and out["fetch"].startswith("scp ")
    assert json.loads(await actions.download_status(session))["jobs"][0]["status"] == "saved"


async def test_background_completion_only_closes_the_tab_from_its_click(env, tmp_path):
    _, landing = env
    engine = _EngineDownload(_artifact(tmp_path), delay=0.15)
    async def opens(page):
        page.session.extra.append(_Viewer(page.session, url=engine.url))
        page.session.take(engine)
    session = _HearingSession(landing, opens)
    key = json.loads(await actions.download(session, "#dl", timeout_seconds=0.02))["download_id"]
    unrelated = _Viewer(session, url="https://example.test/later")
    session.extra.append(unrelated)
    saved = json.loads(await actions.download_status(session, key, 1))
    assert session.extra == [unrelated] and saved["notes"] == ["closed the tab the file opened in"]


@pytest.mark.parametrize("cause", ["cancel", "growth", "space"])
async def test_partial_engine_file_is_removed_and_error_is_retained(env, tmp_path, monkeypatch, cause):
    root, landing = env
    source = _artifact(tmp_path, b"A")
    engine = _EngineDownload(source, delay=60)
    session = _click_session(landing, engine)
    monkeypatch.setenv("INVISIBLE_MCP_DOWNLOAD_RESERVE_BYTES", "10")
    key = json.loads(await actions.download(session, "#dl", max_bytes=4, timeout_seconds=0.02))["download_id"]
    if cause == "growth":
        source.write_bytes(b"ABCDE")
    elif cause == "space":
        monkeypatch.setattr(actions, "_free_bytes", lambda _: 9)
    error = {"cancel": "cancelled", "growth": "4-byte limit", "space": "10-byte reserve"}[cause]
    for _ in range(2):
        with pytest.raises(RuntimeError, match=error):
            await actions.download_status(session, key, 1, cancel=cause == "cancel")
    assert engine.deleted and engine.cancelled and not source.exists() and not list(root.iterdir())


async def test_large_declared_size_counts_only_space_still_needed(env, tmp_path, monkeypatch):
    _, landing = env
    gib = 1 << 30
    monkeypatch.setattr(actions, "_free_bytes", lambda _: 27 * gib)
    engine = _EngineDownload(_artifact(tmp_path), delay=60)
    session = _click_session(landing, engine, 10 * gib)
    pending = json.loads(await actions.download(session, "#dl", max_bytes=10 * gib, timeout_seconds=0.02))
    assert pending["max_bytes"] == 10 * gib
    with pytest.raises(RuntimeError, match="cancelled"):
        await actions.download_status(session, pending["download_id"], 1, cancel=True)
    engine = _EngineDownload(_artifact(tmp_path), delay=60)
    with pytest.raises(RuntimeError, match="insufficient disk space"):
        await actions.download(_click_session(landing, engine, 36 * gib), "#dl",
                               max_bytes=36 * gib, timeout_seconds=1)
    assert engine.cancelled


def test_the_engines_download_wins_over_the_response_beside_it(env, tmp_path):
    root, landing = env

    async def both(page):
        for fn in page.context.listeners:
            fn(_Response("https://bank.example/s.pdf",
                         {"content-type": "application/pdf",
                          "content-disposition": 'attachment; filename="s.pdf"'},
                         fails=True))
        page.session.take(_EngineDownload(str(_artifact(tmp_path)), name="s.pdf",
                                          url="https://bank.example/s.pdf"))

    out = _download(_HearingSession(landing, both), selector="#s")
    assert out["from"] == "the browser's download"
    assert (root / "s.pdf").read_bytes() == b"%PDF-1.4 engine"


@pytest.mark.parametrize("kind", ["failed", "empty"])
def test_a_failed_or_empty_engine_download_is_reported_not_kept(env, tmp_path, kind):
    root, landing = env

    async def click(page):
        if kind == "failed":
            d = _EngineDownload(str(_artifact(tmp_path)), failure="canceled")
        else:
            d = _EngineDownload(str(_artifact(tmp_path, body=b"")))
        page.session.take(d)

    with pytest.raises(RuntimeError, match="neither saved a file nor showed one") as exc:
        _download(_HearingSession(landing, click), selector="#x", timeout_seconds=0.4)
    assert ("canceled" if kind == "failed" else "empty") in str(exc.value)
    assert list(root.iterdir()) == []


class _GotoPage:
    def __init__(self, session, effect):
        self.session, self.effect, self.url = session, effect, "https://employers.example/c"

    async def goto(self, url, **kw):
        await self.effect(self)
        raise Error("Page.goto: Download is starting")


class _NavSession(_HearingSession):
    def __init__(self, effect):
        super().__init__(None, effect)
        self._page = _GotoPage(self, effect)

    def pages(self):
        return [self._page]

    def page(self):
        return self._page

def test_a_navigation_that_becomes_a_download_keeps_the_file(env, tmp_path):
    root, landing = env

    async def starts(page):
        page.session.take(_EngineDownload(
            str(_artifact(tmp_path)), name="resume.pdf",
            url="https://employers.example/api/resume/v2/download?id=1", delay=0.2))

    answer = asyncio.run(actions.navigate(
        _NavSession(starts), "https://employers.example/api/resume/v2/download?id=1"))
    head, body = answer.split("\n", 1)
    assert "answered with a file, not a page" in head
    assert "stayed on https://employers.example/c" in head
    out = json.loads(body)
    assert out["saved"] == str(root / "resume.pdf") and out["size"] == 15
    assert out["mime"] == "application/pdf"


def test_a_navigation_download_with_downloads_off_says_so(env, tmp_path):
    async def starts(page):
        page.session.take(_EngineDownload(str(_artifact(tmp_path))))

    with pytest.raises(RuntimeError, match="downloads are off"):
        asyncio.run(actions.navigate(_NavSession(starts), "https://x.example/f",
                                     env={actions.DOWNLOAD_DIRS_ENV: ""}))


def test_other_navigation_errors_still_raise(env):
    class Fails(_GotoPage):
        async def goto(self, url, **kw):
            raise Error("NS_ERROR_CONNECTION_REFUSED")

    s = _NavSession(None)
    s._page = Fails(s, None)
    with pytest.raises(Error, match="CONNECTION_REFUSED"):
        asyncio.run(actions.navigate(s, "https://x.example/"))


# --- against a real engine ---------------------------------------------------------

LATE_BLOB_PAGE = b"""<!doctype html><html><body>
<div style="position:relative;display:inline-block">
<button id="dl" style="padding:20px">Download resume</button>
<a id="hidden" download="Resume.pdf" style="position:absolute;width:0;height:0;overflow:hidden"></a>
</div>
<script>
document.getElementById('dl').addEventListener('click', async () => {
  const blob = await (await fetch('/api/download?id=1')).blob();
  const a = document.getElementById('hidden');
  a.href = URL.createObjectURL(blob);
  a.click();
});
</script></body></html>"""


# Indeed's candidate view, 2026-11-11 15:58Z: two anchors with blob hrefs and
# one filename, the first of them zero-size, and a layout that keeps moving.
MOVING_PAGE = b"""<!doctype html><html><body>
<div id="top"></div>
<a data-testid="dl-more" download="Resume.pdf" style="position:absolute;width:0;height:0;overflow:hidden">x</a>
<a data-testid="dl-inline" download="Resume.pdf" style="display:inline-block;padding:20px">Download resume</a>
<script>
fetch('/api/download?id=1').then(r => r.blob()).then(b => {
  for (const a of document.querySelectorAll('a')) a.href = URL.createObjectURL(b);
  document.title = 'ready';
});
</script></body></html>"""


@pytest.fixture(scope="module")
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            if self.path.startswith("/api/download"):
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Disposition", 'attachment; filename="resume.pdf"')
                body = PDF
            else:
                self.send_header("Content-Type", "text/html; charset=utf-8")
                body = MOVING_PAGE if self.path.startswith("/moving") else LATE_BLOB_PAGE
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d/" % srv.server_port
    srv.shutdown()
    srv.server_close()


@pytest.mark.e2e
def test_a_live_attachment_reports_bytes_before_the_server_finishes(root, monkeypatch):
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(root))
    release = threading.Event()
    prefix, tail = b"x" * (1 << 20), b"end"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            if self.path != "/file":
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b'<a id="dl" href="/file">Download</a>')
                return
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", "attachment; filename=held.bin")
            self.send_header("Content-Length", str(len(prefix) + len(tail)))
            self.end_headers()
            self.wfile.write(prefix)
            self.wfile.flush()
            if release.wait(30):
                self.wfile.write(tail)

        def log_message(self, *args):
            pass

    async def body(session):
        try:
            pending = json.loads(await actions.download(session, "#dl", timeout_seconds=2))
            key = pending["download_id"]
            async with asyncio.timeout(5):
                while not pending["bytes_so_far"]:
                    pending = json.loads(await actions.download_status(session, key, 0.1))
            assert pending["status"] == "in_progress" and not list(root.iterdir())
        finally:
            release.set()
        out = json.loads(await actions.download_status(session, key, 10))
        assert out["sha256"] == hashlib.sha256(prefix + tail).hexdigest()
        assert Path(out["saved"]).read_bytes() == prefix + tail

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        worker = threading.Thread(target=srv.serve_forever, daemon=True)
        worker.start()
        try:
            asyncio.run(_with_browser(f"http://127.0.0.1:{srv.server_port}/", body))
        finally:
            release.set()
            srv.shutdown()
            worker.join()


@pytest.mark.e2e
def test_a_blob_made_after_the_click_is_kept(site, root, monkeypatch):
    """FileSaver's pattern, Indeed's resume button: fetch, blob URL, synthetic
    click on a hidden anchor. It used to be the documented known limit."""
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(root))

    async def body(session):
        return json.loads(await actions.download(session, "#dl", timeout_seconds=20))

    out = asyncio.run(_with_browser(site, body))
    assert out["filename"] == "Resume.pdf" and out["from"] == "the browser's download"
    assert open(out["saved"], "rb").read() == PDF


@pytest.mark.e2e
def test_navigating_to_an_attachment_keeps_it(site, root, monkeypatch):
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(root))

    async def body(session):
        answer = await actions.navigate(session, site + "api/download?id=1")
        return answer, session.page().url

    answer, where = asyncio.run(_with_browser(site, body))
    head, out = answer.split("\n", 1)
    assert "answered with a file, not a page" in head and where == site
    out = json.loads(out)
    assert out["filename"] == "resume.pdf"
    assert open(out["saved"], "rb").read() == PDF


@pytest.mark.e2e
def test_two_blob_downloads_on_two_pages_are_both_kept(site, root, monkeypatch):
    """Every download in a session, not only the first. Reported from Indeed
    (2026-11-11 05:38Z) as a second download failing; the 15:58Z repro showed
    the real cause was a moved page (the tests below), but the guarantee is
    worth holding."""
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(root))

    async def body(session):
        first = json.loads(await actions.download(session, "#dl", timeout_seconds=20))
        await actions.navigate(session, site + "?candidate=2")
        second = json.loads(await actions.download(session, "#dl", timeout_seconds=20))
        return first, second

    first, second = asyncio.run(_with_browser(site + "?candidate=1", body))
    assert first["saved"] != second["saved"]
    assert first["url"] != second["url"]
    for out in (first, second):
        assert out["from"] == "the browser's download"
        assert open(out["saved"], "rb").read() == PDF


def test_a_point_on_no_link_says_the_page_moved_and_where_the_links_are():
    point = {"tag": "div", "cls": "css-1bs4oug", "text": "", "actionable": False}
    links = [{"text": "Download resume", "selector": "[data-testid='dl-inline']",
              "at": [1474, -185], "off_screen": True}]
    said = "; ".join(actions._aim_advice(point, links, 1474.0, 126.0))
    assert '(1474.0, 126.0) was on <div class="css-1bs4oug">, not a link or button' in said
    assert "Download resume at [1474, -185] (off screen), selector [data-testid='dl-inline']" in said
    assert actions._aim_advice({"tag": "a", "actionable": True}, [], 1, 2) == []


async def _ready(session):
    page = session.page()
    for _ in range(100):
        if await page.title() == "ready":
            return page
        await asyncio.sleep(0.05)
    raise AssertionError("the moving page never made its blobs")


@pytest.mark.e2e
def test_a_click_where_the_link_used_to_be_says_where_it_is_now(site, root, monkeypatch):
    """The snapshot's coordinates go stale when the page lays itself out
    again; the answer names what the point hit and the link's selector, and
    that selector then downloads."""
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(root))

    async def body(session):
        page = await _ready(session)
        box = await page.evaluate("""() => { const r = document.querySelector(
            "[data-testid='dl-inline']").getBoundingClientRect();
            return [r.left + r.width / 2, r.top + r.height / 2]; }""")
        await page.evaluate("""() => { document.getElementById('top').style.height = '400px'; }""")
        with pytest.raises(RuntimeError) as failed:
            await actions.download(session, x=box[0], y=box[1], timeout_seconds=3)
        out = json.loads(await actions.download(session, "[data-testid='dl-inline']",
                                                timeout_seconds=20))
        return str(failed.value), out

    message, out = asyncio.run(_with_browser(site + "moving", body))
    assert "not a link or button: the page moved" in message
    assert "selector [data-testid='dl-inline']" in message
    assert out["from"] == "the browser's download" and open(out["saved"], "rb").read() == PDF


@pytest.mark.e2e
def test_a_selector_whose_first_match_is_hidden_names_the_visible_one(site, root, monkeypatch):
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(root))

    async def body(session):
        await _ready(session)
        with pytest.raises(Exception) as failed:
            await actions.download(session, "a[href^='blob:']", timeout_seconds=5)
        return str(failed.value)

    message = asyncio.run(_with_browser(site + "moving", body))
    assert "download links on the page now: Download resume" in message
    assert "selector [data-testid='dl-inline']" in message
    assert "dl-more" not in message
