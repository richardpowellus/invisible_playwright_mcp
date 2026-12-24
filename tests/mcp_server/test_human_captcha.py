"""A puzzle answered from its picture: what is sent, and what is then clicked."""
from __future__ import annotations

import asyncio
import http.server
import io
import os
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from PIL import Image

from invisible_playwright_mcp.mcp import actions, human_captcha as human


def picture(colour, size=(300, 200)):
    return Image.new("RGB", size, colour)


def test_the_sheet_fits_the_service_and_every_cell_maps_back():
    for count in (1, 2, 5, 6, 24):
        page, layout = human.sheet([picture("red")] * count)
        assert max(page.size) <= human.MAX_SIDE
        columns, width, height = layout
        for index in range(count):
            middle = (index % columns * width + width / 2, index // columns * height + height / 2)
            assert human.chosen(middle, layout, count) == index
    with pytest.raises(RuntimeError, match="no candidate"):
        human.chosen((2.5 * layout[1], 0.5 * layout[2]), layout, 2)


def test_a_large_picture_is_scaled_and_says_by_how_much():
    noise = Image.frombytes("RGB", (1600, 1200), os.urandom(1600 * 1200 * 3))
    body, scale = human.encode(noise)
    assert len(body) <= human.MAX_BYTES and scale == 1000 / 1600
    assert Image.open(io.BytesIO(body)).size == (1000, 750)


def test_the_pointer_waits_off_the_puzzle_and_inside_the_window():
    view = {"width": 800, "height": 600}
    assert human.beside({"x": 100, "y": 50, "width": 300, "height": 200}, view) == (250, 44)
    assert human.beside({"x": 0, "y": 0, "width": 300, "height": 600}, view) == (306, 300)
    assert human.beside({"x": 0, "y": 0, "width": 800, "height": 600}, view) is None


def test_a_panel_with_nothing_drawn_is_blank():
    drawn = picture("white")
    drawn.paste("black", (0, 0, 40, 40))
    assert human.blank(picture("white")) and not human.blank(drawn)


def test_moved_ignores_a_focus_ring_and_sees_a_turned_object():
    before, ring, turned = picture("white"), picture("white"), picture("white")
    ring.paste("black", (0, 0, 40, 5))
    turned.paste("black", (100, 50, 140, 90))
    assert human.moved(before, ring) <= human._SAME < human.moved(before, turned)


@pytest.mark.parametrize(("options", "said"), [
    ({"instruction": "pick"}, "image_selector is required"),
    ({"image_selector": "#p"}, "instruction is required"),
    ({"image_selector": "#p", "instruction": "x" * 401}, "at most"),
    ({"image_selector": "#p", "instruction": "x", "module": "common"}, "apply only to image"),
    ({"image_selector": "#p", "instruction": "x", "next_selector": " "}, "must not be empty"),
    ({"image_selector": "#p", "instruction": "x", "next_selector": "#n", "drag": True}, "pass one"),
])
async def test_bad_arguments_refuse_before_the_page_is_touched(monkeypatch, options, said):
    monkeypatch.setenv(human.KEY_ENV, "key")
    with pytest.raises(ValueError, match=said):
        await actions.solve_captcha(None, kind="human", **options)


async def test_human_mode_needs_its_own_key_and_not_capsolvers(monkeypatch):
    monkeypatch.delenv(human.KEY_ENV, raising=False)
    monkeypatch.setenv("CAPSOLVER_API_KEY", "key")
    with pytest.raises(ValueError, match=human.KEY_ENV):
        await actions.solve_captcha(None, kind="human", image_selector="#p", instruction="x")
    with pytest.raises(ValueError, match="only to kind='human'"):
        await actions.solve_captcha(None, input_selector="#i", instruction="x")


@pytest.mark.parametrize(("callback", "threw", "said"), [
    ("app.done", False, "callback app.done called."), ("app.done", True, "called and it threw"),
    (None, False, "no reachable callback")])
async def test_turnstile_says_what_the_token_reached(monkeypatch, callback, threw, said):
    async def solve(page):
        assert page == "the page"
        return SimpleNamespace(fields_filled=1, callback_called=callback, callback_threw=threw)

    module = ModuleType("invisible_playwright.recaptcha")
    module.solve_turnstile_async = solve
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setenv("CAPSOLVER_API_KEY", "key")
    session = SimpleNamespace(page=lambda: "the page")
    assert said in await actions.solve_captcha(session, kind="turnstile")
    with pytest.raises(ValueError, match="Turnstile detects its own frames"):
        await actions.solve_captcha(session, kind="turnstile", submit_selector="#s")


PUZZLE = """<!doctype html><style>body{margin:0;height:3000px}
#puzzle{position:absolute;left:60px;top:900px;width:300px;height:200px;background:#eee}
#thing{position:absolute;left:10px;top:80px;width:40px;height:40px;background:#c00}
#next{position:absolute;right:4px;bottom:4px;width:24px;height:24px;background:#fff}
#next:hover{background:#0c0}</style>
<div id="puzzle"><div id="thing"></div><button id="next">&gt;</button></div>
<button id="submit" style="position:absolute;top:1120px">Submit</button><script>
window.at = 0; window.clicks = []; window.sent = null;
const ask = new URLSearchParams(location.search);
const states = +(ask.get('states') || 5), slow = +(ask.get('slow') || 120);
next.onclick = e => { e.stopPropagation(); at = (at + 1) % states;
    // ?twin: the object is symmetric, so the third candidate looks like the first.
    const look = ask.has('twin') && at === 2 ? 0 : at;
    if (ask.has('blank')) thing.style.visibility = 'hidden';
    setTimeout(() => { thing.style.left = 10 + look * 45 + 'px'; thing.style.visibility = ''; }, slow); };
if (ask.has('spin')) setInterval(() => next.style.opacity = 1.2 - next.style.opacity, 90);
puzzle.onclick = e => { const r = puzzle.getBoundingClientRect();
    clicks.push([Math.round(e.clientX - r.left), Math.round(e.clientY - r.top), e.isTrusted]);
    // The next puzzle on the same background: 15% of the picture.
    if (ask.has('advance') && clicks.length >= +ask.get('advance')) thing.style.cssText = 'left:120px;top:110px;width:100px;height:90px';
    if (ask.has('close')) frameElement.remove();
    // A tile lit while the pointer is on it, and only then.
    if (ask.has('hover')) { puzzle.onmouseleave = () => puzzle.querySelectorAll('.lit').forEach(l => l.remove());
        puzzle.querySelectorAll('.lit').forEach(each => each.remove());
        const lit = document.createElement('b'); lit.className = 'lit'; puzzle.append(lit);
        const r = puzzle.getBoundingClientRect();
        lit.style.cssText = `position:absolute;pointer-events:none;background:#fc0;width:76px;height:76px;` +
            `left:${e.clientX - r.left - 38}px;top:${e.clientY - r.top - 38}px`; }
    // A selected tile dims a little beyond the mark's own neighbourhood.
    if (ask.has('dim')) { const d = document.createElement('i'); puzzle.append(d);
        d.style.cssText = `position:absolute;pointer-events:none;background:#99b;width:8px;height:240px;` +
            `left:${clicks.length * 60}px;top:0;height:200px`; } };
if (ask.has('drag')) { window.drops = []; let held = null;
    // A second, larger piece moves with the handle, as on a slider.
    const twin = document.createElement('i'); puzzle.append(twin);
    twin.style.cssText = 'position:absolute;left:0;top:140px;width:60px;height:60px;background:#06c';
    puzzle.addEventListener('mouseup', () => twin.style.left = '230px');
    thing.onmousedown = e => { held = [e.clientX, e.clientY]; e.preventDefault(); };
    onmousemove = e => { if (held) thing.style.transform =
        `translate(${e.clientX - held[0]}px, ${e.clientY - held[1]}px)`; };
    onmouseup = e => { if (!held) return; held = null; const r = puzzle.getBoundingClientRect();
        drops.push([Math.round(e.clientX - r.left), Math.round(e.clientY - r.top), e.isTrusted]); }; }
submit.onclick = e => { sent = [at, e.isTrusted]; };
</script>"""


class Rig:
    """One browser on the puzzle page, with a stand-in for 2Captcha."""

    def __init__(self, session, base):
        self.session, self.base, self.asked, self.give = session, base, [], None

    async def open(self, query="", height=600, framed=False):
        path = "/puzzle" + query
        if framed:
            path = "/framed?height=%d&src=%s" % (height, quote(path))
        await actions.navigate(self.session, self.base + path, "load")
        self.frame = ["#frame"] if framed else None
        self.page = await actions.frame_target(self.session, self.frame)

    async def solve(self, **more):
        return await actions.solve_captcha(self.session, **{
            "kind": "human", "image_selector": "#puzzle", "instruction": "Pick it.",
            "frame": self.frame, **more})


@pytest.fixture
async def rig(monkeypatch):
    from invisible_playwright_mcp.mcp.session import StealthSession

    class TwoCaptcha:
        def locate_points(self, image, instruction, **limits):
            made.asked.append((instruction, limits))
            return made.give(Image.open(io.BytesIO(image)))

    module = ModuleType("invisible_playwright.recaptcha")
    module.TwoCaptcha = TwoCaptcha
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setenv(human.KEY_ENV, "key")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            ask = parse_qs(urlsplit(self.path).query)
            body = PUZZLE
            if self.path == "/slow.png":
                time.sleep(8)
            if self.path.startswith("/framed"):
                body = ("<body>private words<iframe id='frame' src='%s' style='display:block;margin:30px;"
                        "width:700px;height:%spx'></iframe>" % (ask["src"][0], ask["height"][0]))
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    options = {"headless": True}
    if os.environ.get("STEALTHFOX_BINARY"):
        options["binary_path"] = os.environ["STEALTHFOX_BINARY"]
    session = StealthSession(**options)
    made = Rig(session, "http://127.0.0.1:%d" % httpd.server_port)
    try:
        await session.start()
        yield made
    finally:
        await session.close()
        httpd.shutdown()
        httpd.server_close()


browser = [pytest.mark.e2e, pytest.mark.skipif(
    sys.platform not in ("linux", "win32"), reason="engine supports Linux and Windows")]


def e2e(test):
    for mark in browser:
        test = mark(test)
    return test


def two(image):
    unit = image.width / 300
    return [(30 * unit, 100 * unit), (200 * unit, 40 * unit)]


@e2e
async def test_a_piece_is_dragged_to_its_place(rig):
    await rig.open("?drag=1")
    rig.give = two
    said = await rig.solve(drag=True, submit_selector="#submit")
    assert "The piece was dragged; submit clicked" in said
    x, y, trusted = (await rig.page.evaluate("() => drops"))[0]
    assert abs(x - 200) <= 2 and abs(y - 40) <= 2 and trusted
    assert rig.asked[-1][1]["min_clicks"] == rig.asked[-1][1]["max_clicks"] == 2
    rig.give = lambda image: two(image)[:1]
    with pytest.raises(RuntimeError, match="needs two points"):
        await rig.solve(drag=True)

    # Dropped, and then the look that follows a drag fails: it still landed.
    from invisible_playwright_mcp.mcp import actions as real

    async def landed(session, strokes):
        raise OSError("the page closed")

    kept, real.drag_path, rig.give = real.drag_path, landed, two
    try:
        with pytest.raises(RuntimeError, match="1 of 1 drags may have been made.*been accepted"):
            await rig.solve(drag=True)
    finally:
        real.drag_path = kept


def cell(number):
    """A click inside the numbered cell of a five-candidate sheet (3 x 2)."""
    return lambda image: [(image.width / 3 * ((number - 1) % 3 + 0.5),
                           image.height / 2 * ((number - 1) // 3 + 0.5))]


@e2e
@pytest.mark.parametrize("framed", [False, True])
async def test_points_are_clicked_where_they_were_picked(rig, framed):
    await rig.open(framed=framed)

    def answer(image):
        # The page rewrites its address meanwhile, and stays the same page.
        asyncio.run_coroutine_threadsafe(rig.page.evaluate(
            "() => history.replaceState(0, '', '#step2')"), loop).result(10)
        return two(image)

    loop, rig.give = asyncio.get_running_loop(), answer
    assert "2 points clicked; submit clicked" in await rig.solve(submit_selector="#submit")
    clicks = await rig.page.evaluate("() => clicks")
    assert [each[2] for each in clicks] == [True, True]
    for got, wanted in zip(clicks, ([30, 100], [200, 40])):
        assert abs(got[0] - wanted[0]) <= 2 and abs(got[1] - wanted[1]) <= 2


@e2e
@pytest.mark.parametrize("query", ["", "?slow=900", "?twin=1", "?blank=1&slow=1100"])
async def test_the_arrow_is_stepped_to_the_chosen_candidate(rig, monkeypatch, query):
    """Slow redraws included: the old picture seen twice is not the new one settled."""
    await rig.open(query)
    monkeypatch.setattr(human, "MAX_STATES", 5)
    # The arrow on screen, the puzzle's top cut off: looking scrolls the page.
    await rig.page.evaluate("() => scrollTo(0, 1000)")
    rig.give = cell(4)
    said = await rig.solve(submit_selector="#submit", next_selector="#next")
    assert "Picture 4 of 5 was chosen" in said
    assert await rig.page.evaluate("() => sent") == [3, True]
    assert rig.asked[-1][1] ["max_clicks"] == 1 and "Pick it." in rig.asked[-1][0]


@e2e
async def test_a_puzzle_replaced_during_the_answer_is_not_clicked(rig):
    await rig.open()
    rig.give = lambda image: [(image.width + 50, 5)]
    with pytest.raises(RuntimeError, match="outside the picture"):
        await rig.solve()

    loop = asyncio.get_running_loop()

    def swapped(image):
        # A tenth of the picture: well under what an animation is allowed.
        asyncio.run_coroutine_threadsafe(
            rig.page.evaluate("() => { thing.style.width = '150px'; }"), loop).result(10)
        return two(image)

    rig.give = swapped
    with pytest.raises(RuntimeError, match="puzzle changed; 0 of 2 points"):
        await rig.solve(submit_selector="#submit")
    assert await rig.page.evaluate("() => [clicks.length, sent]") == [0, None]


@e2e
async def test_a_puzzle_that_moves_at_the_last_moment_is_not_clicked_where_it_was(rig, monkeypatch):
    from invisible_playwright_mcp.mcp import masked

    await rig.open()
    asked, real = [], masked.guard_pixels

    async def late(session):
        # The guard before the click is the last thing that waits.
        if rig.asked and "uncovered" in asked:
            await rig.page.evaluate("() => { puzzle.style.left = '200px'; }")
        return await real(session)

    whole = human._Puzzle.uncovered

    async def uncovered(self, points):
        await whole(self, points)
        asked[:] = ["uncovered"] if len(points) == 1 else []

    rig.give = two
    monkeypatch.setattr(masked, "guard_pixels", late)
    monkeypatch.setattr(human._Puzzle, "uncovered", uncovered)
    with pytest.raises(RuntimeError, match="puzzle moved on the page; 0 of 2"):
        await rig.solve()
    assert await rig.page.evaluate("() => clicks.length") == 0


@e2e
async def test_a_page_opened_over_the_puzzle_is_neither_sent_nor_clicked(rig):
    await rig.open()
    loop, opened = asyncio.get_running_loop(), rig.session.page()

    async def another():
        page = await opened.context.new_page()
        await page.goto(rig.base + "/puzzle")

    def popup(image):
        asyncio.run_coroutine_threadsafe(another(), loop).result(20)
        return two(image)

    rig.give = popup
    with pytest.raises(RuntimeError, match="Another page opened.*0 of 2"):
        await rig.solve(submit_selector="#submit")
    assert await rig.session.page().evaluate("() => clicks.length") == 0


@e2e
async def test_clicking_stops_when_the_first_click_moves_the_puzzle_on(rig):
    await rig.open("?advance=1")
    rig.give = two
    with pytest.raises(RuntimeError, match="puzzle changed; 1 of 2"):
        await rig.solve(submit_selector="#submit")
    assert await rig.page.evaluate("() => [clicks.length, sent]") == [1, None]

    # And as strictly late in a long answer as early in it.
    await rig.open("?advance=6")
    rig.give = lambda image: [(x * image.width, y * image.height) for y in (.2, .5, .8) for x in (.1, .3, .7)]
    with pytest.raises(RuntimeError, match="puzzle changed; 6 of 9"):
        await rig.solve(submit_selector="#submit")

    # The same after the last click: nobody has answered what submit would send.
    await rig.open("?advance=1")
    rig.give = lambda image: two(image)[:1]
    assert "went away or was replaced" in await rig.solve(submit_selector="#submit")
    assert await rig.page.evaluate("() => [clicks.length, sent]") == [1, None]


@e2e
@pytest.mark.parametrize("query", ["?dim=1", "?hover=1"])
async def test_many_selected_tiles_are_not_taken_for_a_new_puzzle(rig, query):
    await rig.open(query)
    rig.give = lambda image: [(x * image.width, y * image.height)
                              for x, y in ((.1, .2), (.3, .8), (.5, .2), (.7, .8))]
    # Twice: the first leaves the pointer on a tile, which the second must not count.
    assert "4 points clicked; submit not clicked" in await rig.solve()
    assert "4 points clicked; submit clicked" in await rig.solve(submit_selector="#submit")


@e2e
async def test_a_little_motion_does_not_excuse_a_new_puzzle(rig):
    await rig.open("?spin=1")
    loop = asyncio.get_running_loop()

    def swapped(image):
        asyncio.run_coroutine_threadsafe(rig.page.evaluate(
            "() => { thing.style.width = '200px'; thing.style.height = '60px'; }"), loop).result(10)
        return two(image)

    rig.give = swapped
    with pytest.raises(RuntimeError, match="puzzle changed; 0 of 2"):
        await rig.solve()


@e2e
@pytest.mark.parametrize("arrow", [None, "#next"])
async def test_a_frame_that_vanishes_during_the_answer_is_not_a_dead_browser(rig, arrow):
    await rig.open(framed=True)
    loop = asyncio.get_running_loop()

    def vanish(image):
        asyncio.run_coroutine_threadsafe(rig.session.page().evaluate(
            "() => document.querySelector('#frame').remove()"), loop).result(10)
        return cell(2)(image) if arrow else two(image)

    rig.give = vanish
    # RuntimeError exactly: the engine's TargetClosedError would lose the browser.
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(rig.solve(next_selector=arrow), 60)
    await actions.navigate(rig.session, rig.base + "/puzzle", "load")


async def test_a_closed_target_ends_the_solve_only_when_the_page_is_closed():
    from invisible_playwright.async_api import Error, TargetClosedError

    async def closed():
        raise TargetClosedError("Target page, context or browser has been closed")

    async def fails(message):
        raise Error(message)

    def session(gone):
        return SimpleNamespace(page=lambda: SimpleNamespace(is_closed=lambda: gone))

    with pytest.raises(RuntimeError, match="frame went away"):
        await human._held(session(False), closed(), 5)
    with pytest.raises(RuntimeError, match="frame went away"):
        await human._held(session(False), fails("Locator.count: Frame was detached"), 5)
    with pytest.raises(Error, match="bad selector"):
        await human._held(session(False), fails("bad selector"), 5)
    with pytest.raises(TargetClosedError):
        await human._held(session(True), closed(), 5)
    with pytest.raises(RuntimeError, match="stopped answering"):
        await human._held(session(False), asyncio.sleep(30), 0.05)


@e2e
async def test_an_answer_that_was_clicked_is_said_whatever_follows(rig):
    rig.give = lambda image: two(image)[:1]
    await rig.open("?close=1", framed=True)
    rig.give = two
    with pytest.raises(RuntimeError, match="1 of 2 points may have been made.*may have been accepted"):
        await rig.solve()
    rig.give = lambda image: two(image)[:1]
    await rig.open("?close=1", framed=True)
    assert (await rig.solve(submit_selector="#submit")).startswith("1 point clicked; the puzzle then")
    await rig.open()
    assert "1 point clicked; submit was not clicked: submit_selector" in await rig.solve(
        submit_selector="#missing")
    kept, press = actions.click, "the action went out but did not reach the element"

    async def missed(session, selector, frame=None):
        raise RuntimeError(press)

    actions.click = missed
    try:
        await rig.open()
        said = await rig.solve(submit_selector="#submit")
    finally:
        actions.click = kept
    assert "1 point clicked; submit may have been clicked, so do not click it again: " + press in said


@e2e
async def test_nothing_is_sent_for_a_cut_off_puzzle_or_a_dead_arrow(rig):
    await rig.open(framed=True, height=150)
    with pytest.raises(ValueError, match="cut off"):
        await rig.solve()
    cover = """() => { const b = document.createElement('div'); b.id = 'banner'; document.body.append(b);
        b.style.cssText = 'position:fixed;left:0;right:0;top:0;height:100%;background:#fff'; }"""
    for page in (lambda: rig.page, rig.session.page):
        await rig.open(framed=True)
        await page().evaluate(cover)
        with pytest.raises(ValueError, match="div#banner lies over"):
            await rig.solve()
    # A picture that has not arrived, by its <img> and then by its look alone.
    for paint in ("puzzle.innerHTML = '<img src=/slow.png width=300 height=200>'", "puzzle.innerHTML = ''"):
        await rig.open()
        await rig.page.evaluate("() => { %s }" % paint)
        with pytest.raises(RuntimeError, match="not finished loading"):
            await rig.solve()
    # The puzzle in a shadow root, the banner outside it.
    await rig.open()
    await rig.page.evaluate("""() => { const host = document.createElement('section');
        document.body.append(host); host.attachShadow({mode: 'open'}).append(
            Object.assign(document.createElement('style'),
                          {textContent: document.querySelector('style').textContent}), puzzle); }""")
    await rig.page.evaluate(cover)
    with pytest.raises(ValueError, match="div#banner lies over"):
        await rig.solve()
    # Only its right-hand fifth.
    await rig.open()
    await rig.page.evaluate("""() => { const b = document.createElement('div'); b.id = 'chat';
        b.style.cssText = 'position:absolute;left:300px;top:900px;width:60px;height:200px;background:#fff';
        document.body.append(b); }""")
    with pytest.raises(ValueError, match="div#chat lies over"):
        await rig.solve()
    await rig.open()
    with pytest.raises(RuntimeError, match="did not change"):
        await rig.solve(next_selector="#thing")
    monkey, human.MAX_STATES = human.MAX_STATES, 3
    try:
        with pytest.raises(RuntimeError, match="come back round"):
            await rig.solve(next_selector="#next")
    finally:
        human.MAX_STATES = monkey
    human._BUDGET, budget = 20.0, human._BUDGET
    try:
        with pytest.raises(RuntimeError, match="no time for an answer"):
            await rig.solve(next_selector="#next")
    finally:
        human._BUDGET = budget
    assert not rig.asked
