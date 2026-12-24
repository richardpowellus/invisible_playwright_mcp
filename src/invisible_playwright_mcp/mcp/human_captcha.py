"""A puzzle answered by somebody looking at its picture (fork-only).

2026-12-24: signing in to Uber Freight met Arkose's rotate-the-object puzzle,
and `browser_solve_captcha` knew only typed text and reCAPTCHA. A token from a
service does not fit Arkose: the page's completion callback lives in the
closure given to `enforcement.setConfig`, and the puzzle is bound to this
browser's session and address. hCaptcha has no token service left at all. What
both have is a picture and an instruction, so the picture goes to 2Captcha,
where a human always solves it (confirmed by phone with the service, 2026-12-24),
the answer comes back as points, and the points are clicked here with the real
pointer.

`next_selector` is for the puzzles that show one candidate at a time behind an
arrow. Every candidate is photographed by going once round, they are sent as
one numbered sheet, and the arrow is then clicked to the chosen one.

`drag` is for "drag the piece to where it belongs", which hCaptcha served on
its own demo the same day: two points come back, and the first is dragged to
the second.
"""
from __future__ import annotations

import asyncio
import functools
import io
import math
import os

KEY_ENV = "TWOCAPTCHA_API_KEY"
MAX_STATES = 24
MAX_INSTRUCTION = 400
#: 2Captcha's CoordinatesTask limits (1000px a side, 600 kB).
MAX_SIDE = 1000
MAX_BYTES = 600_000
#: A pixel moved when a channel differs by more than this...
_PIXEL = 24
#: ...and two pictures are the same below this share of moved pixels. An arrow
#: inside the picture keeps a focus ring after its first click, which is 0.2%
#: of a 300px puzzle.
_SAME = 0.004
#: A picture that moves by itself may differ by this many times what it was
#: seen to move, and never by more than the ceiling.
_MOTION, _SWAPPED = 3.0, 0.35
#: What one click may change away from its own mark: the rest of a selected
#: tile, a button whose label changes with the first answer.
_MARKED = 0.05
#: The whole call. The route in front of this server gives up at 300 seconds,
#: and an answer nobody receives has still been paid for.
_BUDGET = 240.0
_ASK_MOST, _ASK_LEAST = 180.0, 20.0
#: Still for this long is settled. After the first arrow click it is watched for
#: longer, to learn how long this puzzle leaves its panel empty between two.
_STILL, _FIRST, _SETTLE = 0.7, 2.5, 5.0
_DRAG = (" Click exactly TWO points: first the middle of the piece to move, then the middle of "
         "the place it belongs.")

# Not the address: a one-page form may rewrite that and stay the same document.
_IDENTITY_JS = "el => ({connected: el.isConnected, origin: performance.timeOrigin})"
_VIEW_JS = """() => ({x: window.scrollX, y: window.scrollY,
    width: window.innerWidth, height: window.innerHeight})"""
# What lies on top of the element at any of `points` (window coordinates, as is
# `box`, the element's own), or null. An ancestor is behind it, not on top. A
# layer that lets the pointer through is not seen: no hit test reports one.
_COVER_JS = """(el, {box, points}) => {
    const at = el.getBoundingClientRect();
    // Outward through every shadow root: inside one, what lies over it is unseen.
    for (let inner = el, root = el.getRootNode(); ; inner = root.host, root = inner.getRootNode()) {
        for (const [x, y] of points) {
            const hit = root.elementFromPoint(x - box.x + at.x, y - box.y + at.y);
            if (!hit && !root.host) return 'something';
            if (hit && !inner.contains(hit) && !hit.contains(inner))
                return hit.tagName.toLowerCase() + (hit.id ? '#' + hit.id : '');
        }
        if (!root.host) return null;
    }
}"""
_LOADED_JS = "el => [el, ...el.querySelectorAll('img')].every(e => e.tagName !== 'IMG' || e.complete)"
# How much of the element is on screen after every enclosing frame, scrolling
# box and the window have cut it, which a bounding box does not say. The part
# that is cut would photograph as whatever the page shows there.
_SHOWN_JS = """el => new Promise(done => {
    const seen = new IntersectionObserver(entries => {
        seen.disconnect(); done(entries[entries.length - 1].intersectionRatio); });
    seen.observe(el);
    setTimeout(() => { seen.disconnect(); done(0); }, 2000);
})"""


#: A look takes a third of a second; a click may wait 15 for its target.
_READ, _PRESS = 10.0, 20.0


async def _held(session, work, seconds):
    """`work` on a frame that may vanish under it, which a challenge's does the
    moment it is satisfied. Such a read hangs or says the TARGET closed (14 and
    18 of 32, actions._frame_secret_values), and the server takes the second for
    a dead browser and forgets it, login and all."""
    from invisible_playwright.async_api import Error, TargetClosedError

    try:
        return await asyncio.wait_for(work, seconds)
    except asyncio.TimeoutError:
        pass
    except Error as error:
        # The same event has a third face: a plain Error, "Frame was detached".
        gone = isinstance(error, TargetClosedError) or "detached" in str(error)
        if not gone or session.page().is_closed():
            raise
    raise RuntimeError("The puzzle's frame went away or stopped answering")


def _bounded(method):
    @functools.wraps(method)
    async def held(self):
        return await _held(self.session, method(self), _READ)
    return held


def _load(png: bytes):
    from PIL import Image

    return Image.open(io.BytesIO(png)).convert("RGB")


def moved(one, two) -> float:
    """The share of pixels that differ between two pictures, 0 to 1."""
    from PIL import ImageChops

    if one.size != two.size:
        return 1.0
    bands = ImageChops.difference(one, two).split()
    most = ImageChops.lighter(ImageChops.lighter(bands[0], bands[1]), bands[2])
    return sum(most.histogram()[_PIXEL + 1:]) / (one.width * one.height)


def beside(box: dict, view: dict) -> tuple[float, float] | None:
    """A point in the window just off `box`, or None when it fills the window."""
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    for spot in ((x, box["y"] - 6), (box["x"] - 6, y), (box["x"] + box["width"] + 6, y),
                 (x, box["y"] + box["height"] + 6)):
        if 0 < spot[0] < view["width"] and 0 < spot[1] < view["height"]:
            return spot
    return None


def blank(image) -> bool:
    """One colour all over: a panel whose canvas or background is not drawn yet,
    which no attribute of the element says."""
    colours = image.getcolors(image.width * image.height)
    return max(count for count, _ in colours) >= 0.995 * image.width * image.height


def without(image, points: list):
    """The picture with the neighbourhood of each point blanked."""
    from PIL import ImageDraw

    image, reach = image.copy(), 0.2 * min(image.size)
    draw = ImageDraw.Draw(image)
    for x, y in points:
        draw.rectangle((x - reach, y - reach, x + reach, y + reach), fill="black")
    return image


def encode(image) -> tuple[bytes, float]:
    """A JPEG inside 2Captcha's limits, and the scale it was drawn at."""
    scale = min(1.0, MAX_SIDE / max(image.size))
    if scale < 1.0:
        image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
    for quality in (92, 80, 65, 45):
        out = io.BytesIO()
        image.save(out, "JPEG", quality=quality)
        if out.tell() <= MAX_BYTES:
            break
    return out.getvalue(), scale


def sheet(images: list):
    """The candidates on one numbered sheet, and (columns, cell width, cell height)."""
    from PIL import Image, ImageDraw, ImageFont

    columns = math.ceil(math.sqrt(len(images)))
    rows = math.ceil(len(images) / columns)
    gap, label = 6, 24
    width, height = images[0].size
    scale = min(1.0, (MAX_SIDE / columns - gap) / width, (MAX_SIDE / rows - gap - label) / height)
    tile = (max(1, int(width * scale)), max(1, int(height * scale)))
    cell = (tile[0] + gap, tile[1] + gap + label)
    canvas = Image.new("RGB", (cell[0] * columns, cell[1] * rows), "white")
    draw, font = ImageDraw.Draw(canvas), ImageFont.load_default(20)
    for index, image in enumerate(images):
        left, top = index % columns * cell[0], index // columns * cell[1]
        draw.text((left + 6, top), str(index + 1), fill="black", font=font)
        canvas.paste(image.resize(tile), (left + gap // 2, top + label))
        draw.rectangle((left, top, left + cell[0] - 1, top + cell[1] - 1), outline="black")
    return canvas, (columns, *cell)


def chosen(point: tuple[float, float], layout: tuple[int, int, int], count: int) -> int:
    """Which candidate, from 0, a point on the sheet falls in."""
    columns, width, height = layout
    column, row = int(point[0] // width), int(point[1] // height)
    index = row * columns + column
    if not 0 <= column < columns or not 0 <= index < count:
        raise RuntimeError("The answer points at no candidate; nothing was submitted")
    return index


class _Puzzle:
    """The one element that is the puzzle, looked up afresh at every step."""

    def __init__(self, session, target, selector: str):
        self.session, self.target, self.locator = session, target, target.locator(selector)
        self.identity = self.box = None
        self.page, self.still = session.page(), _STILL

    @_bounded
    async def place(self):
        """Refuse unless it is the same element, all of it on screen; refresh `box`."""
        self.on_top()
        if await self.locator.count() != 1:
            raise ValueError("image_selector must match exactly one element")
        if self.identity is None:
            await self.locator.scroll_into_view_if_needed()
        identity = await self.locator.evaluate(_IDENTITY_JS)
        self.identity = self.identity or identity
        if identity != self.identity or not identity["connected"]:
            raise RuntimeError("The puzzle's document changed; nothing more was clicked")
        box = await self.locator.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            raise ValueError("The puzzle is not visible")
        if await self.locator.evaluate(_SHOWN_JS) < 0.99:
            raise ValueError("Part of the puzzle is cut off, so the picture would show the page "
                             "around it; give a smaller image_selector or use browser_set_viewport")
        self.box = box
        await self.uncovered([[box["x"] + box["width"] * (column + 0.5) / 9,
                               box["y"] + box["height"] * (row + 0.5) / 9]
                              for row in range(9) for column in range(9)])

    def on_top(self):
        """The pictures and the pointer go to the session's current page, which a
        popup or a new tab becomes."""
        if self.session.page() is not self.page:
            raise RuntimeError("Another page opened over the puzzle's; close it first")

    async def uncovered(self, points: list):
        """Refuse when a banner or a widget lies over the puzzle at any of `points`."""
        element, box, frame = self.locator, self.box, self.target
        while True:
            over = await element.evaluate(_COVER_JS, {"box": box, "points": points})
            if over:
                raise ValueError("%s lies over the puzzle: close it, or give the image_selector "
                                 "of an element that contains both" % over)
            if getattr(frame, "parent_frame", None) is None:
                return
            element, frame = await frame.frame_element(), frame.parent_frame
            box = await element.bounding_box()

    @_bounded
    async def look(self):
        """Its picture; `box` is then where that picture sits in the viewport."""
        from .actions import _read, screenshot_png

        await self.place()
        view = await _read(self.session.page(), _VIEW_JS)
        png = await screenshot_png(self.session, clip={
            **self.box, "x": self.box["x"] + view["x"], "y": self.box["y"] + view["y"]})
        self.on_top()
        return await asyncio.to_thread(_load, png)

    async def settled(self, unlike=None):
        """The picture once it is loaded and still, and once it differs from `unlike`."""
        clock = asyncio.get_running_loop().time
        deadline = clock() + _SETTLE + self.still
        last, since = await self.look(), clock()
        while True:
            await asyncio.sleep(0.2)
            now = await self.look()
            loaded = (await _held(self.session, self.locator.evaluate(_LOADED_JS), _READ)
                      and not blank(now))
            if not loaded or moved(last, now) > _SAME:
                last, since = now, clock()
            new = unlike is None or moved(unlike, now) > _SAME
            if new and clock() - since >= self.still:
                return now
            if clock() > deadline:
                if not loaded:
                    raise RuntimeError("The puzzle has not finished loading; nothing was sent or "
                                       "submitted")
                if not new:
                    raise RuntimeError("next_selector was clicked and the picture did not change; "
                                       "nothing was sent or submitted")
                return now


async def _tour(puzzle: _Puzzle, step, started: float) -> list:
    """Every candidate, once each, ending on the SECOND one.

    One picture like the first is not yet the first: a symmetric object looks
    the same half way round. It is, when the one after it is the second.
    """
    images = [await puzzle.settled()]
    clock = asyncio.get_running_loop().time
    # The first again, and the one after it, are two more than there are.
    while len(images) <= MAX_STATES + 1:
        # Stepping to the answer takes at most as long again as going round did.
        spent = clock() - started
        if _BUDGET - 2 * spent < _ASK_LEAST:
            raise RuntimeError("Going round took %d seconds, which leaves no time for an answer; "
                               "nothing was sent" % spent)
        await step()
        if len(images) == 1:
            puzzle.still, clicked = _FIRST, clock()
        now = await puzzle.settled(unlike=images[-1])
        if len(images) == 1:
            puzzle.still = max(_STILL, 1.5 * (clock() - clicked - _FIRST))
        if len(images) > 2 and moved(images[0], images[-1]) <= _SAME and moved(images[1], now) <= _SAME:
            return images[:-1]
        images.append(now)
    raise RuntimeError("next_selector did not come back round to the first picture in %d "
                       "clicks; nothing was sent" % (MAX_STATES + 1))


async def _ask(image, instruction: str, **limits) -> list[tuple[float, float]]:
    """Where to click, in `image`'s own pixels."""
    from invisible_playwright.recaptcha import TwoCaptcha

    def work():
        body, scale = encode(image)
        return [(x / scale, y / scale) for x, y in TwoCaptcha().locate_points(body, instruction, **limits)]

    points = await asyncio.to_thread(work)
    if any(not (0 <= x <= image.width and 0 <= y <= image.height) for x, y in points):
        raise RuntimeError("The answer lies outside the picture; nothing was clicked")
    return points


async def solve(session, image_selector, instruction, next_selector=None,
                submit_selector=None, frame=None, drag=False) -> str:
    from .actions import _read, click, drag_path, frame_target
    from .masked import guard_pixels

    if not os.environ.get(KEY_ENV, "").strip():
        raise ValueError(KEY_ENV + " is not provisioned to the server")
    for name, value in (("image_selector", image_selector), ("instruction", instruction)):
        if not value or not value.strip():
            raise ValueError(name + " is required for a human-solved puzzle")
    for name, value in (("next_selector", next_selector), ("submit_selector", submit_selector)):
        if value is not None and not value.strip():
            raise ValueError(name + " must not be empty")
    if drag and next_selector is not None:
        raise ValueError("drag and next_selector are different kinds of puzzle; pass one")
    if len(instruction) > MAX_INSTRUCTION:
        raise ValueError("instruction must be at most %d characters" % MAX_INSTRUCTION)

    clock = asyncio.get_running_loop().time
    started = clock()
    target = await _held(session, frame_target(session, frame), _READ)
    if next_selector is not None and await _held(
            session, target.locator(next_selector).count(), _READ) != 1:
        raise ValueError("next_selector must match exactly one element")
    puzzle = _Puzzle(session, target, image_selector)

    if next_selector is not None:
        async def step():
            await _held(session, click(session, next_selector, frame=frame), _PRESS)

        # In view and hovered first, so an arrow that lights up under the pointer looks the
        # same in the first picture as in the one that comes back round.
        await puzzle.place()
        await _held(session, target.locator(next_selector).hover(), _PRESS)
        images = await _tour(puzzle, step, started)
        left = max(_ASK_LEAST, min(_ASK_MOST, _BUDGET - 2 * (clock() - started)))
        page, layout = await asyncio.to_thread(sheet, images)
        points = await _ask(page, instruction.strip() + " Click the ONE numbered picture that is right.",
                            max_clicks=1, timeout=left)
        index = chosen(points[0], layout, len(images))
        at = 1
        if moved(images[at], await puzzle.look()) > _SAME:
            raise RuntimeError("The puzzle changed during solving; nothing was submitted")
        while at != index:
            before, at = images[at], (at + 1) % len(images)
            await step()
            if moved(images[at], await puzzle.settled(unlike=before)) > _SAME:
                raise RuntimeError("The puzzle changed while stepping to the answer; nothing was submitted")
        said = "Picture %d of %d was chosen and is showing" % (index + 1, len(images))
    else:
        # An earlier solve leaves the pointer on a tile, lit; it would go dark later
        # and look like a change.
        await puzzle.place()
        aside = beside(puzzle.box, await _read(puzzle.page, _VIEW_JS))
        if aside:
            await puzzle.page.mouse.move(*aside, steps=12)
        image = await puzzle.settled()
        # Only a picture already moving may have moved by the time the answer is back.
        motion = 0.0
        for _ in range(3):
            motion = max(motion, moved(image, await puzzle.look()))
            await asyncio.sleep(0.2)
        limit = _SAME if motion <= _SAME else min(_SWAPPED, _MOTION * motion)
        left = min(_ASK_MOST, _BUDGET - 2 * (clock() - started))
        if drag:
            points = await _ask(image, instruction.strip() + _DRAG, min_clicks=2, max_clicks=2,
                                timeout=left)
            if len(points) != 2:
                raise RuntimeError("A drag needs two points and %d came back; nothing was dragged"
                                   % len(points))
            strokes = [points]
        else:
            points = await _ask(image, instruction, timeout=left)
            strokes = [[point] for point in points]
        kind = "drag" if drag else "point"

        def changed(now, before, made):
            """Against the look just before the last stroke, so what one stroke
            may change is allowed once and never adds up."""
            if not made:
                return moved(before, now) > limit
            # Two strokes: the pointer left the one before, and its highlight with it.
            stroke = [point for each in made[-2:] for point in each]
            # A drag carries a piece of any size along, or a second one with a handle.
            return moved(without(before, stroke), without(now, stroke)) > (
                _SWAPPED if drag else limit + _MARKED)

        before, made = image, []

        for done, stroke in enumerate(strokes):
            sent = done
            try:
                if clock() - started > _BUDGET:
                    raise RuntimeError("Out of time")
                now = await puzzle.look()
                if changed(now, before, made):
                    raise RuntimeError("The puzzle changed")
                before, made = now, [*made, stroke]
                box = puzzle.box
                path = [[box["x"] + x * box["width"] / image.width,
                         box["y"] + y * box["height"] / image.height] for x, y in stroke]
                await _held(session, puzzle.uncovered(path), _READ)
                await guard_pixels(session)
                puzzle.on_top()
                # The cover check follows the element, the pointer does not.
                now_at = await _held(session, puzzle.locator.bounding_box(), _READ)
                if not now_at or any(abs(now_at[side] - box[side]) > 1 for side in box):
                    raise RuntimeError("The puzzle moved on the page")
                # From here it may land even if what follows raises.
                sent = done + 1
                if drag:
                    await drag_path(session, [path])
                else:
                    await puzzle.page.mouse.click(*path[0])
                    await asyncio.sleep(0.3)
            except Exception as error:  # noqa: BLE001 - a frame that closed raises whatever it likes
                raise RuntimeError(
                    "%s; %d of %d %ss may have been made and nothing was submitted. Snapshot before "
                    "solving again%s" % (str(error).split("\n")[0].split(";")[0], sent, len(strokes),
                                         kind, ": it may have been accepted" if sent else "")) from None
        said = ("The piece was dragged" if drag else
                "%d point%s clicked" % (len(points), "" if len(points) == 1 else "s"))
        try:
            gone = changed(await puzzle.look(), before, made)
        except Exception:  # noqa: BLE001 - a frame that closed raises whatever it likes
            gone = True
        if gone:
            return (said + "; the puzzle then went away or was replaced, so submit was not "
                    "clicked. Do not solve again before a snapshot: it may have been accepted.")

    submitted = "not clicked"
    if submit_selector is not None:
        submitted = "was not clicked"
        try:
            target = await _held(session, frame_target(session, frame), _READ)
            if await _held(session, target.locator(submit_selector).count(), _READ) != 1:
                raise ValueError("submit_selector does not match exactly one element now")
            # From here the press may land even if the page then takes the frame away.
            submitted = "may have been clicked, so do not click it again"
            await _held(session, click(session, submit_selector, frame=frame), _PRESS)
        except Exception as error:  # noqa: BLE001 - the answer is in; losing `said` would buy it again
            return "%s; submit %s: %s. Snapshot to check the page." % (
                said, submitted, str(error).split("\n")[0][:200])
        submitted = "clicked"
    return ("%s; submit %s. The challenge was not confirmed, and it may show another puzzle: "
            "snapshot to check the page." % (said, submitted))
