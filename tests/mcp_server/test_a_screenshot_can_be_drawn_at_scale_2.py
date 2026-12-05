"""A screenshot at device scale 2, and of one element (fork-only).

screenshot.py draws the page through the autoconfig bridge's `snapshot`
command (WindowGlobalParent.drawSnapshot) at a scale the browser was not
opened with. The e2e test is the property that makes it acceptable: the
picture is twice the size, and the page saw nothing - the same
devicePixelRatio, no resize, no resolution media-query change, no scroll.
"""
from __future__ import annotations

import asyncio
import base64
import http.server
import os
import struct
import sys
import threading
import zlib

import pytest

from invisible_playwright_mcp.mcp import actions, passkeys, screenshot, server
from invisible_playwright_mcp.mcp.session import StealthSession
from invisible_playwright_mcp.mcp.work import Work


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    return struct.unpack(">II", data[16:24])


def png_pixel(data: bytes, x: int, y: int) -> tuple[int, ...]:
    """One pixel of an 8-bit RGB or RGBA PNG, every filter type undone."""
    width, height = png_size(data)
    depth, colour = data[24], data[25]
    assert depth == 8 and colour in (2, 6), (depth, colour)
    channels = 3 if colour == 2 else 4
    pos, idat = 8, b""
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        if kind == b"IDAT":
            idat += data[pos + 8:pos + 8 + length]
        pos += 12 + length
    raw = zlib.decompress(idat)
    stride = width * channels
    prev = bytearray(stride)
    for row in range(y + 1):
        start = row * (stride + 1)
        kind, line = raw[start], bytearray(raw[start + 1:start + 1 + stride])
        for i in range(stride):
            a = line[i - channels] if i >= channels else 0
            b = prev[i]
            c = prev[i - channels] if i >= channels else 0
            if kind == 1:
                line[i] = (line[i] + a) & 255
            elif kind == 2:
                line[i] = (line[i] + b) & 255
            elif kind == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
    return tuple(prev[x * channels:x * channels + 3])


# --- unit ------------------------------------------------------------------


@pytest.mark.parametrize("bad", [0.5, 4.5, 0, -2, "2", True, None])
def test_a_scale_outside_one_to_four_is_refused(bad):
    with pytest.raises(ValueError, match="refused"):
        screenshot.check_scale(bad)


def test_a_scale_inside_the_range_is_taken():
    assert screenshot.check_scale(2) == 2.0
    assert screenshot.check_scale(1.5) == 1.5


@pytest.mark.parametrize("width,height,scale", [
    (0, 100, 2), (100, 0, 2), (20000, 10, 2), (16000, 16000, 2)])
def test_a_size_the_engine_cannot_draw_is_refused(width, height, scale):
    with pytest.raises(ValueError, match="refused"):
        screenshot.check_size(width, height, scale)


async def test_a_browser_without_the_bridge_says_so():
    with pytest.raises(ValueError, match="autoconfig bridge"):
        await screenshot.draw(None, "https://example.com/", None, 2.0)


class FakeChannel:
    def __init__(self, directory):
        self.directory = str(directory)
        self.calls = []

    async def call(self, op, timeout=10.0, **args):
        self.calls.append((op, args))
        with open(os.path.join(self.directory, "000000000001.png.b64"), "w") as fh:
            fh.write(base64.b64encode(b"\x89PNG-bytes").decode())
        return {"width": 2, "height": 2, "file": "000000000001.png.b64"}


async def test_the_picture_is_read_from_the_channel_and_removed(tmp_path):
    channel = FakeChannel(tmp_path)
    data = await screenshot.draw(channel, "https://example.com/", {"x": 1, "y": 2, "width": 3, "height": 4}, 2.0)
    assert data == b"\x89PNG-bytes"
    assert channel.calls == [("snapshot", {"url": "https://example.com/",
                                           "rect": {"x": 1, "y": 2, "width": 3, "height": 4}, "scale": 2.0})]
    assert os.listdir(tmp_path) == []


async def test_a_clip_cannot_be_combined_with_scale_or_selector():
    with pytest.raises(ValueError, match="clip cannot"):
        await actions.screenshot_png(object(), clip={"x": 0, "y": 0, "width": 1, "height": 1}, scale=2)


def test_the_bridge_draws_and_never_touches_the_ratio_the_page_reads():
    assert "drawSnapshot(rect, cmd.scale" in passkeys.CFG_SOURCE
    for forbidden in ("overrideDPPX", "fullZoom", "layout.css.devPixelsPerPx"):
        assert forbidden not in passkeys.CFG_SOURCE


# --- e2e -------------------------------------------------------------------


PAGE = b"""<!doctype html><meta charset=utf-8><title>Scale</title>
<style>body{margin:0;font:16px sans-serif}
#top{height:40px;background:#0000ff}
#card{position:absolute;left:30px;top:1500px;width:200px;height:100px;background:#ff0000}
#tall{height:3000px}</style>
<div id=top>Heading &mdash; 26 of 26</div><div id=card></div><div id=tall></div>
<script>
window.__seen = {resize: 0, media: 0, dpr: devicePixelRatio};
addEventListener('resize', () => window.__seen.resize++);
for (const q of ['(resolution: 1dppx)', '(min-resolution: 1.5dppx)', '(min-resolution: 2dppx)'])
  matchMedia(q).addEventListener('change', () => window.__seen.media++);
</script>"""


@pytest.fixture
def scale_site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *_args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://localhost:%d/" % httpd.server_port
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


@pytest.mark.e2e
@pytest.mark.skipif(sys.platform not in ("linux", "win32"),
                    reason="the engine supports Linux and Windows, not darwin")
async def test_a_scale_2_shot_is_twice_the_size_and_the_page_sees_nothing(scale_site, tmp_path, monkeypatch):
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(tmp_path))
    monkeypatch.setenv(passkeys.ENGINE_ROOT_ENV, str(tmp_path / "engines"))
    work = Work("scale-e2e")
    monkeypatch.setattr(server, "owners", None)
    monkeypatch.setattr(server, "work", work)
    options = {"headless": True}
    if os.environ.get("STEALTHFOX_BINARY"):
        options["binary_path"] = os.environ["STEALTHFOX_BINARY"]
    session = StealthSession(**options)
    await session.start()
    work._open["main"] = session
    try:
        async with asyncio.timeout(180):
            assert session.passkeys is not None, "launched without the bridge"
            await server.browser_navigate(scale_site, wait_until="load")
            page = session.page()
            view = await page.evaluate("() => [innerWidth, innerHeight, devicePixelRatio]")
            width, height, dpr = view

            plain = (await server.browser_take_screenshot()).data
            assert png_size(plain) == (round(width * dpr), round(height * dpr))

            sharp = (await server.browser_take_screenshot(scale=2)).data
            # innerWidth/innerHeight are the viewport rounded down; drawSnapshot
            # draws the visible viewport itself, which can be part of a CSS
            # pixel larger (measured: 731 drawn against innerHeight 730).
            got_w, got_h = png_size(sharp)
            assert abs(got_w - width * 2) <= 2 and abs(got_h - height * 2) <= 2, (got_w, got_h, view)
            # The heading band is blue in the 2x picture too, at twice the depth.
            assert png_pixel(sharp, 10, 70) == (0, 0, 255)

            card = (await server.browser_take_screenshot(scale=2, selector="#card")).data
            assert png_size(card) == (400, 200)
            assert png_pixel(card, 200, 100) == (255, 0, 0)

            card_1x = (await server.browser_take_screenshot(selector="#card")).data
            assert png_size(card_1x) == (round(200 * dpr), round(100 * dpr))

            seen = await page.evaluate("() => [window.__seen, devicePixelRatio, scrollY]")
            assert seen[0] == {"resize": 0, "media": 0, "dpr": dpr}, seen
            assert seen[1] == dpr
            # The element below the fold was drawn without scrolling to it.
            assert seen[2] == 0

            with pytest.raises(ValueError, match="matches 0 elements"):
                await server.browser_take_screenshot(scale=2, selector="#missing")
    finally:
        await session.close()
