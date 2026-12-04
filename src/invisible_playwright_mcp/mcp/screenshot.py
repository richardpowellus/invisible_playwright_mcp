"""A screenshot at a scale the browser was not opened with (fork-only).

2026-12-04: an IMPI Foods Manager session needed device-scale-2 shots of live
pages for a customer how-to. `browser_take_screenshot` captures at the
identity's devicePixelRatio, and nothing the engine exposes changes that for
one picture: Juggler's `Page.screenshot` draws at `overrideDPPX` or the
window's ratio, and the override is set once, when the context is made.
Raising it would also be the fingerprint change the identity exists to avoid:
`devicePixelRatio`, `resolution` media queries and `srcset` would all move,
with change events, for as long as the shot took.

`WindowGlobalParent.drawSnapshot(rect, scale, ...)` draws the page from the
parent at any scale, from the page's own display list, without touching the
ratio the page reads; the page is told nothing. It is chrome-only, so it runs
in the autoconfig bridge every browser already launches with (passkeys.py),
as the `snapshot` command. Text and vector content come out sharp at 2x;
an image is drawn from the pixels it decoded, so a 1x bitmap is only enlarged.

The rect is in CSS pixels relative to the DOCUMENT (drawSnapshot's
`drawView: false`), so an element is captured whole, below the fold or taller
than the viewport, and nothing is scrolled to reach it. A position:fixed
element is drawn where it sits at scroll 0. With no element, the visible
viewport is drawn, as `browser_take_screenshot` shows it.
"""
from __future__ import annotations

import base64
import os

#: 1 is the identity's own ratio; above 4 a viewport shot is over 100 million
#: pixels on the larger identities, past what anyone documents with.
MIN_SCALE = 1.0
MAX_SCALE = 4.0
#: The engine's own canvas limits (Juggler's Page.screenshot).
MAX_DIMENSION = 32767
MAX_AREA = 472907776
BRIDGE_TIMEOUT = 30.0

NO_BRIDGE = ("refused: a scaled screenshot needs the browser's autoconfig bridge, and this "
             "browser was launched without it (STEALTHFOX_PASSKEYS=0, or its engine copy could "
             "not be built); browser_take_screenshot without scale still works.")

_BOX_JS = """el => {
  const r = el.getBoundingClientRect();
  return {x: r.left + window.scrollX, y: r.top + window.scrollY,
          width: r.width, height: r.height, connected: el.isConnected};
}"""

_VIEWPORT_JS = "() => ({width: window.innerWidth, height: window.innerHeight})"


def check_scale(scale) -> float:
    if isinstance(scale, bool) or not isinstance(scale, (int, float)):
        raise ValueError("refused: scale must be a number from %g to %g." % (MIN_SCALE, MAX_SCALE))
    value = float(scale)
    if not MIN_SCALE <= value <= MAX_SCALE:
        raise ValueError("refused: scale must be from %g to %g; %g was asked for." % (MIN_SCALE, MAX_SCALE, value))
    return value


def check_size(width: float, height: float, scale: float) -> None:
    w, h = width * scale, height * scale
    if w <= 0 or h <= 0:
        raise ValueError("refused: the area to capture is empty (%gx%g CSS pixels)." % (width, height))
    if w > MAX_DIMENSION or h > MAX_DIMENSION or w * h > MAX_AREA:
        raise ValueError("refused: %gx%g CSS pixels at scale %g is %dx%d pixels, past the engine's "
                         "canvas limit (%d a side, %d in all)." % (width, height, scale, w, h,
                                                                   MAX_DIMENSION, MAX_AREA))


async def element_box(page, selector: str) -> dict:
    """The element's box in document CSS pixels; exactly one visible match."""
    locator = page.locator(selector)
    count = await locator.count()
    if count != 1:
        raise ValueError("refused: selector %r matches %d elements; a clip needs exactly one." % (selector, count))
    box = await locator.evaluate(_BOX_JS)
    if not box.get("connected") or box["width"] <= 0 or box["height"] <= 0:
        raise ValueError("refused: selector %r matches an element with no visible box." % selector)
    return {k: float(box[k]) for k in ("x", "y", "width", "height")}


async def draw(channel, url: str, rect: dict | None, scale: float) -> bytes:
    """PNG bytes of `url`'s tab drawn by the bridge at `scale`."""
    if channel is None:
        raise ValueError(NO_BRIDGE)
    result = await channel.call("snapshot", timeout=BRIDGE_TIMEOUT, url=url, rect=rect, scale=scale)
    name = os.path.basename(str(result.get("file", "")))
    if not name.endswith(".png.b64"):
        raise RuntimeError("the bridge answered no picture")
    path = os.path.join(channel.directory, name)
    try:
        with open(path, encoding="ascii") as fh:
            return base64.b64decode(fh.read(), validate=True)
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


async def capture(session, scale: float, selector: str | None = None) -> bytes:
    page = session.page()
    if selector is not None:
        rect = await element_box(page, selector)
        check_size(rect["width"], rect["height"], scale)
    else:
        rect = None
        view = await page.evaluate(_VIEWPORT_JS)
        check_size(float(view["width"]), float(view["height"]), scale)
    return await draw(session.passkeys, page.url, rect, scale)

