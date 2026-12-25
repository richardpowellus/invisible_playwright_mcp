"""The browser operations, as plain functions over a session.

This module is the only implementation. The MCP tools in `server.py` are a thin
wrapper over it, and anything else that drives the browser - the built-in chat,
a test, a script - calls the same functions rather than reimplementing them.

That constraint is the point of the file. A second path to the page would give
two behaviours to keep in step, and they would drift: the tool would grow a
timeout the chat never got, the chat would grow a retry the tool never got, and
the difference would surface as a bug report nobody could reproduce.

Nothing here knows what MCP is, or what a session id is. It takes a session and
acts on it.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import tempfile
import threading
import time
import urllib.parse
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from typing import Optional

from invisible_playwright.async_api import Error

from . import certificates, clean, lan, process
from .session import PRINT_FILE
from ..quiet import swallow

# ⛔ NO CAP ON ANY ANSWER, since 0.72.0. `DEFAULT_MAX_CHARS` (6000) cut the
# text a read returned, `json_capped` the value of an evaluation and the list of
# browsers, `capped_elements` the snapshot's elements, each with a marker
# telling the model to raise `max_chars`. A cut answer is an answer the model
# acts on as if it were the page, and asking it to raise a number is a second
# call to get what the first should have given: the owner's decision is that
# answers come back whole. A caller who wants less narrows the selector.


# --- pages -----------------------------------------------------------------

# ⛔ `new_page`, `list_pages`, `select_page` and `close_page` STOOD HERE. They
# were one line each over the same method on the session, and their only
# callers were the four tab tools, which are gone. `navigate` opens the first
# page itself, through `session.new_page()`, so nothing in this module needs
# them any more.


# --- reading ---------------------------------------------------------------

#: How long `browser_navigate` gives a page to answer: the longest any tool here
#: waits inside one call, and so also the bound `Work.typing` answers within.
NAVIGATION_TIMEOUT_MS = 45_000


async def navigate(session, url: str, wait_until: str = "domcontentloaded", *,
                   env=None) -> str:
    """Go to a url, and say what came back.

    ⛔ IT USED TO ANSWER `navigated to {url}` WHATEVER HAPPENED, and both halves
    of that were capable of being untrue. A page that answered 404, 403 or 500
    got the same sentence as one that answered 200, so a model reading the reply
    had no way to tell a missing page from a real one and would go on to read an
    error document as content. And after a redirect the url in the sentence was
    the one ASKED FOR, not the one landed on, which is the same defect as the
    silent cut `read_text` used to do: a caller cannot see what it is not told.

    Both halves are now read off the Response. The status is the server's own
    verdict, and the url is `response.url`, which is where the redirect chain
    actually ended.

    ⛔ AND THIS IS WHY `pyproject.toml` FLOORS `invisible-playwright` AT 0.13.2,
    not at 0.13.0. Below that version `goto` answered `None` on every navigation
    ([B200] in the engine's docs), so this function would report "no HTTP
    response" for every page in the world - which is worse than the sentence it
    replaces, because it is a confident and wrong statement rather than a vague
    one. The floor is load-bearing, not hygiene.
    """
    if not session.pages():
        await session.new_page()
    page = session.page()
    downloads_from = _download_mark(session)
    try:
        response = await page.goto(url, wait_until=wait_until, timeout=NAVIGATION_TIMEOUT_MS)
    except Error as exc:
        if DOWNLOAD_STARTING in str(exc) and downloads_from is not None:
            # ⛔ A URL THAT ANSWERS WITH A FILE IS NOT A FAILED NAVIGATION. The
            # engine ends it with "Download is starting" (as Playwright does)
            # and takes the file itself; raising that left the file in the
            # engine's directory, out of every caller's reach (Indeed's resume
            # API, 2026-11-11). The page did not change, so say that, and keep
            # the file where browser_download would have.
            return await _navigation_download(session, downloads_from, url, env=env)
        if any(marker in str(exc) for marker in
               ("SEC_ERROR_", "SSL_ERROR_", "MOZILLA_PKIX_ERROR_")):
            try:
                endpoint = lan.parse_entry(url)
                await certificates.resolve(endpoint, getattr(session, "lan_domains", ()))
            except ValueError:
                # No LAN bypass advice when scope or DNS cannot establish LAN.
                pass
            else:
                reopen = "browser_open(accept_lan_certs=%s)" % json.dumps([endpoint.url])
                if any(pin.endpoint == endpoint for pin in getattr(session, "cert_pins", ())):
                    hint = ("The certificate at %s is not the one accepted at browser_open "
                            "(it changed): reopen with %s to accept the new one."
                            % (endpoint.authority, reopen))
                else:
                    hint = ("This is a LAN host with an untrusted certificate: reopen with "
                            "%s to accept it." % reopen)
                raise type(exc)(str(exc) + "\n" + hint) from exc
        raise
    if response is None:
        # A same-document navigation (an anchor, or the same url again) creates
        # no document and so has no response. Playwright answers None here and
        # so do we: naming the reason keeps it from reading as a failure.
        return f"navigated to {page.url} (no HTTP response: same-document navigation)"
    return f"navigated to {response.url} (HTTP {response.status})"


async def read_text(session, selector: str = "body", frame=None) -> str:
    """The visible text of an element, whole.

    ⛔ THE SELECTOR IS RESOLVED BY THE ENGINE, AS EVERY OTHER TOOL RESOLVES IT.
    It was `document.querySelector`, which knows neither a shadow root nor
    Playwright's own syntax, so the `:nth-match(...)` handles the snapshot builds
    for exactly this purpose failed here while the same string clicked: one of
    ten failed reads in the saved runs of invisible_dots (2026-10-10) was a
    selector the click tools would have taken. `DIAGNOSE_JS` was moved off
    `querySelectorAll` for the same reason on 2026-09-30.

    ⛔ FOUND AND READ IN ONE CALL. It was `count()` and then
    `first.evaluate(...)`: two calls with a navigation able to fall between them,
    and right after `browser_navigate` on a page that replaces itself (a
    redirect, a JavaScript challenge) the read failed with "Failed to find
    execution context" - 9 in 10 in the invisible_dots VMs on a page that
    redirects 50 ms after load (2026-10-12). `all_inner_texts()` is one call of
    values that finds and reads together, and from invisible-playwright 0.35.0
    a page that moved on under it is read again on the page that took its
    place. It answers NOW: nothing matching is still "(no element matches ...)"
    at once, not a wait to the timeout, because the caller deciding whether to
    look again is the agent, which has just been told what is there.

    ⛔ THE FRAMES ARE READ WITH THE PAGE, FROM THE SAME WALK AS THE SNAPSHOT
    (`documents`). The selector is looked for in the top-level document and in
    every iframe under it; the top document's text comes first, unmarked, and
    each frame that has a match follows under a line that names it. A frame the
    selector finds nothing in is left out, so a narrow selector costs nothing
    for the frames, and one that cannot be read is named as such, never left
    out. Text needs no way into a frame, so one the snapshot calls
    `unaddressable` is read here too. `frame` (a chain from browser_snapshot) reads inside that one frame
    alone, as it does for every selector tool.
    """
    if frame:
        found = await _text_in(await frame_target(session, frame), selector)
        return found if found is not None else f"(no element matches {selector!r} in that frame)"
    top, *inside = await documents(session)
    answer = await _text_in(top.target, selector)
    sections = []
    for doc in inside:
        if doc.state != "unreadable":   # text needs no way in, only the frame
            try:
                text = await _text_in(doc.target, selector)
            except Exception:  # noqa: BLE001 - the frame went away or cannot be read
                doc.state = "unreadable"
            else:
                if text is not None:
                    sections.append("--- %s ---\n%s" % (doc.label(), text))
                continue
        sections.append("--- %s: present but %s, not read ---" % (doc.label(), doc.state))
    if not sections:
        return answer if answer is not None else f"(no element matches {selector!r})"
    return "\n\n".join(([answer] if answer is not None else []) + sections)


async def _text_in(target, selector: str):
    """The text of the first element matching `selector` in one document, or
    None when nothing matches there."""
    texts = await target.locator(selector).first.all_inner_texts()
    return texts[0] if texts else None


#: Where an element sits, as a string that names it and nothing else: its
#: position among its parent's children at every level up to the document,
#: with `s` where the climb crosses out of a shadow root to its host. The
#: snapshot computes it for an element, and `_resolve_nth` for each element
#: Playwright finds, so the two can be compared without writing to the page.
_PATH_JS = """
    function pathOf(el) {
        const steps = [];
        let node = el;
        while (node && node !== document) {
            const parent = node.parentNode;
            if (!parent) break;
            steps.push(Array.prototype.indexOf.call(parent.children || parent.childNodes, node));
            if (parent instanceof ShadowRoot) { steps.push('s'); node = parent.host; }
            else node = parent;
        }
        return steps.join('/');
    }
"""


async def _resolve_nth(page, elements: list) -> None:
    """Number each element whose selector the snapshot found ambiguous, with
    the position taken from Playwright's own engine: ``:nth-match(sel, n)`` in
    the document, ``sel >> nth=k`` inside a shadow root.

    The snapshot cannot know the order in which the engine lists the matches,
    and must not guess it: a wrong guess clicks another element and reports
    success. So it hands over the element's path and the selector, and here the
    engine lists the paths of what it finds, in its order. One call per
    distinct ambiguous selector. An element the engine does not find loses its
    selector: a missing selector sends the caller to the coordinates, a wrong
    one does not.
    """
    async def order_of(selector):
        try:
            return await page.locator(selector).evaluate_all(PATHS_OF_JS)
        except Exception:  # noqa: BLE001 - the selector stays out, not the snapshot
            return []

    # Asked together: each answer is a round trip to the engine. Measured on a
    # page of 600 elements with 150 ambiguous selectors: one after another they
    # added 630 ms to a 70 ms snapshot, together 300 ms. They only read, so
    # their order does not matter. One question for all of them would mean
    # relying on how the engine orders a selector LIST, which is the guess
    # about its internals this function exists to stop making.
    selectors = ambiguous_selectors(elements)
    found = await asyncio.gather(*(order_of(s) for s in selectors))
    number_matches(elements, dict(zip(selectors, found)))


#: Run by the engine on what it finds for a selector: their paths, in its order.
PATHS_OF_JS = "els => {" + _PATH_JS + " return els.map(pathOf); }"


def ambiguous_selectors(elements: list) -> list:
    """The selectors the snapshot could not number, once each, in order."""
    return list(dict.fromkeys(e["selector"] for e in elements if "_nth_path" in e))


def number_matches(elements: list, orders: dict) -> None:
    """Number each ambiguous element from ``orders`` (selector -> the paths the
    engine found, in its order). Pure, so the sync tests and the tool share it."""
    for e in elements:
        if "_nth_path" not in e:
            continue
        selector = e["selector"]
        order = orders.get(selector) or []
        path, kind = e.pop("_nth_path"), e.pop("_nth_kind", "chain")
        if path not in order:
            del e["selector"]
        elif kind == "match":
            e["selector"] = ":nth-match(%s, %d)" % (selector, order.index(path) + 1)
        else:
            e["selector"] = "%s >> nth=%d" % (selector, order.index(path))


# --- frames ----------------------------------------------------------------

#: How deep a `frame` chain may go. Plaid inside Square is one level; a
#: payment widget inside a checkout iframe is two. Deeper is a page this
#: server has not met, and refusing it says so instead of guessing.
FRAME_DEPTH = 4

#: What the snapshot needs of an <iframe> element, asked in its PARENT
#: document: a selector that reaches it alone there, whether it is painted,
#: and where its content box starts in the parent's viewport, so the
#: elements inside can be given `at` coordinates that browser_click_at takes.
#:
#: ⛔ THE SELECTOR IS CHECKED IN THE PARENT'S LIGHT DOM ONLY. An iframe inside
#: a shadow root gets none: `_frame_target` resolves through the engine, which
#: pierces shadow roots, and a selector unique in one place and not the other
#: would name a different frame. One that cannot be checked is not handed out.
#:
#: When no id or naming attribute is unique, the bare tag is tried, then a
#: child-combinator path of `tag:nth-of-type(n)` steps up to the nearest
#: ancestor with a unique id (or to `html`). Facebook's settings dialogs
#: (2026-10-29) are an iframe with none of those attributes, so the frame was
#: listed `unaddressable` and a password field inside it could be typed into
#: by `frame: ["iframe"]` but never seen by the snapshot, which is what a
#: credential filler confirms masking against. `src` is never used: an
#: embedded widget's URL commonly carries its session token.
FRAME_INFO_JS = """(el) => {
    const doc = el.ownerDocument;
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    const shown = r.width > 0 && r.height > 0 && s.visibility !== 'hidden' &&
        s.display !== 'none' && (typeof el.checkVisibility !== 'function' ||
        el.checkVisibility({opacityProperty: true, visibilityProperty: true}));
    const left = r.left + el.clientLeft + (parseFloat(s.paddingLeft) || 0);
    const top = r.top + el.clientTop + (parseFloat(s.paddingTop) || 0);
    const out = {shown, left, top, selector: null};
    if (el.getRootNode() !== doc) return out;
    const tag = el.tagName.toLowerCase();
    const cssq = v => (window.CSS && CSS.escape) ? CSS.escape(v) : v.replace(/[^\\w-]/g, '\\\\$&');
    const attr = v => String(v).replace(/\\\\/g, '\\\\\\\\').replace(/'/g, "\\\\'");
    const tries = [];
    if (el.id) tries.push('#' + cssq(el.id));
    for (const name of ['name', 'title', 'data-testid', 'aria-label'])
        if (el.getAttribute(name)) tries.push(tag + '[' + name + "='" + attr(el.getAttribute(name)) + "']");
    tries.push(tag);
    const count = sel => { try { return doc.querySelectorAll(sel).length; } catch (err) { return -1; } };
    const steps = [];
    for (let node = el; node; node = node.parentElement) {
        const id = node !== el && node.id ? '#' + cssq(node.id) : '';
        if (id && count(id) === 1) { steps.unshift(id); break; }
        const name = node.tagName.toLowerCase();
        if (node === doc.documentElement) { steps.unshift(name); break; }
        let n = 1;
        for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling)
            if (sib.tagName === node.tagName) n++;
        steps.unshift(name + ':nth-of-type(' + n + ')');
    }
    tries.push(steps.join(' > '));
    for (const sel of tries) {
        try {
            const found = doc.querySelectorAll(sel);
            if (found.length === 1 && found[0] === el) { out.selector = sel; break; }
        } catch (err) {}
    }
    return out;
}"""


def frame_chain(frame) -> list[str]:
    """The `frame` argument as a list of iframe selectors, outermost first.

    None or [] is the top-level document, exactly as before frames existed."""
    if frame is None:
        return []
    if isinstance(frame, str) or not isinstance(frame, (list, tuple)):
        raise ValueError("frame must be a list of iframe selectors, outermost first, "
                         "as browser_snapshot reports it in each element's `frame`")
    if len(frame) > FRAME_DEPTH:
        raise ValueError("frame is nested %d deep; at most %d is supported" % (len(frame), FRAME_DEPTH))
    for part in frame:
        if not isinstance(part, str) or not part.strip():
            raise ValueError("each frame selector must be a non-empty string")
    return list(frame)


async def frame_target(session, frame=None):
    """The page, or the frame a `frame` chain names: every selector tool acts
    on what this returns, so one rule decides which document a call reaches.

    Each step must match exactly ONE element and it must be an <iframe> or
    <frame> with a document: a selector that matched two would make the
    choice the engine's, and a caller who checked one frame's origin must
    not have its call land in another. It is resolved again on every call,
    so a frame the page replaced is found afresh, never remembered."""
    chain = frame_chain(frame)
    page = session.page()
    if not chain:
        return page
    current = page.main_frame
    for depth, part in enumerate(chain):
        found = await current.query_selector_all(part)
        try:
            if len(found) != 1:
                raise RuntimeError(
                    "frame %r matches %d elements%s; each frame selector must match exactly "
                    "one <iframe>. browser_snapshot lists each frame's `frame`"
                    % (part, len(found), " in frame %d" % depth if depth else ""))
            tag = await found[0].evaluate("el => el.tagName")
            if tag not in ("IFRAME", "FRAME"):
                raise RuntimeError("frame %r is a <%s>, not an <iframe>" % (part, str(tag).lower()))
            child = await found[0].content_frame()
            if child is None:
                raise RuntimeError("frame %r has no document yet" % part)
        finally:
            for element in found:
                with swallow("a handle the page already dropped needs no release"):
                    await element.dispose()
        current = child
    return current


async def _read(target, expression):
    """`evaluate_read` where the target has it, else `evaluate`.

    The engine's public Frame has no `evaluate_read` (only Page does), so a
    read inside a frame is sent once: a frame that navigates under it fails
    the read rather than being read again on its successor."""
    read = getattr(target, "evaluate_read", None)
    return await (read or target.evaluate)(expression)


@dataclass
class Document:
    """One document of the page: the top-level one, or an iframe's.

    ⛔ THIS IS THE ONE WAY THE PAGE IS WALKED. `documents` returns every
    document a tool can read, each with the `frame` chain that reaches it, its
    origin, where its content box starts in the top viewport, and whether it
    could be read. browser_snapshot, browser_read_text and the frame a selector
    tool is given all come from it, so what one reports is what the others
    accept, and a new tool that reads a page reads it here. Before this the
    snapshot walked the child frames by itself, read_text knew only the top
    document, and each told a frame it could not read in its own way."""
    target: object                      # the page, or a Frame: what a tool acts on
    chain: list | None = None           # selectors reaching it; [] top; None: no way in
    origin: str | None = None
    offset: tuple = (0, 0)              # its content box in the top-level viewport
    state: str = "readable"             # or "unreadable", or "unaddressable"
    top: bool = False

    def entry(self) -> dict:
        """What browser_snapshot lists for a frame: by origin only, because an
        embedded widget's URL commonly carries its session token in the query."""
        out = {}
        if self.origin is not None or self.state == "readable":
            out["origin"] = self.origin
        if self.chain is not None:
            out["frame"] = self.chain
        if self.state != "readable":
            out[self.state] = True
        return out

    def label(self) -> str:
        """The line that names a frame in a text a person or a model reads."""
        name = " > ".join(self.chain) if self.chain else "(no selector reaches it)"
        return "frame %s [%s]" % (name, self.origin or "origin unknown")


async def documents(session) -> list[Document]:
    """The top-level document, then every painted iframe under it, nested ones
    included to FRAME_DEPTH, in document order.

    A frame that cannot be read is in the list with a `state` that says so and
    is never dropped: `unreadable` (detached, sandboxed, or not answering),
    `unaddressable` (no selector reaches it from its parent, so no tool could
    act inside it). A frame that is not painted is not listed."""
    page = session.page()
    found = [Document(page, [], None, (0, 0), top=True)]
    main = getattr(page, "main_frame", None)
    if main is not None:
        await _walk(main, [], (0, 0), found)
    return found


async def _walk(parent, chain, offset, found) -> None:
    if len(chain) >= FRAME_DEPTH:
        return
    for child in parent.child_frames:
        # After a navigation the engine keeps the old page's iframes in
        # `child_frames`, detached. They are not on this page, so they are not
        # `unreadable` frames of it: they are not listed at all.
        gone = getattr(child, "is_detached", None)
        if gone is not None and gone():
            continue
        try:
            element = await child.frame_element()
            try:
                info = await element.evaluate(FRAME_INFO_JS)
            finally:
                with swallow("a handle the page already dropped needs no release"):
                    await element.dispose()
        except Exception:  # noqa: BLE001 - one frame must not cost the page
            # The frame went away under the walk, or cannot be asked about.
            found.append(Document(child, None, state="unreadable"))
            continue
        if not isinstance(info, dict) or not info.get("shown"):
            continue
        origin = None
        try:
            origin = await _read(child, "() => location.origin")
        except Exception:  # noqa: BLE001
            state = "unreadable"
        else:
            state = "readable"
        selector = info.get("selector")
        if not selector:
            # Listed, so a caller sees the frame is there, but with no way in:
            # nothing could act on what is inside it.
            found.append(Document(child, None, origin, state="unaddressable"))
            continue
        here = chain + [selector]
        dx, dy = offset[0] + info["left"], offset[1] + info["top"]
        found.append(Document(child, here, origin, (dx, dy), state))
        if state == "readable":
            await _walk(child, here, (dx, dy), found)


async def _snapshot_document(target) -> dict:
    """The snapshot of one document, with its ambiguous selectors numbered by
    the engine. The top-level document and a frame are read the same way."""
    d = await _read(target, SNAPSHOT_JS)
    await _resolve_nth(target, d.get("interactive_elements", []))
    return d


#: ⛔ THE SELECTOR COMES FROM `clean.py` AND IS NOT WRITTEN HERE. It was a
#: hand-typed list of seven roles beside a declaration of nineteen, in another
#: module, in a language where nothing could compare them - so they drifted,
#: and the measured cost is in the comment beside `CONTROL_ROLES`.
#:
#: Joined by CONCATENATION, never by substituting a placeholder into this
#: block: a placeholder searched for inside code is found inside the caller's
#: code too. This file holds 12 literal `%` characters, so a format string over
#: it would not survive either - two independent reasons for the same shape.
SNAPSHOT_JS = """() => {
    // Read only. Numbering the elements would mean writing an attribute into
    // the page, which is a detection surface in a product that exists not to
    // have one. If a stable index is ever wanted, it gets decided in the open.
    const SEL = """ + json.dumps(clean.SNAPSHOT_CSS) + """;
""" + clean.STYLE_HIDES_JS + clean.LABELLED_CONTROL_JS + clean.SECRET_FIELD_JS + """

    // offsetParent used to stand in for "visible" and was wrong both ways: it is
    // null on every position:fixed element - the cookie banner, the sticky bar,
    // the button inside a modal - and it says nothing about visibility:hidden or
    // about an element parked at left:-9999px.
    // How many elements could not be measured at all. It is REPORTED, and that
    // is the whole point of counting it.
    //
    // The first version of this guard just returned false, which turned a loud
    // failure into a silent one: a page that replaces
    // Element.prototype.getBoundingClientRect - the exact threat the comment
    // below names - made shown() answer false for EVERY element, and the tool
    // returned an empty list with no error, byte-identical to a page that
    // genuinely has no controls. That is worse than the crash it replaced,
    // because the crash at least named its cause.
    //
    // With the count, the two cases separate on sight: one odd element leaves
    // 199 results and `unmeasurable: 1`, while a shadowed prototype leaves zero
    // results and `unmeasurable: 412`.
    //
    // Since firefox-49 a page's replacement no longer gets here: this runs in
    // the caller's world, where a name the standard defines is the browser's
    // own whatever the page did to it ([B322], B335 of the engine's docs), so
    // the page's broken method is not the one called. The count stays for the
    // failures that are still real, a measuring that raises.
    let unmeasurable = 0;

    function shown(el) {
        // getBoundingClientRect can fail to give a rectangle on a real page:
        // measured on one, the snapshot died with "can't access property
        // width, r is undefined" and the caller got NOTHING for the whole
        // document. A page can shadow or replace this method, and some do;
        // in the caller's world (firefox-49) that replacement is not what runs
        // here, and what can still fail is counted, not fatal. One odd element
        // must not cost the other two hundred.
        let r = null;
        try { r = el.getBoundingClientRect(); } catch (err) { unmeasurable++; return false; }
        if (!r || typeof r.width !== 'number') { unmeasurable++; return false; }
        if (r.width <= 0 || r.height <= 0) return false;
        const s = getComputedStyle(el);
        if (s.visibility === 'hidden' || s.display === 'none') return false;
        // Transparent is hidden, unless it is a control a shown label names:
        // see clean.LABELLED_CONTROL_JS.
        if (transparent(s) && !labelledControl(el)) return false;
        if (el.disabled === true) return false;
        // Parked off-canvas to the left or above: the ordinary way to hide
        // something without hiding it. Below the fold is NOT excluded, because
        // the page may simply be long and that content is still real.
        if (r.right <= 0 || r.bottom <= 0) return false;
        // Clipped to nothing. This is how a "skip to content" link hides until
        // it is focused, and it is the same kind of invisible as
        // visibility:hidden two lines up - the rule this function already
        // applies, just written a different way in CSS.
        //
        // Measured: two of three failed clicks on real pages were skip links
        // reported as visible. Playwright spends its whole timeout on one, 208
        // attempts over 15 seconds, and hands back an opaque failure. Reporting
        // an element nobody can click is not information, it is a trap.
        //
        // ⛔ NOT for form controls, and that exception is the whole difficulty.
        // A file input and a custom checkbox are hidden by exactly this markup
        // on an enormous share of the web - the visible affordance is a styled
        // <label> over the top - and they stay fully operable: Playwright can
        // check() and set_input_files() them, and a click on the label reaches
        // them. Excluding those would cost an agent the ability to tick a
        // consent box or upload a file, which is a worse loss than the skip
        // link this rule exists to remove. A skip link is an <a>.
        const control = /^(input|select|textarea|button)$/.test(el.tagName.toLowerCase());
        if (!control) {
            if (s.clipPath && /inset\\(\\s*(?:50|100)%/.test(s.clipPath)) return false;
            if (s.clip && /rect\\(\\s*0(?:px)?[,\\s]/.test(s.clip)) return false;
            if (r.width <= 1 && r.height <= 1 && s.overflow === 'hidden') return false;
        }
        return true;
    }

    // There is no cap on how many elements come back. A cap is a guess about
    // what the caller needs, made without knowing what it is looking for, and a
    // form's submit button is exactly the sort of thing that sits past it. What
    // is controlled instead is the weight of each element: measured on real
    // pages, href alone was 46% of the payload, so what gets dropped is what
    // carries no information rather than what happens to come last.
    // What a <select> is SET TO, which is the one thing its text cannot say:
    // innerText on a menu is every option concatenated, so a country picker
    // reads the same before and after it is chosen.
    function chosen(el) {
        return [...el.selectedOptions].map(o => o.text).join(', ');
    }

    function useful(h) {
        if (!h) return undefined;
        if (h === '#' || h.startsWith('javascript:')) return undefined;
        return h;
    }

    // A handle that reaches ONE element, and the reason it exists is measured.
    // Across 958 elements on real pages, 88.3% carried id, name or href and
    // every one of those reached the right node - but only 47.6% reached it
    // ALONE. For the other 41% the obvious selector matches several nodes, and
    // Playwright acts on the first, so a model looking at the third of five
    // identical links clicks the first and is told it succeeded. Nothing fails
    // and nothing is logged: it just quietly does the wrong thing.
    //
    // `:nth-match(sel, n)` is Playwright's own syntax and it resolves through
    // this engine, verified rather than assumed. The matches are counted over
    // the whole document, not over this list, because an element filtered out
    // here for being invisible still occupies a position.
    //
    // WHAT `sel` finds searched from `host` (the document, or a shadow host),
    // piercing open shadow roots as Playwright's CSS engine does. Only the SET:
    // whether a selector is unique, and whether this element is among its
    // matches, do not depend on the order of a search. WHICH position it holds,
    // the `n` of `:nth-match` or the `k` of `>> nth=`, is asked of the engine in
    // `_resolve_nth`. ⛔ Until 0.70.13 both were this file's own guesses: the
    // document case counted with document.querySelectorAll, which stops at
    // every shadow boundary, so `[aria-label='X']` was "unique" while the
    // engine found a second one inside a component; and the shadow case
    // transcribed the engine's order by hand.
    function piercedSet(host, sel) {
        const found = new Set();
        function query(root) {
            for (const e of root.querySelectorAll(sel)) found.add(e);
            if (root.shadowRoot) query(root.shadowRoot);
            for (const e of root.querySelectorAll('*')) if (e.shadowRoot) query(e.shadowRoot);
        }
        try { query(host); } catch (err) { return new Set(); }
        return found;
    }""" + _PATH_JS + """
    function cssq(s) { return (window.CSS && CSS.escape) ? CSS.escape(s) : s.replace(/[^\\w-]/g, '\\\\$&'); }
    // Single quotes inside the selector, because this string is about to be
    // serialized as JSON and every double quote in it would come back as two
    // characters. CSS accepts either.
    function attr(s) { return String(s).replace(/\\\\/g, '\\\\\\\\').replace(/'/g, "\\\\'"); }
    function handle(el, href) {
        let base = null, fromHref = false;
        if (el.id) base = '#' + cssq(el.id);
        else if (el.name) base = el.tagName.toLowerCase() + "[name='" + attr(el.name) + "']";
        else if (href) { base = "a[href='" + attr(href) + "']"; fromHref = true; }
        // The two below are APPENDED to the order rather than woven into it, so
        // no selector that already worked changes and the risk of regressing
        // the 88% is zero. They exist because 9.5% of elements had no handle at
        // all and fell back on coordinates, which go stale the moment the page
        // scrolls: of those, 58% carried a data-testid - an attribute whose
        // whole purpose is to be a stable unique handle - and a further quarter
        // an aria-label that was unique on the page.
        else {
            const dt = el.getAttribute('data-testid') || el.getAttribute('data-test')
                    || el.getAttribute('data-qa') || el.getAttribute('data-cy');
            if (dt) {
                const which = el.getAttribute('data-testid') ? 'data-testid'
                            : el.getAttribute('data-test') ? 'data-test'
                            : el.getAttribute('data-qa') ? 'data-qa' : 'data-cy';
                base = '[' + which + "='" + attr(dt) + "']";
            } else {
                const al = el.getAttribute('aria-label');
                if (al) base = "[aria-label='" + attr(al) + "']";
            }
        }
        if (!base) return null;
        // ⛔ INSIDE A SHADOW ROOT the document cannot see the element, so a
        // selector searched from the document by querySelectorAll cannot be
        // checked for uniqueness there, and the page's own tools would say it
        // matches nothing. Measured 2026-09-30 on a real form whose
        // every field is an <input> inside an open shadow root of a custom
        // element (<x-textfield id="firstName">): the snapshot listed none of
        // them. The handle is the HOST's handle, then `>>`, then this
        // element's handle searched from the host - Playwright's own chaining,
        // which pierces open roots - so `#firstName >> #input`.
        const root = el.getRootNode ? el.getRootNode() : document;
        if (root && root !== document && root.host) {
            const outer = handle(root.host, undefined);
            if (!outer) return null;
            const inner = piercedSet(root.host, base);
            if (!inner.has(el)) return null;
            const chained = outer.sel + ' >> ' + base;
            if (inner.size === 1) return {sel: chained, fromHref: fromHref};
            // Ambiguous: the position is the engine's to say (`_resolve_nth`).
            return {sel: chained, fromHref: fromHref, nthPath: pathOf(el), nthKind: 'chain'};
        }
        const all = piercedSet(document, base);
        if (!all.has(el)) return null;
        if (all.size === 1) return {sel: base, fromHref: fromHref};
        return {sel: base, fromHref: fromHref, nthPath: pathOf(el), nthKind: 'match'};
    }

    // No deduplication. It looked free - the same link in the header and in
    // the footer - and it is not: two buttons with the same text and no id are
    // two different places on the screen, and on a results page they are "add
    // to cart" repeated once per product. Measured on the same DOM, in the same
    // instant: it removed 8.1% of the elements to save 13% of the weight. An
    // element the model cannot see is an element it cannot click, which is the
    // character cap wearing a different name.
    const seen = new Set();
    const out = [];
    // The body is wrapped because one element must never cost the page. A real
    // page killed the whole snapshot from inside getBoundingClientRect, and the
    // caller received nothing at all - which is worse than any partial answer,
    // and indistinguishable from a page with no controls on it.
    // Every control in the document AND in every open shadow root under it.
    // `document.querySelectorAll` stops at each shadow boundary, so a page
    // built from web components - the form above - reported two
    // radios and a link and none of its fields. A closed root is left alone:
    // `shadowRoot` is null for it here, as it is for the page's own scripts.
    function everyControl() {
        const found = [];
        function visit(root) {
            for (const e of root.querySelectorAll(SEL)) found.push(e);
            for (const e of root.querySelectorAll('*')) if (e.shadowRoot) visit(e.shadowRoot);
        }
        visit(document);
        return found;
    }
    for (const el of everyControl()) {
      try {
        if (seen.has(el)) continue;
        seen.add(el);
        if (!shown(el)) continue;
        const r = el.getBoundingClientRect();
        const isSel = el.tagName === 'SELECT';
        const isBox = el.type === 'checkbox' || el.type === 'radio';
        // A secret field reports THAT it is filled, never what with: the
        // snapshot is returned to the model, so its value would be printed
        // into the conversation the moment anything typed a password. Which
        // fields are secret is decided once, in clean.SECRET_FIELD_JS.
        const secret = secretField(el);
        const value = secret ? (el.value ? """ + json.dumps(clean.MASKED_PASSWORD) + """ : '') : el.value;
        const text = (isSel ? chosen(el) : (el.innerText || value || '')).trim().replace(/\\s+/g, ' ').slice(0, 60);
        const href = el.tagName === 'A' ? useful(el.getAttribute('href')) : undefined;

        const e = { tag: el.tagName.toLowerCase() };
        if (el.getAttribute('role')) e.role = el.getAttribute('role');
        if (el.type) e.type = el.type;
        if (el.name) e.name = el.name;
        if (el.id) e.id = el.id;
        // The selector to pass to browser_click / browser_type verbatim. Always
        // present when the element can be reached by one at all, so a caller
        // never has to build one, never has to escape anything, and never has
        // to know when the obvious one would have been ambiguous. One rule
        // instead of a conditional one, which is the kind a caller gets wrong.
        const h = handle(el, href);
        if (h) e.selector = h.sel;
        if (h && h.nthPath) { e._nth_path = h.nthPath; e._nth_kind = h.nthKind; }
        // The href is dropped when the selector already carries it, which is
        // the whole reason this stayed affordable. Measured over 969 elements
        // on real pages: emitting the selector cost +47.2% of the payload, and
        // +15.1% once the duplicated href came out - for the same information,
        // since `a[href='/cart']` says where the link goes as plainly as the
        // separate field did. A link addressed by its id keeps its href, having
        // nothing duplicated.
        if (href && !(h && h.fromHref)) e.href = href;
        if (el.placeholder) e.placeholder = el.placeholder;
        if (el.getAttribute('aria-label')) e.label = el.getAttribute('aria-label');
        if (text) e.text = text;
        // THE CURRENT STATE, and it is here because of what its absence caused.
        // A model asked to tick a box and pick an option could see neither, so
        // it read them the only way left to it - by injecting script - and then
        // wrote them back the same way. A gap in what the caller can SEE is
        // answered with evaluate() just as surely as a gap in what it can DO,
        // and a value set from script is not a trusted event.
        if (isBox) e.checked = el.checked;
        if (isSel) e.value = el.value;
        // Centre coordinates in the viewport, so browser_click_at can reach
        // what no selector describes.
        e.at = [Math.round(r.left + r.width / 2), Math.round(r.top + r.height / 2)];
        // Only when it is OUTSIDE: inside is the common case, and saying so
        // every time costs bytes without informing anyone.
        if (!(r.top < innerHeight && r.left < innerWidth)) e.off_screen = true;
        out.push(e);
      } catch (err) { unmeasurable++; }
    }
    const answer = { title: document.title, url: location.href, interactive_elements: out };
    // Emitted only when it happened, and emitted HERE rather than added by the
    // Python side: with no cap the snapshot returns this object verbatim, so a
    // counter added later would never reach the caller on the default path.
    if (unmeasurable) answer.unmeasurable = unmeasurable;
    return answer;
}"""


async def snapshot(session) -> str:
    """Title, url, and the interactive elements that are actually visible.

    Not the accessibility tree, and the reason is measured rather than
    aesthetic: on a real sign-up page a single country `<select>` contributes
    about two hundred `<option>` nodes, which fill the character cap before the
    form the caller was looking for appears at all. Filtering to elements a
    caller can act on - and to `offsetParent !== null`, so hidden ones do not
    count - keeps the answer about the page rather than about its longest
    dropdown.
    """
    # ⛔ `evaluate_read`, NOT `evaluate`: the snapshot is a read without
    # effects, and a page that navigates under it is read again on the page
    # that replaced it. `evaluate` sends the code once and raises Playwright's
    # navigation error, which is right for the model's code (`evaluate` below)
    # and wrong for a read right after `browser_navigate` on a page that
    # replaces itself (invisible-playwright 0.35.2, [B285]). `_read` is that
    # choice, made once for the page and for every frame.
    #
    # The top-level document, then every frame `documents` lists, each read the
    # same way: the engine reads each frame in its own document, which page
    # script in the parent cannot, cross-origin ones included.
    top, *inside = await documents(session)
    d = await _snapshot_document(top.target)
    frames: list = []
    for doc in inside:
        entry = doc.entry()
        frames.append(entry)
        if doc.state != "readable":
            continue
        try:
            sub = await _snapshot_document(doc.target)
        except Exception:  # noqa: BLE001 - one frame must not cost the page
            entry["unreadable"] = True
            continue
        if sub.get("unmeasurable"):
            entry["unmeasurable"] = sub["unmeasurable"]
        for e in sub.get("interactive_elements", []):
            e["frame"] = doc.chain
            e["frame_origin"] = doc.origin
            if isinstance(e.get("at"), list) and len(e["at"]) == 2:
                # `at` is moved into the top-level viewport, so browser_click_at
                # takes it as it takes any other; `frame_at` keeps the frame's
                # own coordinates, which page script inside the frame computes.
                e["frame_at"] = e["at"]
                e["at"] = [round(e["at"][0] + doc.offset[0]), round(e["at"][1] + doc.offset[1])]
            d.setdefault("interactive_elements", []).append(e)
    if frames:
        d["frames"] = frames
    return json.dumps(d)


async def read_html(session, mode: str = "form", frame=None) -> str:
    """The page's markup, reduced to what is worth reading.

    Two steps, and they are split because only one of them can be done in each
    place. The browser decides what is actually painted - computed style and
    layout exist only there - and it does that on a CLONE, so the live page is
    never written to. The string that comes back is then cleaned in Python,
    where the structural work is testable without a browser.

    Measured over a corpus of real pages: 9.6 MB of markup became 293 KB, 97%
    smaller, with every one of the 1,453 interactive elements still present, and
    a median of 48 ms per page.

    mode="form"  the interactive surface plus the text that explains it
    mode="text"  the prose, with the markup gone
    mode="full"  noise removed and attributes slimmed, structure kept
    """
    # A read without effects, read again on the page that replaced the one it
    # went to: see `snapshot`.
    #
    # `frame` reads the document inside an iframe instead (browser_snapshot
    # reports each one's chain); without it, the top-level document as before.
    target = await frame_target(session, frame)
    html = await _read(target, clean.VISIBLE_HTML_JS)
    return clean.clean_page(html, mode)


async def screenshot_png(session, clip=None, scale=None, selector=None) -> bytes:
    """Raw PNG bytes of the active tab.

    Bytes rather than an MCP Image, because this is also what a live view in a
    browser tab needs, and that caller has no use for an MCP type.

    `selector` clips to one element; `scale` above 1 draws at that many device
    pixels per CSS pixel without changing the ratio the page reads
    (screenshot.py). Both are fork-only.
    """
    from . import screenshot
    from .masked import guard_pixels

    if scale is not None:
        scale = screenshot.check_scale(scale)
    if clip is not None and (scale is not None or selector is not None):
        raise ValueError("clip cannot be combined with scale or selector")
    await guard_pixels(session)
    if scale is not None and scale != 1.0:
        return await screenshot.capture(session, scale, selector)
    if selector is not None:
        clip = await screenshot.element_box(session.page(), selector)
    if clip is None:
        return await session.page().screenshot()
    return await session.page().screenshot(clip=clip)


_CAPTCHA_CANDIDATES_JS = r"""input => {
    const path = el => {
        const parts = [];
        for (; el && el.nodeType === 1; el = el.parentElement) {
            let n = 1;
            for (let sibling = el.previousElementSibling; sibling; sibling = sibling.previousElementSibling)
                if (sibling.tagName === el.tagName) n++;
            parts.unshift(el.tagName.toLowerCase() + ':nth-of-type(' + n + ')');
        }
        return parts.join(' > ');
    };
    const hint = /captcha|challenge|verification|verify|security.?code/i;
    const matches = new Set();
    for (let container = input.parentElement, depth = 0;
         container && depth < 5; container = container.parentElement, depth++) {
        if (container === input.ownerDocument.body && depth > 0) break;
        const images = [...container.querySelectorAll('img')].filter(img => {
            const rect = img.getBoundingClientRect();
            const style = getComputedStyle(img);
            return rect.width > 0 && rect.height > 0 && style.visibility !== 'hidden' &&
                style.display !== 'none' && (typeof img.checkVisibility !== 'function' ||
                img.checkVisibility({opacityProperty: true, visibilityProperty: true})) && hint.test([
                    img.id, img.className, img.getAttribute('src'),
                    img.getAttribute('alt'), img.getAttribute('title'),
                    container.id, container.className
                ].join(' '));
        });
        for (const image of images) matches.add(image);
        if (container.tagName === 'FORM' || container === input.ownerDocument.body) break;
    }
    return [...matches].map(path);
}"""

_CAPTCHA_IMAGE_JS = """el => ({
    tag: el.tagName, connected: el.isConnected, src: el.currentSrc,
    origin: el.ownerDocument.defaultView.performance.timeOrigin,
    url: el.ownerDocument.location.href
})"""


async def solve_captcha(session, kind="image", image_selector=None, input_selector=None,
                        submit_selector=None, module=None, case_sensitive=False, frame=None,
                        instruction=None, next_selector=None, drag=False):
    """Solve a CAPTCHA on the selected page without claiming site acceptance."""
    if kind == "human":
        if input_selector is not None or module is not None or case_sensitive:
            raise ValueError("input_selector, module and case_sensitive apply only to image CAPTCHAs")
        from . import human_captcha

        return await human_captcha.solve(session, image_selector, instruction, next_selector,
                                         submit_selector, frame, drag)
    if instruction is not None or next_selector is not None or drag:
        raise ValueError("instruction, next_selector and drag apply only to kind='human'")
    if not os.environ.get("CAPSOLVER_API_KEY", "").strip():
        raise ValueError("CAPSOLVER_API_KEY is not provisioned to the server")
    if kind in ("recaptcha", "turnstile"):
        if frame or image_selector is not None or input_selector is not None or submit_selector is not None:
            raise ValueError("%s detects its own frames; image selectors and frame are not supported"
                             % {"recaptcha": "reCAPTCHA", "turnstile": "Turnstile"}[kind])
        if module is not None or case_sensitive:
            raise ValueError("module and case_sensitive apply only to image CAPTCHAs")
    if kind == "turnstile":
        from invisible_playwright.recaptcha import solve_turnstile_async

        result = await solve_turnstile_async(session.page())
        return ("Turnstile token delivered: %s response field(s), %s. "
                "The challenge was not confirmed; submit with a real click and snapshot."
                % (result.fields_filled,
                   "callback %s called%s" % (
                       result.callback_called, " and it threw" if result.callback_threw else "")
                   if result.callback_called else
                   "no reachable callback, so a page that waits for one will not notice"))
    if kind == "recaptcha":
        from invisible_playwright.recaptcha import solve_recaptcha_async

        result = await solve_recaptcha_async(session.page())
        return ("reCAPTCHA token delivered: %s response field(s), callback %s. "
                "The challenge was not confirmed; snapshot to check the page."
                % (result.fields_filled,
                   "%s called" % result.callback_called if result.callback_called else "not called"))
    if kind != "image":
        raise ValueError("kind must be 'image', 'recaptcha', 'turnstile' or 'human'")
    if not input_selector or not input_selector.strip():
        raise ValueError("input_selector is required for an image CAPTCHA")
    if image_selector is not None and not image_selector.strip():
        raise ValueError("image_selector must not be empty")
    if submit_selector is not None and not submit_selector.strip():
        raise ValueError("submit_selector must not be empty")

    target = await frame_target(session, frame)
    field = target.locator(input_selector)
    if await field.count() != 1:
        raise ValueError("input_selector must match exactly one element")
    if image_selector is None:
        candidates = await field.evaluate(_CAPTCHA_CANDIDATES_JS)
        if len(candidates) != 1:
            raise ValueError("Cannot unambiguously detect a CAPTCHA image near %s; candidates: %s. "
                             "Pass image_selector." % (input_selector, json.dumps(candidates)))
        image_selector = candidates[0]
    image = target.locator(image_selector)
    if await image.count() != 1:
        raise ValueError("image_selector must match exactly one image")
    identity = await image.evaluate(_CAPTCHA_IMAGE_JS)
    if identity["tag"] != "IMG" or not identity["connected"]:
        raise ValueError("image_selector must match a connected <img>")
    if submit_selector is not None and await target.locator(submit_selector).count() != 1:
        raise ValueError("submit_selector must match exactly one element")

    await image.scroll_into_view_if_needed()
    box = await image.bounding_box()
    if not box or box["width"] <= 0 or box["height"] <= 0:
        raise ValueError("CAPTCHA image is not visible")
    scroll = await _read(session.page(), "() => ({x: window.scrollX, y: window.scrollY})")
    clip = {**box, "x": box["x"] + scroll["x"], "y": box["y"] + scroll["y"]}
    png = await screenshot_png(session, clip=clip)
    if await image.count() != 1 or await image.evaluate(_CAPTCHA_IMAGE_JS) != identity:
        raise RuntimeError("CAPTCHA image or document changed during capture; nothing was sent")
    from invisible_playwright.recaptcha import solve_image_text

    text = await asyncio.to_thread(solve_image_text, png, module=module, case_sensitive=case_sensitive)
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("CAPTCHA solver returned no recognised text; nothing was typed")
    target = await frame_target(session, frame)
    image = target.locator(image_selector)
    if await image.count() != 1 or await image.evaluate(_CAPTCHA_IMAGE_JS) != identity:
        raise RuntimeError("CAPTCHA image or document changed during solving; nothing was typed")
    if await target.locator(input_selector).count() != 1:
        raise RuntimeError("CAPTCHA input changed during solving; nothing was typed")
    typed = await type_text(session, input_selector, text, frame=frame)
    state = await _field_state(target, input_selector)
    if state.get("value") != text:
        return ("Recognised %s; %s. Submit was not clicked because the input did not retain the answer. "
                "Snapshot to check the page." % (json.dumps(text), typed))
    if submit_selector is not None:
        if await target.locator(submit_selector).count() != 1:
            raise RuntimeError("CAPTCHA answer was typed, but submit_selector no longer matches exactly one element")
        await click(session, submit_selector, frame=frame)
    return ("Recognised %s; %s; submit %s. The challenge was not confirmed; snapshot to check the page."
            % (json.dumps(text), typed, "clicked" if submit_selector is not None else "not clicked"))


# --- acting ----------------------------------------------------------------

DIAGNOSE_JS = """(el) => {
    // Why an action could not land on `el`, the first element the ENGINE
    // resolved the selector to. Runs only after one has failed, so it can
    // afford to look properly.
    //
    // ⛔ IT IS HANDED THE ELEMENT, NOT THE SELECTOR. It used to search for the
    // selector itself with document.querySelectorAll, which knows neither a
    // shadow root nor Playwright's own syntax (`>>`, `:nth-match`, `nth=`) -
    // so on 2026-09-30 it answered `{"matches": 0}` for `#firstName input`,
    // a field the engine could reach, and called the snapshot's own
    // `:nth-match` handles "not valid CSS". An explanation that contradicts
    // the engine it explains sends the caller the wrong way.
    const r = el.getBoundingClientRect();
    const out = {width: Math.round(r.width), height: Math.round(r.height)};
    const s = getComputedStyle(el);
    if (s.display === 'none') out.display_none = true;
    if (s.visibility === 'hidden') out.visibility_hidden = true;
    if (el.disabled === true) out.disabled = true;
    if (s.pointerEvents === 'none') out.pointer_events_none = true;
    if (r.bottom < 0 || r.top > innerHeight) out.off_screen = true;
    // The one that matters most: something else is on top. Report WHAT, because
    // the caller's next move is to deal with that thing.
    const cx = Math.round(r.left + r.width / 2), cy = Math.round(r.top + r.height / 2);
    // Asked of the element's own root: the document answers with the shadow
    // HOST for anything inside a shadow root, and the host does not
    // `contains()` its shadow content, so every such field read as covered.
    const root = el.getRootNode ? el.getRootNode() : document;
    const within = (a, b) => {
        for (let n = a; n; n = n.parentNode || n.host) if (n === b) return true;
        return false;
    };
    if (cx >= 0 && cy >= 0 && cx < innerWidth && cy < innerHeight) {
        const hit = (root.elementFromPoint ? root : document).elementFromPoint(cx, cy);
        if (hit && !within(hit, el) && !within(el, hit)) {
            out.covered_by = {
                tag: hit.tagName.toLowerCase(),
                id: hit.id || undefined,
                cls: (hit.className && hit.className.toString().slice(0, 60)) || undefined,
                text: (hit.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 60) || undefined,
                position: getComputedStyle(hit).position
            };
        }
    }
    return out;
}"""


#: What to do about each thing the diagnosis can find. The sentences live here
#: rather than inside the tools because the answer depends on what the PAGE
#: says, never on which tool was asking.
#:
#: ⛔ AND `matches: 0` IS THE ONE THAT WAS MISSING A MOVE. Measured on a real
#: run: the model wrote `.inbox-dataentry a, .inbox a, [class*="mail-item"] a`,
#: waited the full fifteen seconds for nothing, then spent four more
#: `browser_evaluate` calls hunting through the DOM by hand before it thought of
#: taking a fresh snapshot - which worked first time.
#:
#: It could not have read those class names anywhere. `browser_snapshot` builds
#: its `selector` from id, name, href, data-testid or aria-label and never from
#: class, and `browser_read_html` drops the class attribute outright. So a
#: class-based selector is ALWAYS one the caller wrote, and the product knew
#: that and did not say it at the only moment it mattered.
NEXT_MOVE = {
    "bad_selector": "that is not valid CSS, so nothing was searched for. "
                    "browser_snapshot hands out a `selector` for each element; "
                    "pass that string verbatim.",
    "matches": "nothing on the page matches that selector. If you wrote it "
               "yourself, take a fresh browser_snapshot and use the `selector` "
               "it gives verbatim - they are built from id, name, href, "
               "data-testid or aria-label, never from class, so a class-based "
               "selector will not come from this page's snapshot. If it came "
               "from a snapshot, the page has changed since: snapshot again.",
    "covered_by": "something else is on top of it. Deal with that thing first - "
                  "a banner to dismiss, a dialog to close - which is a "
                  "different action from trying this one again.",
    "display_none": "it is in the page but not displayed. Whatever reveals it "
                    "has not happened yet.",
    "visibility_hidden": "it is laid out but invisible, so it cannot be used.",
    "disabled": "it is disabled. Something has to enable it first.",
    "pointer_events_none": "it does not take pointer events at all, which is "
                           "usually deliberate: the page is refusing it for now.",
    "off_screen": "it is outside the window and could not be brought in.",
    "missed": "the press and release were sent, and something other than "
              "the element received them, so the press has already happened. "
              "Look at the page (browser_snapshot or browser_take_screenshot) "
              "before doing anything again; if what received it is part of "
              "the control you meant, aim at that part with browser_click_at.",
}

#: The engine's words when an event went out and landed somewhere else
#: (invisible-core's ActionMissed).
_MISSED = "the action went out but did not reach the element"


def next_move(why: dict) -> str:
    """The one sentence a caller can act on, for what the page reported.

    ⛔ ONE PLACE, BECAUSE THREE TOOLS TAKE A SELECTOR AND ONLY ONE OF THEM COULD
    EXPLAIN A FAILURE. `click` asked the page why and said so; `type` and
    `select_option` handed back Playwright's bare timeout, which names the
    selector and nothing else. The same failure got a useful answer or a useless
    one depending on which tool the caller happened to use.
    """
    if why.get("bad_selector"):
        return NEXT_MOVE["bad_selector"]
    if not why.get("matches"):
        return NEXT_MOVE["matches"]
    for name in ("covered_by", "display_none", "visibility_hidden", "disabled",
                 "pointer_events_none", "off_screen"):
        if why.get(name):
            return NEXT_MOVE[name]
    return ("the page reports nothing wrong with it, so whatever stopped the "
            "action was momentary. Look at the page before trying again.")


#: What the engine says when a selector cannot be parsed, as opposed to when the
#: page could not be asked. Only these become `bad_selector`: anything else -
#: a navigation, a closed page - is not the caller's selector's fault.
_UNPARSABLE = re.compile(
    r"not a valid selector|unexpected token|unknown engine|selector.*(?:parse|syntax)"
    r"|syntaxerror|malformed|invalid selector", re.I)


async def _diagnose(page, selector: str):
    """What the page says about `selector`, resolved by the ENGINE.

    The engine is what the action used, so it is what the explanation asks:
    shadow roots, `>>` chains and `:nth-match` mean the same thing to both.
    None when the page could not be asked at all.
    """
    try:
        found = await page.query_selector_all(selector)
    except Exception as exc:
        if _UNPARSABLE.search(str(exc)):
            return {"bad_selector": True}
        return None
    try:
        if not found:
            return {"matches": 0}
        why = {"matches": len(found)}
        with swallow("the element can go between being found and being read"):
            why.update(await found[0].evaluate(DIAGNOSE_JS) or {})
        return why
    finally:
        for element in found or ():
            with swallow("a handle the page already dropped needs no release"):
                await element.dispose()


def _explain(exc, what: str, why: dict) -> RuntimeError:
    return RuntimeError(
        "%s\n\nwhy the %s did not land: %s\nwhat to do: %s"
        % (exc, what, json.dumps(why), next_move(why)))


#: How long an action aimed at a selector waits for its element to be there and
#: usable, for every tool that takes one. One number, because a click that
#: waited longer than a type on the same element would be a difference nobody
#: chose.
ACTION_TIMEOUT_MS = 15_000


async def _on_selector(session, selector: str, what: str, act, on=None):
    """Run an action aimed at a selector, and when it fails say why and what
    follows from it.

    Playwright reports a failure as "not actionable in 15s after N attempts",
    which tells a caller that something is wrong and nothing about what.
    Measured across eighteen real sites, four clicks failed and every one of
    them failed that way: a logo, a footer link, a shipping button. Fifteen
    seconds spent to learn nothing.

    ⛔ AND A SELECTOR THAT MATCHES NOTHING GETS THE WHOLE TIMEOUT, ON PURPOSE.
    Giving up on it after a few seconds was tried and measured as a
    regression: a button a page adds five seconds after load was clicked at
    5.4 s with the full wait and refused at 3.1 s with a three-second one. No
    shorter wait is right either, because what the page will do next is not
    something it shows: a timer that is about to add the element leaves no
    mutation, no request and no navigation behind it, so a document that has
    been still for any length of time is indistinguishable from one that is
    finished. The early answers that ARE certain come without asking for
    them: a selector the engine cannot parse is refused in under a second,
    and so is an action the engine itself rejects.
    """
    try:
        return await act()
    except Exception as exc:
        # ⛔ A MISSED LANDING IS NOT A QUESTION ABOUT THE SELECTOR. The event
        # went out, so the element was found and actionable; what the
        # diagnosis would add is `matches: N` and "the page reports nothing
        # wrong", which on Partner Center sent the reader after the selector
        # when the press had already happened. Said as what it is instead.
        if _MISSED in str(exc):
            raise RuntimeError("%s\n\nwhat to do: %s"
                               % (exc, NEXT_MOVE["missed"])) from exc
        try:
            why = await _diagnose(on if on is not None else session.page(), selector)
        except Exception:
            why = None
        if not why:
            raise
        raise _explain(exc, what, why) from exc


async def click(session, selector: str, frame=None) -> str:
    """Click an element, and say what stopped it when nothing happens."""
    target = await frame_target(session, frame)
    return await _on_selector(
        session, selector, "click",
        lambda: target.click(selector, timeout=ACTION_TIMEOUT_MS), on=target) or f"clicked {selector}"


async def click_at(session, x: float, y: float, hold_seconds: float = 0.0) -> bytes:
    """Click (or press-and-hold) a raw viewport coordinate instead of a
    selector - for targets a selector cannot reliably reach: a slider track, a
    canvas-drawn captcha, or a precise point inside a wider element. Uses the
    engine's humanised pointer travel (no teleport) and planned press dwell for
    a plain click. A hold releases after hold_seconds, or sooner if cancelled.

    Returns a screenshot after a short post-click wait, so the result of the click
    is visible without a second round-trip.
    """
    from .masked import guard_pixels

    await guard_pixels(session)
    page = session.page()
    if hold_seconds > 0:
        await page.mouse.move(x, y)
        await page.mouse.down()
        try:
            await page.wait_for_timeout(int(hold_seconds * 1000))
        finally:
            await page.mouse.up()
    else:
        await page.mouse.click(x, y)
    # Give a post-click transition (checkmark, redirect, reflow) a moment to
    # start before the screenshot, so it reflects the outcome, not the click.
    await page.wait_for_timeout(400)
    return await screenshot_png(session)


async def drag_path(session, strokes: list) -> bytes:
    """Press, move through waypoints, and release -- once per stroke.

    Each stroke is a list of [x, y] viewport-coordinate pairs. The pointer
    travels to the first point, presses, moves through the rest with the
    engine's humanised cursor motion (which works with the button held), and
    releases. Multiple strokes lift between each one -- use this for signature
    pads or multi-segment drags.
    """
    from .masked import guard_pixels

    await guard_pixels(session)
    page = session.page()
    for stroke in strokes:
        if len(stroke) < 2:
            continue
        # Every move is stepped: a pointer that jumps from one waypoint to the
        # next is a teleport, and no hand makes one. The core reports the held
        # button on each of them.
        await page.mouse.move(stroke[0][0], stroke[0][1], steps=12)
        await page.mouse.down()
        try:
            for point in stroke[1:]:
                await page.mouse.move(point[0], point[1], steps=12)
        finally:
            await page.mouse.up()
        await page.wait_for_timeout(80)
    await page.wait_for_timeout(400)
    return await screenshot_png(session)


#: The text an editor holds, in the shape it was typed: one line per block and
#: per `<br>`, joined by "\n".
#:
#: ⛔ NOT `innerText`, WHICH NEVER MATCHED A MULTI-LINE TYPE IN AN EDITOR.
#: Typing "a\nb" into Lexical makes `<p>a</p><p>b</p>`, and `innerText` reads
#: "a\n\nb" (a paragraph's margins); Draft.js's empty block reads as an extra
#: "\n". So every multi-line text typed into an editor was "not kept", and the
#: answer said "the page shows it as ..." for success and failure alike: on
#: 2026-11-26 a Meta post that lost every newline, an apostrophe and four other
#: characters was answered the same way as one that was typed perfectly. A
#: block's trailing `<br>` (an empty block's placeholder, or the padding after
#: its last line) adds no line, a non-breaking space an editor uses to keep a
#: trailing space visible is a space, and zero-width spacers are dropped.
EDITABLE_TEXT_JS = r"""
    const BLOCK = /^(ADDRESS|ARTICLE|ASIDE|BLOCKQUOTE|DD|DIV|DL|DT|FIGCAPTION|FIGURE|FOOTER|FORM|H[1-6]|HEADER|HR|LI|MAIN|NAV|OL|P|PRE|SECTION|TABLE|TBODY|TD|TFOOT|TH|THEAD|TR|UL)$/;
    function editableText(host) {
        const out = []; let line = null;
        const open = () => { if (line === null) line = ''; };
        const close = () => { if (line !== null) { out.push(line); line = null; } };
        const content = (n) => n.nodeType === 1 ||
            (n.nodeType === 3 && n.data.replace(/[​﻿]/g, '') !== '');
        // A <br> with nothing after it up to the end of its block.
        const trailing = (br) => {
            for (let n = br; ; n = n.parentNode) {
                for (let s = n.nextSibling; s; s = s.nextSibling) if (content(s)) return false;
                const up = n.parentNode;
                if (!up || up === host || BLOCK.test(up.tagName)) return true;
            }
        };
        const walk = (node) => {
            for (const c of node.childNodes) {
                if (c.nodeType === 3) { open(); line += c.data; continue; }
                if (c.nodeType !== 1) continue;
                if (c.tagName === 'BR') {
                    if (trailing(c) && line !== null && line !== '') continue;
                    open(); close(); continue;
                }
                if (BLOCK.test(c.tagName)) { close(); walk(c); close(); continue; }
                walk(c);
            }
        };
        walk(host); close();
        return out.join('\n').replace(/ /g, ' ').replace(/[​﻿]/g, '');
    }
"""


#: What the page is asked about a field, before typing and after: what it holds,
#: whether it still has the focus, and whether it is a secret. One read, so the
#: three answers describe the same moment. `value` is None for anything that is
#: neither a text control nor editable content, which then cannot be read back.
#:
#: The focus is asked of the element's own root, because a document answers
#: with the shadow HOST for anything inside a shadow root.
FIELD_STATE_JS = """(el) => {""" + clean.SECRET_FIELD_JS + EDITABLE_TEXT_JS + """
    const root = el.getRootNode ? el.getRootNode() : document;
    const text = el.tagName === 'INPUT' || el.tagName === 'TEXTAREA';
    const active = root.activeElement;
    return {value: text ? el.value : (el.isContentEditable ? editableText(el) : null),
            focused: active === el || (el.isContentEditable && !!active &&
                                       (el.contains(active) || (active.isContentEditable && active.contains(el)))),
            secret: secretField(el)};
}"""


async def _field_state(page, selector: str) -> dict:
    """The field's state, waiting for it as long as an action waits: the first
    read is what finds the field, so a selector that matches nothing gets the
    action timeout and not the engine's longer default."""
    return await page.locator(selector).first.evaluate(FIELD_STATE_JS,
                                                       timeout=ACTION_TIMEOUT_MS)


def _shown(value: str, secret: bool) -> str:
    """What the field holds, as the answer quotes it: whole.

    ⛔ IT STOPPED AT 120 CHARACTERS UNTIL 0.72.1, with "..." in place of the
    rest. These sentences exist to say how the field differs from what was
    typed, and a page that reformats a long value - or keeps only part of it -
    makes that difference anywhere in it: past the 120th character the model
    read "..." where the change was. No constraint asked for the cap (D87: a
    cap only where one does)."""
    if secret:
        return "%d characters, not shown because the field holds a secret" % len(value)
    return repr(value)


def what_the_field_kept(selector: str, text: str, before: dict, after: dict) -> str:
    """The sentence `browser_type` answers, from what the field holds now.

    ⛔ "TYPED INTO" IS A CLAIM ABOUT THE FIELD, NOT ABOUT THE CALL, and every
    other outcome is SAID rather than retried. Typing again is not idempotent:
    a field that turns `a@b.io,` into a chip took the text the first time, and
    a second pass makes a second chip. Nor is every short value a failure: a
    one-time code split across six boxes keeps one digit here because the page
    moved the focus on, which is the page working. So each shape is named for
    what it is, and the caller decides what follows.
    """
    value = after.get("value")
    secret = bool(before.get("secret") or after.get("secret"))
    if value is None:
        return "typed into %s; it is not a field whose text can be read back" % selector
    if value == text:
        moved = "" if after.get("focused") else "; then the page moved the focus on"
        return "typed into %s%s" % (selector, moved)
    if not after.get("focused") and text.startswith(value):
        if not value:
            return ("typed toward %s, but the page moved the focus away before any "
                    "of it stayed there; the keys went where the focus went. Read "
                    "the page to see where." % selector)
        return ("typed into %s until the page moved the focus to another field after "
                "%d of %d characters, as a code split across boxes does: %s holds "
                "%s and the rest went where the focus went. Read the page to check."
                % (selector, len(value), len(text), selector, _shown(value, secret)))
    if value and text.startswith(value):
        return ("%s kept only the first %d of %d characters and refused the rest, "
                "as a maxlength does; the rest went nowhere. Shorten the text if "
                "the field cannot take more." % (selector, len(value), len(text)))
    caution = ("Read the page before typing again: a field that turns text into "
               "items would take it twice.")
    if not value:
        return ("%s is empty after typing: the page took the text out of the field. "
                "A tag or chip field does that when a comma or Enter turns it into an "
                "item, and a page that rewrites the field from its own state does it "
                "while it answers the focus. %s" % (selector, caution))
    if text.endswith(value):
        return ("%s holds only the last %d of %d characters: the page emptied the "
                "field while it was being typed, as a page that rewrites a field "
                "from its own state does when it answers the focus or another "
                "field's change. %s" % (selector, len(value), len(text), caution))
    return ("%s does not hold the text as typed: %s. It holds %s. Read the page "
            "before typing again." % (selector, _differences(text, value, secret),
                                      _shown(value, secret)))


def _differences(typed: str, held: str, secret: bool) -> str:
    """Where the field differs from what was typed, as the caller can act on it.

    ⛔ SAID, NOT LEFT TO BE NOTICED. This sentence used to be "typed into X;
    the page shows it as '...'" - which reads as success - and a caller had to
    compare 356 characters by eye to find that every newline, an apostrophe
    and a "W" were gone (Meta Business Suite, 2026-11-26). A secret is
    described by counts only."""
    import difflib

    ops = [op for op in difflib.SequenceMatcher(None, typed, held, autojunk=False).get_opcodes()
           if op[0] != "equal"]
    missing = sum(i2 - i1 for tag, i1, i2, _j1, _j2 in ops if tag in ("delete", "replace"))
    added = sum(j2 - j1 for tag, _i1, _i2, j1, j2 in ops if tag in ("insert", "replace"))
    counts = "%d of the %d characters typed %s missing or changed, and %d %s not from the text" % (
        missing, len(typed), "is" if missing == 1 else "are",
        added, "character is" if added == 1 else "characters are")
    if secret:
        return counts
    said = []
    for tag, i1, i2, j1, j2 in ops[:8]:
        where = "after %r" % typed[max(0, i1 - 12):i1] if i1 else "at the start"
        if tag == "delete":
            said.append("%r missing %s" % (typed[i1:i2], where))
        elif tag == "insert":
            said.append("%r added %s" % (held[j1:j2], where))
        else:
            said.append("%r became %r %s" % (typed[i1:i2], held[j1:j2], where))
    more = "; and %d more differences" % (len(ops) - 8) if len(ops) > 8 else ""
    return "%s (%s%s)" % (counts, "; ".join(said), more)


class Typed(str):
    """What `type_text` answers: the sentence, which is all a model reads, and
    `kept`, how many characters the field held afterwards - None when it is not
    a field whose text can be read back. `Work.typing` reports it as data
    (`TypingState.kept`), so that nothing has to count the characters in a
    sentence."""

    kept: Optional[int]

    def __new__(cls, sentence: str, kept: Optional[int]):
        self = super().__new__(cls, sentence)
        self.kept = kept
        return self


async def type_text(session, selector: str, text: str,
                    expect_origin: str | None = None,
                    expect_input_type: str | None = None,
                    mask_value: bool = False, strict: bool = False, frame=None,
                    single_write: bool = False) -> str:
    """Type into a field the way a person does, and say what the field kept.

    The engine's `fill`: focus, the typist's pause (longer while the page is
    still answering the focus), then every character through the keyboard at
    the session's rhythm, replacing what the field held; and a read of the
    field afterwards.

    ⛔ THE PAUSE IS THE ENGINE'S, NOT THIS SERVER'S. It stood here, between a
    `page.focus` and the `fill`, drawn by importing private names of the
    wrapper and copying the spread of its hesitations, because the engine's
    `fill` pressed the first key in the same breath as the focus. The engine
    now waits by itself, for every caller, so a second pause here would be
    one hesitation too many.

    ⛔ EVERY CHARACTER IS A KEY, HOWEVER LONG THE TEXT. Text past eighty
    characters used to go in through `insert_text`, described as a paste, and
    a page saw something no person produces: a composition with no key behind
    it, the whole text committed at once, after a clear that was an untrusted
    bare `input`. A real paste is Control, V, a `paste` event carrying the
    data and an `insertFromPaste` input, and the engine cannot produce one
    without writing to the clipboard - which in a headed browser on Windows is
    the person's own clipboard. Until it can, long text is typed; the call that
    would outlast a client's patience goes on in the background
    (`Work.typing`), so typing it still finishes.
    """
    if mask_value:
        from . import masked

        masked.validate(text, expect_origin)
        masked.registry(session).register(text)
        # A live watch must stop before the write, not just hide its next reply.
        if text and hasattr(session, "stop_watching"):
            await session.stop_watching()
    if expect_input_type is not None and expect_origin is None:
        raise ValueError("expect_input_type is only accepted together with expect_origin")
    if strict and expect_origin is None:
        raise ValueError("strict is only accepted together with expect_origin")
    if single_write and expect_origin is None:
        raise ValueError("single_write is only accepted together with expect_origin")
    # `frame` types into a field inside an iframe. With expect_origin the
    # engine compares the FIELD's own document origin - the frame's, never the
    # top page's - in the same step as the write.
    page = await frame_target(session, frame)
    if expect_origin is not None:
        return await _type_on_origin(page, selector, text, expect_origin, expect_input_type, strict,
                                     single_write)
    before = await _on_selector(session, selector, "typing",
                                lambda: _field_state(page, selector), on=page)
    try:
        await _on_selector(session, selector, "typing",
                           lambda: page.fill(selector, text, timeout=ACTION_TIMEOUT_MS), on=page)
    except Exception as exc:
        # The engine stops typing when the field loses the focus and does not
        # get it back, rather than send the rest to whatever has it (Meta
        # Business Suite's shortcuts navigated away on 2026-11-26). Say how
        # much of the text the field holds, so the caller can finish or redo.
        if "typing stopped after" not in str(exc):
            raise
        try:
            state = await _field_state(page, selector)
            held = state.get("value")
            secret = bool(before.get("secret") or state.get("secret"))
            holds = (" %s holds %s." % (selector, _shown(held, secret))
                     if held is not None else "")
        except Exception:
            holds = " What the field holds could not be read."
        raise RuntimeError("%s.%s Nothing was typed after that point; read the page "
                           "before typing again." % (
                               str(exc).split("fill: ", 1)[-1].strip().rstrip("."),
                               holds)) from exc
    after = await _field_state(page, selector)
    value = after.get("value")
    return Typed(what_the_field_kept(selector, text, before, after),
                 None if value is None else len(value))


GUARD_SETTLE_S = 0.75
GUARD_SINCE_START_S = 2.0
GUARD_ATTEMPTS = 3
#: How long after the write began a self-masking field may keep showing its
#: last character (PortalOne masks it after one second).
MASK_SETTLE_S = 5.0
#: ⛔ A FIELD THAT FORMATS ITS VALUE STILL KEPT IT. A card number typed as 16
#: digits reads back as "NNNN NNNN NNNN NNNN"; an exact comparison called that
#: "did not keep the value ... the write outcome is unknown" (Helcim,
#: 2026-10-26), and a caller told the outcome is unknown types again. A value
#: that differs only by the separators `masked.SEPARATORS` names is kept, and
#: the answer says the page reformatted it.
#:
#: ⛔ A FIELD THAT MASKS ITS OWN DISPLAY STILL KEPT IT. Some card forms
#: (One Inc PortalOne, 2026-11-16) keep the number in their own state and put
#: one bullet per digit into the input, so `el.value` reads
#: "•••• •••• •••• ••••". Nothing the page exposes can show WHICH digits it
#: kept, so this is weaker evidence than a match and is named as such: the
#: value must be mask glyphs and separators only, with exactly one glyph for
#: each character typed, and the answer says the page masked it. A caller
#: that cannot accept that evidence treats the answer as unconfirmed.
#:
#: ⛔ A MASKING PAGE MAY SHOW THE LAST CHARACTER BRIEFLY. PortalOne's
#: hide-input component shows "•••• •••• •••• •••1" for one second, then
#: masks that too. The first read-back landed inside that second and called
#: the write unknown (bug 20261116-172854-9fbd). That state - every glyph but
#: the last, which is the last character typed - is "settling": the read-back
#: keeps polling, for at most MASK_SETTLE_S after the write began.
#:
#: Fiserv CommerceHub (Home Depot, 2026-11-19, onepassword bug
#: 20261119-204326-1ae8) permanently shows the last four digits instead.
#: On a value of at least 12 characters, four matching digits after one
#: glyph per hidden character are a final masked display, not "settling".
#: Fiserv's security code field (Home Depot, 2026-11-19, onepassword bug
#: 20261119-222456-686e) shows the last digit typed for as long as the field
#: has focus, and masks it only on blur. On a value of exactly 3 or 4 ASCII
#: digits, a display still settling when MASK_SETTLE_S runs out is that final
#: display: one glyph per hidden digit, then the last digit typed.
_SHORT_CODE = re.compile(r"[0-9]{3,4}")

_GUARDED_STATE_JS = r"""(el, expected) => {
    if (el.ownerDocument.location.origin !== expected.origin ||
        !('value' in el)) return null;
    const bare = (s) => s.replace(/[\s.\/\-\u2010-\u2015\u2212]/g, '');
    const exact = el.value === expected.text;
    const kept = exact || (bare(el.value) !== '' && bare(el.value) === bare(expected.text));
    const glyph = (c) => c === '\u2022' || c === '\u25CF' || c === '*';
    const shown = Array.from(bare(el.value)), want = Array.from(bare(expected.text));
    if (!kept && want.length > 0 && shown.length === want.length && !want.some(glyph)) {
        if (shown.every(glyph)) return {kept: true, empty: false, exact: false, masked: true};
        const tail = want.slice(-4).join('');
        if (want.length >= 12 && /^[0-9]{4}$/.test(tail) && shown.slice(-4).join('') === tail &&
            shown.slice(0, -4).every(glyph)) {
            return {kept: true, empty: false, exact: false, masked: true, tail: 4};
        }
        // One Inc's PortalOne shows the last character typed for a second
        // before masking it too: still settling, not yet an outcome.
        if (shown.slice(0, -1).every(glyph) && shown[shown.length - 1] === want[want.length - 1]) {
            return {kept: false, empty: false, exact: false, settling: true};
        }
    }
    return {kept: kept, empty: el.value === '', exact: exact};
}"""


def _guarded_state_valid(state, text: str) -> bool:
    """Kept (and empty exactly when nothing was to be typed), or positively
    empty; anything else - null, a wrong shape - is an unknown outcome."""
    if not isinstance(state, dict) or set(state) - {"kept", "empty", "exact", "masked", "settling", "tail"}:
        return False
    if "tail" in state and (state.get("masked") is not True or state.get("empty") is not False
                            or type(state["tail"]) is not int or state["tail"] != 4):
        return False
    if "settling" in state:
        return state == {"kept": False, "empty": False, "exact": False, "settling": True}
    if "masked" in state and (state["masked"] is not True or state.get("kept") is not True
                              or state.get("exact") is not False):
        return False
    kept, empty = state.get("kept"), state.get("empty")
    if not isinstance(kept, bool) or not isinstance(empty, bool):
        return False
    if "exact" in state and not isinstance(state["exact"], bool):
        return False
    return empty == (not text) if kept else empty


async def _type_on_origin(page, selector, text, expect_origin, expect_input_type,
                          strict=False, single_write=False) -> str:
    """Origin-locked write, then a read back of the same field.

    strict makes the engine refuse a selector that matches more than one
    element, before anything is written. A caller that checked the field from
    page script needs it: the engine resolves from a privileged world in which
    closed shadow roots are open, so a non-strict write can land on a matching
    input inside one, which that caller never saw. The read back is strict too,
    so it cannot confirm a different field than the one written.

    ⛔ single_write MAKES ONE GUARDED WRITE, NEVER A SECOND. A field read back
    empty is otherwise written again (at most GUARD_ATTEMPTS in all), which
    is right for a render that erased an autofill and wrong for a code field
    that submits itself on its last character and then empties: Chase's
    one-box sign-in code (#otpInput-input, 2026-12-25) would take the same
    code up to three times, and a bank locks a login after repeated failures.
    With single_write an empty read back is an error that says so, and the
    outcome is unknown, because the page may have taken the value first.
    """
    began = time.monotonic()
    kwargs = {"timeout": ACTION_TIMEOUT_MS, "expect_origin": expect_origin}
    if expect_input_type is not None:
        kwargs["expect_input_type"] = expect_input_type
    if strict:
        kwargs["strict"] = True
    for attempt in range(GUARD_ATTEMPTS):
        try:
            await page.fill(selector, text, **kwargs)
        except Exception as exc:
            if attempt == 0 and "nothing was written" in str(exc):
                raise RuntimeError(
                    "expect_origin refused: the field's page is not on the expected origin "
                    "or the field changed; nothing was written") from None
            # The engine resolves strictly before it writes anything, so a
            # strict violation on the first attempt is a refusal, not an
            # unknown outcome. Its text lists the matches; it is not quoted.
            if attempt == 0 and strict and "strict mode violation" in str(exc):
                raise RuntimeError(
                    "expect_origin refused: the selector matches more than one element, "
                    "counting closed shadow roots; nothing was written") from None
            # A repeat refusal cannot undo an earlier write. Engine diagnostics
            # can contain the credential, so neither quote nor diagnose them.
            raise RuntimeError(
                "typing with expect_origin failed; the write outcome is unknown") from None

        until = max(time.monotonic() + GUARD_SETTLE_S, began + GUARD_SINCE_START_S)
        while True:
            try:
                state = await asyncio.wait_for(page.eval_on_selector(
                    selector, _GUARDED_STATE_JS, {"origin": expect_origin, "text": text},
                    **({"strict": True} if strict else {})), 5)
            except Exception:
                raise RuntimeError(
                    "the origin-locked field could not be read back; the write outcome is unknown") from None
            if not _guarded_state_valid(state, text):
                raise RuntimeError(
                    "the origin-locked field did not keep the value or could not be read back; "
                    "the write outcome is unknown. Read the page before typing again")
            if state.get("settling"):
                if time.monotonic() - began >= MASK_SETTLE_S:
                    if _SHORT_CODE.fullmatch(text):
                        return (f"typed into {selector}; the page masked it, showing one bullet "
                                "for each character typed except the last 1, which it shows")
                    raise RuntimeError(
                        "the origin-locked field did not keep the value or could not be read back; "
                        "the write outcome is unknown. Read the page before typing again")
                await asyncio.sleep(0.1)
                continue
            if not state["kept"]:
                # A first-focus model render can erase an autofill. Only a
                # positively empty field permits another origin/type-locked write.
                if single_write:
                    raise RuntimeError(
                        "the page emptied the origin-locked field after one write; "
                        "single_write is on, so it was not written again; the outcome "
                        "is unknown (the page may have taken the value before emptying "
                        "the field). Read the page before typing again")
                if text and attempt + 1 < GUARD_ATTEMPTS:
                    break
                raise RuntimeError(
                    "the page emptied the origin-locked field after each of three writes; "
                    "nothing is held there now; do not retry automatically")
            if time.monotonic() >= until:
                if state.get("masked") is True:
                    if state.get("tail") == 4:
                        return (f"typed into {selector}; the page masked it, showing one bullet "
                                "for each character typed except the last 4, which it shows")
                    return (f"typed into {selector}; the page masked it, showing one "
                            "bullet for each character typed and none of the characters")
                if state.get("exact") is False:
                    return (f"typed into {selector}; the page reformatted it, adding or "
                            "removing only spaces, dashes, dots or slashes")
                return f"typed into {selector}"
            await asyncio.sleep(0.1)


async def select_option(session, selector: str, value: str, frame=None) -> str:
    """Choose an option in a `<select>`, by its value OR by its visible label.

    ⛔ IT EXISTS BECAUSE ITS ABSENCE PUSHED MODELS INTO A DETECTABLE WORKAROUND.
    Measured on a four-field form: with no way to set a select, the model clicked
    it, pressed ArrowDown twice hoping to land on the right row, could not tell
    whether it had, and finally set `select.value` through `browser_evaluate`.
    That last step is script injection into the page - it skips the humanised
    path entirely and produces a change the site never saw a real interaction
    for. A missing tool is not a neutral gap: the model routes around it, and the
    route it finds is worse than the tool would have been.

    BOTH value and label, because a model reads the page and what a page shows
    is the LABEL. Asking it for the `value` attribute means asking it to read
    markup it may never have fetched, and a tool that needs the caller to know a
    hidden attribute is a tool that gets used wrong.

    ⛔ ONE ATTEMPT, BECAUSE THE DRIVER ALREADY MATCHES BOTH. `value=` reaches it
    as `valueOrLabel`, which selects an option whose value OR whose label is
    the string. This used to try the value and then, on failure, the label -
    and the second attempt could only fail where the first had, after waiting
    its own full timeout. Measured: a selector matching nothing failed after
    30.2 s, two timeouts, where a click on the same selector took 15.1 s.
    `tests/test_a_failed_selector_says_what_to_do.py` holds the driver to that
    mapping, and `tests/mcp_server/test_shadow_roots.py` to a label chosen on a
    real page.
    """
    page = await frame_target(session, frame)

    async def choose():
        try:
            return await page.select_option(selector, value=value, timeout=ACTION_TIMEOUT_MS)
        except Exception as exc:
            # ⛔ THE SELECT WAS FOUND AND HAS NO SUCH OPTION, which the driver
            # says as `error:optionsnotfound` and the diagnosis below cannot
            # see: it looks at the element, finds it fine, and called the
            # failure "momentary" - advice to try again what can never work.
            # It is the same fact as an empty answer, so it takes the same road.
            if "optionsnotfound" in str(exc):
                return []
            raise

    chosen = await _on_selector(session, selector, "select", choose, on=page)
    if not chosen:
        # Playwright can also answer with an empty list rather than raising
        # when nothing matched, so a caller reading only the exception would
        # believe it had worked and go on to submit a form that never changed.
        raise RuntimeError(
            f"no option in {selector} has the value or the label {value!r}")
    # Which of the two it matched, read off what was chosen rather than
    # guessed: an option whose value is the string was matched by its value.
    how = "value" if value in chosen else "label"
    return f"selected {selector} by {how}: {chosen}"


# ── files, picked the way a person picks them ──────────────────────────────
#
# ⛔ WITHOUT THIS, AN UPLOAD WAS IMPOSSIBLE, AND IMPOSSIBLE IS NOT NEUTRAL. A
# file input takes nothing from the keyboard and nothing from browser_evaluate,
# so a credit application's "Supporting Documents" page (measured 2026-10-01)
# was the end of the road: the model could click "Add Document", watch a chooser
# open that no tool could answer, and stop. The way past it a model finds next
# is script - a DataTransfer built in the page and assigned to `input.files`,
# which is exactly the untrusted change this package exists to avoid.
#
# The file chooser is what a person uses, so the chooser is what this answers:
# the real pointer clicks what opens it and the files go in through the
# engine's own file-input path, with the input and change events a picked file
# produces, after the time a person takes to pick them.
#
# ⛔ AND A HIDDEN INPUT IS OPENED THROUGH WHAT A PERSON CLICKS, NEVER FED. The
# usual shape is a styled button or label in front of an `<input type=file>`
# nobody can see, and the first version gave such an input the files directly:
# the page then heard `input` and `change` on a control no pointer had touched,
# with no click anywhere before it, which no person can produce. So the label
# that opens it is clicked instead, and when there is none the caller is told
# to name the button that does.
#
# ⛔ AND IT READS ONLY FROM DIRECTORIES SOMEBODY NAMED. This hands a local file
# to a remote page, and the model choosing the path is driven by pages it has
# read. With no list there are no uploads at all, rather than a default that
# would have to guess which part of a disk is safe to send away.

#: The directories files may be uploaded from, separated by os.pathsep.
UPLOAD_DIRS_ENV = "INVISIBLE_MCP_UPLOAD_DIRS"
#: Per file. A form upload past this is not a document, and a typo naming a
#: disk image should not take the browser down with it.
UPLOAD_MAX_BYTES = 50 * 1024 * 1024
UPLOAD_MAX_FILES = 20
#: All the files of one call together. Each is copied into a snapshot inside
#: the one shared browser process and kept for an hour, so twenty files at the
#: per-file limit would be a gigabyte copied and held for one call.
UPLOAD_MAX_TOTAL_BYTES = 100 * 1024 * 1024

#: A hand aims at a box, so an input of 1px or less sends it to the label
#: (`_opener`); what the style hides is clean.STYLE_HIDES_JS, as everywhere.
_HAND_CAN_AIM_JS = clean.STYLE_HIDES_JS + """
  function handCanAim(el) {
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1 && !styleHides(getComputedStyle(el));
  }
"""

#: `overlay` is a file input drawn at opacity 0 and stretched over the drop
#: zone it belongs to - react-dropzone and most Tailwind uploaders. It is laid
#: out, not display:none or visibility:hidden, and it is what a person's click
#: lands on, so the click on it is the person's own: "hit" when it is the hit
#: target at its own centre, "offscreen" when its centre is outside the
#: viewport and only the click (which scrolls first and hit-tests again) can
#: tell. Only the input itself may be transparent: a drop zone that is itself
#: at opacity 0 is not one a person can see to click. Something else on top
#: is reported as `covered_by`, and the input stays hidden.
#:
#: Measured 2026-10-21 on Helcim's product import: its one file input is
#: exactly this, over the "browse" link, so the input was refused as hidden
#: and "text=browse" was refused as covered by it, and no selector reached it.
_FILE_INPUT_JS = """el => {""" + _HAND_CAN_AIM_JS + """
  const file = el.tagName === "INPUT" && (el.type || "").toLowerCase() === "file";
  const out = {file: file, multiple: !!el.multiple, shown: handCanAim(el), overlay: false};
  if (!file || out.shown) return out;
  const r = el.getBoundingClientRect();
  if (!(r.width > 1 && r.height > 1)) return out;
  const s = getComputedStyle(el);
  if (s.display === "none" || s.visibility === "hidden" || s.pointerEvents === "none") return out;
  if (el.disabled) return out;
  // display:none or visibility:hidden on an ancestor; opacity is left out on
  // purpose, because the input's own opacity is the one being excused.
  if (typeof el.checkVisibility === "function"
      && !el.checkVisibility({visibilityProperty: true})) return out;
  for (let n = el.parentElement || (el.getRootNode() || {}).host; n;
       n = n.parentElement || (n.getRootNode() || {}).host) {
    if (transparent(getComputedStyle(n))) return out;
  }
  const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
  if (!(cx >= 0 && cy >= 0 && cx < innerWidth && cy < innerHeight)) {
    out.overlay = "offscreen";
    return out;
  }
  const root = el.getRootNode ? el.getRootNode() : document;
  const hit = (root.elementFromPoint ? root : document).elementFromPoint(cx, cy);
  if (hit === el) {
    out.overlay = "hit";
  } else if (hit) {
    out.covered_by = hit.tagName.toLowerCase() + (hit.id ? "#" + hit.id : "")
      + ((hit.innerText || "").trim() ? " (" + hit.innerText.trim().replace(/\\s+/g, " ").slice(0, 40) + ")" : "");
  }
  return out;
}"""
_FILE_NAMES_JS = "el => el.files ? Array.from(el.files, f => f.name) : null"


class UploadDirectoryError(RuntimeError):
    pass


def upload_dirs(env=None) -> list[str]:
    """The directories named in INVISIBLE_MCP_UPLOAD_DIRS. A relative entry is
    refused rather than resolved against wherever the server started.

    ⛔ AND SO IS ONE THAT RESOLVES SOMEWHERE ELSE. Resolving the entry would let
    whoever can replace it with a symlink choose the root: a staging directory
    turned into a link to its parent widens every upload to the parent's whole
    tree, silently. An entry whose real path is not itself (a link anywhere in
    it, or a directory that does not exist) turns uploads off with the reason.
    """
    raw = (os.environ if env is None else env).get(UPLOAD_DIRS_ENV, "")
    dirs = []
    for entry in (e.strip() for e in raw.split(os.pathsep)):
        if not entry:
            continue
        if not os.path.isabs(entry):
            raise UploadDirectoryError(
                f"{UPLOAD_DIRS_ENV} names {entry!r}, which is not an absolute path")
        named = os.path.normpath(entry)
        real = os.path.realpath(named)
        # Compared as this system compares paths: `c:/tmp` and `C:/tmp` are
        # one directory on Windows, and only a link makes them two.
        if os.path.normcase(real) != os.path.normcase(named) or not os.path.isdir(real):
            raise UploadDirectoryError(
                f"{UPLOAD_DIRS_ENV} names {entry!r}, which is not a directory at "
                f"that exact path (it resolves to {real!r}); uploads are off")
        dirs.append(real)
    return dirs


def uploadable(paths, env=None) -> list[str]:
    """The files `paths` names, resolved, or the reason they may not be sent.

    Each must be absolute, a regular file once symlinks are followed, readable,
    under UPLOAD_MAX_BYTES, inside one of the named directories, and below it
    through no hidden component (`.ssh`, `.env`, `.git`): those hold keys more
    often than documents.

    This is the early answer, before any page is touched. What is uploaded is
    decided again by `snapshot_files`, on the open file rather than on its name.
    """
    if isinstance(paths, str) or not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError("paths is a list of one or more absolute file paths")
    if len(paths) > UPLOAD_MAX_FILES:
        raise ValueError(f"at most {UPLOAD_MAX_FILES} files in one upload")
    dirs = upload_dirs(env)
    if not dirs:
        raise RuntimeError(
            f"uploads are off: {UPLOAD_DIRS_ENV} names no directory files may be "
            "uploaded from")
    out, total = [], 0
    for path in paths:
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ValueError(f"{path!r} is not an absolute path")
        _no_stream(path)
        real = os.path.realpath(path)
        _no_stream(real)
        home = _home(real, dirs)
        if home is None:
            raise PermissionError(
                f"{path} is not inside a directory uploads may come from "
                f"({os.pathsep.join(dirs)})")
        _no_hidden(path, real, home)
        try:
            st = os.stat(real)
        except OSError as exc:
            raise FileNotFoundError(f"{path}: {exc.strerror or exc}") from None
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path} is not a regular file")
        if st.st_size > UPLOAD_MAX_BYTES:
            raise ValueError(f"{path} is {st.st_size} bytes, over the "
                             f"{UPLOAD_MAX_BYTES}-byte limit for one file")
        if not os.access(real, os.R_OK):
            raise PermissionError(f"{path} is not readable")
        if real in out:
            raise ValueError(f"{path} is named twice")
        total += st.st_size
        if total > UPLOAD_MAX_TOTAL_BYTES:
            raise ValueError(f"these files come to more than {UPLOAD_MAX_TOTAL_BYTES} "
                             "bytes together; upload them in more than one call")
        out.append(real)
    return out


def _home(real: str, dirs: list[str]):
    """The named directory `real` lies in, or None.

    Compared as this system compares paths, without case on Windows, where
    `commonpath` keeps the case of what it is given: `c:/up/a.pdf` under
    `C:/up` read as outside it. And a path on another drive than a directory
    is simply not in it, which `commonpath` says by raising.
    """
    key = os.path.normcase(real)
    for d in dirs:
        with swallow("a path on another drive is not inside this directory"):
            if os.path.commonpath([key, os.path.normcase(d)]) == os.path.normcase(d):
                return d
    return None


def _no_stream(path: str) -> None:
    """Refuse an NTFS alternate data stream, `a.pdf:Zone.Identifier`.

    On Windows a colon after the drive names a stream inside the file, and a
    stream is opened, sized and copied like the file itself - so the guard
    above would send the mark of the web a download carries, or anything else
    hidden in a stream, under the file's own name. Elsewhere a colon is an
    ordinary character in a name.
    """
    if os.name == "nt" and ":" in os.path.splitdrive(path)[1]:
        raise ValueError(f"{path} names an alternate data stream, not a file; not sent")


def _no_hidden(path: str, real: str, home: str) -> None:
    rel = os.path.relpath(real, home)
    hidden = [c for c in rel.split(os.sep) if c.startswith(".")] if rel != "." else []
    if hidden:
        raise PermissionError(f"{path} lies under a hidden name ({hidden[0]}); not sent")


def _opened_path(fd: int, real: str, st) -> str:
    """Where the OPEN file actually is. On Linux the kernel says so; elsewhere
    the name must still lead to the very file that was opened."""
    proc = f"/proc/self/fd/{fd}"
    if os.path.islink(proc):
        where = os.readlink(proc)
        # A file unlinked after it was opened is still the file that was
        # opened; the kernel marks its old name rather than giving it a new one.
        if where.endswith(" (deleted)") and os.fstat(fd).st_nlink == 0:
            where = where[: -len(" (deleted)")]
        return where
    now = os.stat(real)
    if (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
        raise PermissionError(f"{real} changed while it was being read; not sent")
    return real


#: ⛔ A SNAPSHOT LIVES AS LONG AS THE BROWSER IT WAS GIVEN TO. Firefox reads a
#: picked file's bytes when the page sends it, not when it is picked, so the
#: copy must outlast the call; it is handed to the session, which removes it
#: when the browser closes (`StealthSession.keep_until_closed`). One left by a
#: process that ended without closing its browsers is removed by the next
#: upload, once that process is gone: its id is in the directory's name.
#: Copies used to be kept for an hour after their call and removed only by a
#: later upload, so a server that closed left them in %TEMP% for good.


def snapshot_files(files: list[str], env=None, *, snapshot_root=None) -> list[str]:
    """Private copies of `files`, checked on the open file, not on its name.

    ⛔ THE NAME IS NOT THE FILE. `uploadable` resolves and stats a path, and a
    chooser is answered seconds later; in a directory other processes write to
    (a staging directory several sessions share), the name can be pointed at
    something else in between, and the engine would read whatever it names by
    then. So each file is opened without following a final link, the OPEN file
    is checked - regular, within the limit, really inside an allowed directory
    and under no hidden name - and its bytes are copied into a fresh owner-only
    directory. That copy is what the engine is given, and nothing else can
    write to it.
    """
    dirs = upload_dirs(env)
    _expire_snapshots()
    root = tempfile.mkdtemp(prefix="%s%d-" % (_SNAPSHOT_PREFIX, os.getpid()),
                            dir=snapshot_root)
    try:
        out, total = [], 0
        for i, real in enumerate(files):
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            try:
                fd = os.open(real, flags)
            except OSError as exc:
                raise PermissionError(f"{real} could not be opened as a plain file "
                                      f"({exc.strerror or exc}); not sent") from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"{real} is not a regular file")
                actual = os.path.realpath(_opened_path(fd, real, st))
                home = _home(actual, dirs)
                if home is None:
                    raise PermissionError(
                        f"{real} is no longer inside a directory uploads may come from; not sent")
                _no_hidden(real, actual, home)
                os.makedirs(os.path.join(root, str(i)), mode=0o700)
                # The name checked and shown is the one the caller gave, never
                # one read back from the descriptor: that can carry the
                # kernel's " (deleted)" mark, and a portal checks extensions.
                dest = os.path.join(root, str(i), os.path.basename(real))
                size = 0
                with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                       | getattr(os, "O_BINARY", 0), 0o600), "wb") as copy:
                    while chunk := os.read(fd, 1 << 20):
                        size += len(chunk)
                        total += len(chunk)
                        if size > UPLOAD_MAX_BYTES:
                            raise ValueError(f"{real} is over the {UPLOAD_MAX_BYTES}-byte "
                                             "limit for one file")
                        if total > UPLOAD_MAX_TOTAL_BYTES:
                            raise ValueError(f"these files came to more than "
                                             f"{UPLOAD_MAX_TOTAL_BYTES} bytes together")
                        copy.write(chunk)
                out.append(dest)
            finally:
                os.close(fd)
        return out
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise


_SNAPSHOT_PREFIX = "invisible-upload-"


def _expire_snapshots() -> None:
    """Snapshots left by processes that are no longer running."""
    base = tempfile.gettempdir()
    with swallow("a snapshot directory that cannot be listed is left alone"):
        for name in os.listdir(base):
            path = os.path.join(base, name)
            if not name.startswith(_SNAPSHOT_PREFIX) or os.path.islink(path):
                continue
            owner = name[len(_SNAPSHOT_PREFIX):].split("-", 1)[0]
            if owner.isdigit() and process.alive(int(owner)):
                continue
            with swallow("another process may expire it first"):
                shutil.rmtree(path)


#: Which label opens a hidden file input: the first of its labels a person can
#: see, as `for` (pointing at it by id) or `wrap` (the input inside it), with
#: the position among the labels that share the same `for`. None when no label
#: is shown, which leaves the caller to name the button that opens it.
_OPENER_JS = """el => {""" + _HAND_CAN_AIM_JS + """
  for (const l of (el.labels || [])) {
    if (!handCanAim(l)) continue;
    if (l.contains(el)) return {how: "wrap"};
    if (l.htmlFor && l.htmlFor === el.id) {
      const root = l.getRootNode();
      const same = Array.from(root.querySelectorAll("label")).filter(x => x.htmlFor === el.id);
      return {how: "for", id: el.id, nth: same.indexOf(l) + 1, of: same.length};
    }
  }
  return null;
}"""


async def _opener(page, selector: str, target: dict) -> str:
    """The selector a person would click to open this input's chooser.

    The input itself when it is shown, or when it is a transparent overlay a
    person's click lands on (see `_FILE_INPUT_JS`); for a hidden one, the label
    in front of it. A hidden input with no shown label is refused with what to pass
    instead: whatever opens it is a button the page wired by script, and only
    the caller can see which one it is.
    """
    if not target["file"] or target["shown"] or target.get("overlay") == "hit":
        return selector
    found = await page.eval_on_selector(selector, _OPENER_JS)
    if not found and target.get("overlay") == "offscreen":
        # The click scrolls it into view and refuses it if it is covered there.
        return selector
    if not found and target.get("covered_by"):
        raise RuntimeError(
            f"{selector} is a transparent file input, and {target['covered_by']} "
            "covers it, so a click would land on that instead and no label on "
            "the page opens it. Deal with what is on top first, or give the "
            "selector of the button or link that opens it (browser_snapshot "
            "lists it).")
    if not found:
        raise RuntimeError(
            f"{selector} is a hidden file input, and no label on the page opens "
            "it. A page cannot get files into a hidden input without somebody "
            "clicking what opens it, so give the selector of the button or link "
            "that does (browser_snapshot lists it).")
    if found["how"] == "wrap":
        return f"{selector} >> xpath=ancestor::label[1]"
    css = "label[for=%s]" % json.dumps(found["id"])
    return css if found["of"] == 1 else ":nth-match(%s, %d)" % (css, found["nth"])


async def _open_chooser(session, opener: str, on=None):
    """Click what opens the chooser, with the real pointer, and return it.

    The wait for the chooser starts with the click and is not bounded by it:
    the click has its own action timeout, and a chooser that has not opened an
    action timeout after the click has landed is one the click does not open.
    """
    page = session.page()
    where = on if on is not None else page   # the page, or the frame the opener is in
    waiter = asyncio.ensure_future(page.wait_for_event("filechooser", timeout=0))
    try:
        await _on_selector(session, opener, "click",
                           lambda: where.click(opener, timeout=ACTION_TIMEOUT_MS), on=where)
        return await asyncio.wait_for(waiter, ACTION_TIMEOUT_MS / 1000)
    except asyncio.TimeoutError:
        raise RuntimeError(
            f"clicking {opener} opened no file chooser. Give the selector of the "
            "<input type=file>, or of the button or label that opens it "
            "(browser_snapshot lists both).") from None
    finally:
        waiter.cancel()


async def upload_files(session, selector: str, paths, *, env=None, snapshot_root=None,
                       frame=None) -> str:
    """Attach local files to a file input, through its file chooser.

    The files are checked before any page is touched, the thing that opens the
    chooser is clicked with the real pointer, the chooser is answered through
    the wrapper's standard `FileChooser.set_files` - which hands the files over
    after the time a person takes to find and confirm one, drawn from the
    session's own hand - and the input is read back.
    """
    named = uploadable(paths, env=env)
    # `frame` attaches to an input inside an iframe: the chooser still opens on
    # the page, but what opens it is clicked, and the input read, in the frame.
    page = await frame_target(session, frame)
    target = await _on_selector(session, selector, "upload",
                                lambda: page.eval_on_selector(selector, _FILE_INPUT_JS), on=page)
    if len(named) > 1 and target["file"] and not target["multiple"]:
        raise RuntimeError(f"{selector} takes one file; upload them one at a time")
    opener = await _opener(page, selector, target)
    files = snapshot_files(named, env=env, snapshot_root=snapshot_root)
    session.keep_until_closed(os.path.dirname(os.path.dirname(files[0])))
    chooser = await _open_chooser(session, opener, on=page)
    if len(files) > 1 and not chooser.is_multiple():
        raise RuntimeError(
            f"the chooser {opener} opened takes one file; nothing was attached. "
            "Upload them one at a time")
    await chooser.set_files(files, timeout=ACTION_TIMEOUT_MS)
    held = await _held(chooser.element.evaluate(_FILE_NAMES_JS))

    names = ", ".join(os.path.basename(f) for f in named)
    how = "picked in the file chooser" if opener == selector else (
        "picked in the file chooser its label %s opened" % opener)
    said = f"attached {len(files)} file{'s' if len(files) != 1 else ''} to {selector} ({how}): {names}"
    want = [os.path.basename(f) for f in files]
    if held is None or held == want:
        return said
    if not held:
        return said + ("; the input is empty again, which is what a page that "
                       "uploads on change and then resets the input does - check "
                       "the page for the files")
    return said + f"; the input now holds: {', '.join(held)}"


async def _held(read):
    """What the input holds after the upload, or None when it cannot be read
    (a page that replaced the input once it had the files)."""
    with swallow("an input the page replaced after taking the files"):
        return await read
    return None


DOWNLOAD_DIRS_ENV = "INVISIBLE_MCP_DOWNLOAD_DIRS"
#: The ssh name a caller reaches this machine by, when callers run elsewhere.
#: An MCP served over HTTP is often on another machine than the agent using it,
#: and a path in an answer reads as a path on the agent's own disk. Measured
#: 2026-10-24: a session on a Mac opened a download's /home/... path locally,
#: macOS treated /home as a network volume, and the whole agent process blocked
#: in the kernel waiting on a privacy prompt nobody could see. With this set,
#: every answer that names a file or directory says which machine it is on and
#: gives the scp command that copies it.
FILE_HOST_ENV = "INVISIBLE_MCP_FILE_HOST"


def file_host() -> str:
    """The ssh name callers reach this machine by, or "" when callers share
    its disk. Read from the process, never from a caller's environment."""
    return os.environ.get(FILE_HOST_ENV, "").strip()


def _host_name(ssh_name: str) -> str:
    name = socket.gethostname().split(".")[0]
    return name if name and name != ssh_name else ""


def _on(ssh_name: str) -> str:
    name = _host_name(ssh_name)
    return f"{name} (ssh {ssh_name})" if name else ssh_name


def remote_file(path: str) -> dict:
    """What an answer naming a saved file adds when callers run elsewhere:
    the machine it is on, and how to copy it. Empty when they do not."""
    ssh_name = file_host()
    if not ssh_name:
        return {}
    fetch = f"scp {ssh_name}:{shlex.quote(path)} <local-dir>"
    return {"host": _host_name(ssh_name) or ssh_name, "fetch": fetch,
            "where": (f"this file is on {_on(ssh_name)}, the machine the browser runs "
                      f"on, not necessarily yours. Unless you run there, do not open "
                      f"the path locally; copy it with: {fetch}")}


def remote_dir_lines(upload_dir=None, download_dir=None) -> str:
    """The lines browser_open and browser_status add under `upload dir:` and
    `download dir:` when callers run elsewhere. Kept on lines of their own so
    the path after each label stays exactly the path."""
    ssh_name = file_host()
    if not ssh_name or (upload_dir is None and download_dir is None):
        return ""
    out = [f"files host: {_on(ssh_name)}. These directories are on the machine the "
           "browser runs on, not necessarily yours; unless you run there, do not "
           "open them locally"]
    if upload_dir is not None:
        out.append(f"upload with: scp <local-file> {ssh_name}:{shlex.quote(str(upload_dir) + '/')}")
    if download_dir is not None:
        out.append(f"fetch with: scp {ssh_name}:{shlex.quote(str(download_dir) + '/<file>')} <local-dir>")
    return "\n" + "\n".join(out)
DOWNLOAD_MAX_BYTES = 200 * 1024 * 1024
DOWNLOAD_TIMEOUT_MAX_S = 300
#: A PDF attachment is both shown in a tab and saved; once the shown copy has
#: arrived this long without a saved one, the shown copy is taken.
SAVED_COPY_GRACE_S = 2.0
_POLL_S = 0.25
#: A shown document whose body cannot be read yet is asked again this many
#: times, a second apart, before the saved copy is all that is waited for. A
#: download diverted to disk never has a body; a document still settling in a
#: tab the site just opened can fail the first read and answer the next.
BODY_TRIES = 3


class DownloadDirectoryError(RuntimeError):
    pass


class _DownloadRefusal(ValueError):
    pass


def _byte_setting(name, default, minimum):
    value = os.environ.get(name, str(default))
    if not value.isascii() or not value.isdecimal() or int(value) < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return int(value)


def _free_bytes(directory):
    if hasattr(os, "statvfs"):
        fs = os.statvfs(directory)
        return fs.f_bavail * fs.f_frsize
    return shutil.disk_usage(directory).free  # Windows


@dataclass(frozen=True)
class _DownloadLimits:
    maximum: int
    ceiling: int
    reserve: int

    @classmethod
    def configured(cls, max_bytes=None):
        ceiling = _byte_setting("INVISIBLE_MCP_DOWNLOAD_MAX_BYTES", 64 << 30, 1)
        maximum = min(DOWNLOAD_MAX_BYTES, ceiling) if max_bytes is None else max_bytes
        if type(maximum) is not int or not 0 < maximum <= ceiling:
            raise ValueError(f"max_bytes must be a positive integer up to the {ceiling}-byte ceiling")
        return cls(maximum, ceiling, _byte_setting("INVISIBLE_MCP_DOWNLOAD_RESERVE_BYTES", 2 << 30, 0))

    def oversize(self):
        return (f"the file is over the {self.maximum}-byte limit; max_bytes can raise it "
                f"up to the {self.ceiling}-byte ceiling; nothing was saved")

    def check_size(self, size):
        if size > self.maximum:
            raise _DownloadRefusal(self.oversize())

    def check_space(self, free, needed=0):
        if needed > free - self.reserve:
            raise _DownloadRefusal(f"insufficient disk space: {free} bytes free, {needed} more needed "
                                   f"with a {self.reserve}-byte reserve; nothing was saved")


def download_dirs(env=None) -> list[str]:
    """The directories named in INVISIBLE_MCP_DOWNLOAD_DIRS, held to the same
    rules as the upload ones: absolute, and each its own real path."""
    return _named_dirs(DOWNLOAD_DIRS_ENV, "downloads", env, error_type=DownloadDirectoryError)


def download_target(save_to=None, env=None) -> str:
    """The directory a download is saved into, made if it is missing, or the
    reason it may not be. Decided BEFORE anything is clicked."""
    dirs = download_dirs(env)
    if not dirs:
        raise RuntimeError(
            f"downloads are off: {DOWNLOAD_DIRS_ENV} names no directory files "
            "may be saved into")
    if not save_to:
        return dirs[0]
    if not isinstance(save_to, str) or not os.path.isabs(save_to):
        raise ValueError(f"save_to {save_to!r} is not an absolute directory path")
    named = os.path.normpath(save_to)
    home = _home(named, dirs)
    if home is None:
        raise PermissionError(
            f"{save_to} is not inside a directory downloads may be saved into "
            f"({os.pathsep.join(dirs)})")
    _no_hidden(save_to, named, home)
    parts = Path(named).relative_to(home).parts
    if os.open in os.supports_dir_fd and os.listdir in os.supports_fd:
        with _download_directory(home, {DOWNLOAD_DIRS_ENV: os.pathsep.join(dirs)}) as root_fd:
            fd = os.dup(root_fd)
            try:
                for part in parts:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    try:
                        child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                        dir_fd=fd)
                    except OSError as exc:
                        raise PermissionError(
                            "Download destination component is not a plain directory") from exc
                    os.close(fd)
                    fd = child
            finally:
                os.close(fd)
        if os.path.realpath(named) != named:
            raise PermissionError("Download destination changed during creation")
        return named
    here = Path(home)
    for part in parts:
        here = here / part
        here.mkdir(mode=0o700, exist_ok=True)
        if here.is_symlink() or here.resolve() != here:
            raise PermissionError(
                f"{here} is not a directory (a link or a file); nothing saved")
    if os.path.normcase(os.path.realpath(named)) != os.path.normcase(named):
        raise PermissionError(f"{save_to} resolves somewhere else; nothing saved")
    if not os.access(named, os.W_OK | os.X_OK):
        raise PermissionError(f"{save_to} is not writable")
    return named


def write_network_ndjson(rows, *, save_to, env, max_bytes: int) -> dict:
    if max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    directory = download_target(save_to, env)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    name = "network-%s-%s.ndjson" % (stamp, secrets.token_hex(3))
    path = os.path.join(directory, name)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    written, size, truncated = 0, 0, False
    with _download_directory(directory, os.environ if env is None else env) as dir_fd:
        fd = os.open(name if dir_fd is not None else path, flags, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as out:
                for row in rows:
                    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
                    if size + len(line) > max_bytes:
                        truncated = True
                        break
                    out.write(line)
                    written += 1
                    size += len(line)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            with swallow("a partial network file that cannot be removed is reported by the raise"):
                os.unlink(name if dir_fd is not None else path, dir_fd=dir_fd)
            raise
    return {"path": path, "written": written, "bytes": size, "truncated": truncated,
            **remote_file(path)}


def _named_dirs(var: str, what: str, env=None, *, error_type=RuntimeError) -> list[str]:
    raw = (os.environ if env is None else env).get(var, "")
    dirs = []
    for entry in (e.strip() for e in raw.split(os.pathsep)):
        if not entry:
            continue
        if not os.path.isabs(entry):
            raise error_type(f"{var} names {entry!r}, which is not an absolute path")
        named = os.path.normpath(entry)
        real = os.path.realpath(named)
        if os.path.normcase(real) != os.path.normcase(named) or not os.path.isdir(real):
            raise error_type(
                f"{var} names {entry!r}, which is not a directory at that exact "
                f"path (it resolves to {real!r}); {what} are off")
        dirs.append(real)
    return dirs


def safe_filename(name, fallback: str = "download") -> str:
    """A file name a page suggested, made safe to create: its last path
    component only, no control or reserved characters, no leading dot, and
    short enough for any filesystem."""
    name = os.path.basename(str(name or "").replace("\\", "/"))
    name = "".join(c for c in name if c.isprintable() and c not in '<>:"/|?*')
    name = name.strip(" .") or fallback
    if name.split(".", 1)[0].upper() in {
            "CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10))}:
        name = "_" + name
    while len(name.encode("utf-8")) > 200:
        stem, ext = os.path.splitext(name)
        name = (stem[:-8] or stem[:1]) + ext[:16]
    return name


def _disposition_name(header: str):
    """The file name a Content-Disposition header gives, preferring the
    RFC 5987 `filename*` form."""
    if not header:
        return None
    star = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", header, re.I)
    if star:
        with swallow("an undecodable filename* falls back to filename"):
            return urllib.parse.unquote(star.group(2).strip().strip('"'),
                                        encoding=star.group(1) or "utf-8",
                                        errors="strict")
    plain = re.search(r'filename\s*=\s*"([^"]*)"|filename\s*=\s*([^;]+)', header, re.I)
    if plain:
        return (plain.group(1) if plain.group(1) is not None else plain.group(2)).strip()
    return None


_MAGIC = ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"),
          (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"))


def sniff_mime(head: bytes, name: str, declared=None) -> str:
    """What the bytes are: their own signature first, then the name, then what
    the server said."""
    for magic, mime in _MAGIC:
        if head.startswith(magic):
            return mime
    return (mimetypes.guess_type(name)[0]
            or (declared or "").split(";")[0].strip()
            or "application/octet-stream")


@contextmanager
def _download_directory(directory: str, env):
    """Anchor owner-mode reads/writes to a validated directory descriptor."""
    if env is None:
        yield None
        return
    dirs = download_dirs(env)
    if (os.path.normcase(os.path.realpath(directory)) != os.path.normcase(directory)
            or _home(directory, dirs) is None):
        raise PermissionError("Download directory is outside the permitted root")
    if os.open not in os.supports_dir_fd or os.listdir not in os.supports_fd:
        yield None
        return
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        actual = _opened_path(fd, directory, os.fstat(fd))
        if actual != directory or _home(actual, dirs) is None:
            raise PermissionError("Download directory changed while being opened")
        yield fd
    finally:
        os.close(fd)


def _new_names(directory, name):
    stem, ext = os.path.splitext(name)
    for n in range(1000):
        yield os.path.join(directory, name if n == 0 else f"{stem} ({n}){ext}")
    raise RuntimeError(f"{directory} already holds a thousand files named {name}")


def _create_new(directory: str, name: str, *, dir_fd=None):
    """Open a file that did not exist, under `name` or `name (n)`."""
    flags = (os.O_RDWR | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    for path in _new_names(directory, name):
        try:
            return path, os.open(os.path.basename(path) if dir_fd is not None else path,
                                 flags, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            continue


def save_download(directory: str, name: str, chunks, *, env=None, limits=None) -> dict:
    """Write `chunks` to a NEW file in `directory`, never over an existing
    one, and describe what was written."""
    with _download_directory(directory, env) as dir_fd:
        return _write_download(directory, name, chunks, dir_fd, limits or _DownloadLimits.configured())


def _write_download(directory, name, chunks, dir_fd, limits, check=None) -> dict:
    path, fd = _create_new(directory, name, dir_fd=dir_fd)
    digest, size, head = hashlib.sha256(), 0, b""
    try:
        with os.fdopen(fd, "w+b", buffering=0) as out:
            for chunk in chunks:
                if check:
                    check()
                size += len(chunk)
                limits.check_size(size)
                limits.check_space(_free_bytes(dir_fd if dir_fd is not None else directory), len(chunk))
                if len(head) < 16:
                    head += chunk[:16 - len(head)]
                digest.update(chunk)
                out.write(chunk)
            if not size:
                raise ValueError("the downloaded file is empty; nothing was saved")
            out.flush()
            os.fsync(out.fileno())
            out.seek(0)
            verified, verified_size = hashlib.sha256(), 0
            while chunk := out.read(1 << 20):
                if check:
                    check()
                verified.update(chunk)
                verified_size += len(chunk)
            if (verified_size != size or os.fstat(out.fileno()).st_size != size
                    or verified.digest() != digest.digest()):
                raise ValueError("the downloaded file did not verify; nothing was saved")
    except BaseException:
        with swallow("a partial file that cannot be removed is reported by the raise"):
            os.unlink(os.path.basename(path) if dir_fd is not None else path, dir_fd=dir_fd)
        raise
    return {"path": path, "filename": os.path.basename(path), "size": size,
            "sha256": digest.hexdigest(), "head": head}


def _stable_chunks(f, initial):
    read = 0
    while chunk := f.read(1 << 20):
        read += len(chunk)
        yield chunk
    final = os.fstat(f.fileno())
    if (read != initial.st_size or final.st_size != initial.st_size
            or final.st_mtime_ns != initial.st_mtime_ns):
        raise ValueError("the download changed while being read; nothing was saved")


def _read_chunks(path: str, *, env=None):
    with _download_directory(os.path.dirname(path), env) as dir_fd:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(os.path.basename(path) if dir_fd is not None else path, flags, dir_fd=dir_fd)
        with os.fdopen(fd, "rb") as f:
            initial = os.fstat(fd)
            if not stat.S_ISREG(initial.st_mode) or initial.st_size == 0:
                raise ValueError("the downloaded file is empty or not a regular file")
            if env is not None:
                st = os.fstat(fd)
                actual = _opened_path(fd, path, st)
                if not stat.S_ISREG(st.st_mode) or _home(actual, download_dirs(env)) is None:
                    raise PermissionError("Downloaded file is outside the permitted root")
            yield from _stable_chunks(f, initial)


def landed(directory: str, before: set, *, env=None) -> list[tuple[str, int]]:
    """Files the browser has saved into `directory` since `before`: regular
    files with no `.part` beside them, as (path, size)."""
    if env is not None:
        with _download_directory(directory, env) as dir_fd:
            return _landed(directory, before, dir_fd)
    with swallow("a directory the browser removed holds nothing"):
        return _landed(directory, before, None)
    return []


def _landed(directory, before, dir_fd):
    names = os.listdir(dir_fd if dir_fd is not None else directory)
    # Firefox creates the empty final name before the transfer and can use a
    # RANDOM suffix for its .part file, not just "<final name>.part".
    if any(n.endswith(".part") for n in names):
        return []
    out = []
    for name in names:
        if name in before:
            continue
        path = os.path.join(directory, name)
        st = os.stat(name if dir_fd is not None else path, dir_fd=dir_fd, follow_symlinks=False)
        if stat.S_ISREG(st.st_mode) and st.st_size > 0:
            out.append((path, st.st_size))
    return out


def _is_document(response) -> bool:
    if not response.request.is_navigation_request():
        return False
    headers = response.headers
    kind = (headers.get("content-type") or "").split(";")[0].strip().lower()
    return (kind in ("application/pdf", "application/octet-stream")
            or "attachment" in (headers.get("content-disposition") or "").lower())


def _response_name(response) -> str:
    named = _disposition_name(response.headers.get("content-disposition") or "")
    if not named:
        path = urllib.parse.urlsplit(response.url).path
        named = urllib.parse.unquote(path.rsplit("/", 1)[-1])
    return safe_filename(named)


async def _press_at(page, x: float, y: float) -> None:
    """The engine's humanised coordinate click, without a screenshot."""
    await page.mouse.click(x, y)


# What a download click is aimed at, and what there is to aim at instead.
# ⛔ A PAGE MOVES BETWEEN THE SNAPSHOT AND THE CLICK. Indeed's candidate view
# lays itself out lazily after a PageDown, so the "Download resume" link its
# snapshot put at [1474, 126] was 330 px higher by the time the click landed,
# on a bare <div>. The click "worked", Firefox was handed nothing, and the
# answer only said that nothing arrived - which read as a broken download
# path and cost a fix round chasing one. Saying what the point was on, and
# where the download links are NOW, makes the cause and the retry plain.
_POINT_TARGET_JS = """([x, y]) => {
    const e = document.elementFromPoint(x, y);
    if (!e) return null;
    const hit = e.closest('a[href], button, [role=button], [role=link], input[type=submit], input[type=button], [onclick]');
    const text = s => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
    return {tag: e.tagName.toLowerCase(), cls: String(e.className || '').slice(0, 60),
            text: text(e.innerText), actionable: !!hit};
}"""

_DOWNLOAD_LINKS_JS = """() => {
    const q = s => "'" + s.replace(/\\\\/g, '\\\\\\\\').replace(/'/g, "\\\\'") + "'";
    const out = [];
    for (const a of document.querySelectorAll('a[download], a[href^="blob:"], a[href^="data:"]')) {
        const r = a.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) continue;
        const tid = a.getAttribute('data-testid');
        const selector = tid ? `[data-testid=${q(tid)}]` : a.id ? `#${CSS.escape(a.id)}`
                       : `a[href=${q(a.getAttribute('href') || '')}]`;
        const at = [Math.round(r.left + r.width / 2), Math.round(r.top + r.height / 2)];
        const off = at[1] < 0 || at[1] > innerHeight || at[0] < 0 || at[0] > innerWidth;
        out.push({text: (a.innerText || a.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 60),
                  selector, at, off_screen: off});
        if (out.length >= 5) break;
    }
    return out;
}"""


# Both probes are advice, never a reason to be late: a page that has not
# answered in this long gets no advice, and the click or the failure goes on
# within the caller's timeout.
AIM_PROBE_S = 0.3


async def _point_target(page, x: float, y: float):
    with swallow("a page that will not say what is under the pointer is clicked anyway"):
        return await asyncio.wait_for(page.evaluate(_POINT_TARGET_JS, [x, y]), AIM_PROBE_S)
    return None


async def _download_links(page) -> list:
    with swallow("a page that will not list its links gets no suggestions"):
        return await asyncio.wait_for(page.evaluate(_DOWNLOAD_LINKS_JS), AIM_PROBE_S) or []
    return []


def _aim_advice(point, links, x=None, y=None) -> list:
    said = []
    if point is not None and not point.get("actionable"):
        what = "<" + point["tag"] + (f' class="{point["cls"]}"' if point.get("cls") else "") + ">"
        said.append(f"({x}, {y}) was on {what}, not a link or button: the page moved after the "
                    "snapshot that gave those coordinates")
    if links:
        said.append("download links on the page now: " + "; ".join(
            f"{l['text'] or 'link'} at {l['at']}{' (off screen)' if l['off_screen'] else ''},"
            f" selector {l['selector']}" for l in links)
            + " - a selector stays right when the page moves")
    return said


async def _pdf_viewer_ready(page, deadline: float) -> bool:
    with swallow("a PDF viewer not ready or a tab that will not answer is polled again"):
        async with asyncio.timeout(min(0.5, max(0, deadline - time.monotonic()))):
            return await page.evaluate("""async () => {
                if (document.contentType !== 'application/pdf' ||
                    typeof PDFViewerApplication !== 'object') return false;
                await PDFViewerApplication.initializedPromise;
                return !!PDFViewerApplication.pdfDocument;
            }""") is True
    return False


async def _pdf_viewer_data(page, deadline: float, limits, directory) -> tuple[bytes, str, str]:
    free = _free_bytes(directory)
    limits.check_space(free)
    async with asyncio.timeout(max(0, deadline - time.monotonic())):
        result = await page.evaluate("""async maxBytes => {
            if (document.contentType !== 'application/pdf') throw new Error('not a PDF');
            const app = PDFViewerApplication, doc = app.pdfDocument, url = location.href;
            const name = app._contentDispositionFilename || app._docFilename || '';
            const bytes = await doc.getData();
            if (app.pdfDocument !== doc || location.href !== url)
                throw new Error('the PDF viewer changed documents');
            if (!bytes.length) throw new Error('empty PDF');
            if (bytes.length > maxBytes) return {size: bytes.length};
            if (String.fromCharCode(...bytes.subarray(0, 5)) !== '%PDF-')
                throw new Error('not a PDF');
            const chunks = [];
            // A multiple of three keeps padding out of all but the last chunk.
            for (let i = 0; i < bytes.length; i += 32766)
                chunks.push(btoa(String.fromCharCode(...bytes.subarray(i, i + 32766))));
            return {data: chunks.join(''), name, url};
        }""", min(limits.maximum, free - limits.reserve))
    if "size" in result:
        limits.check_size(result["size"])
        limits.check_space(free, result["size"])
    if len(result["data"]) > 4 * ((limits.maximum + 2) // 3):
        raise _DownloadRefusal(limits.oversize())
    body = base64.b64decode(result["data"], validate=True)
    if not body:
        raise ValueError("empty PDF")
    limits.check_size(len(body))
    if not body.startswith(b"%PDF-"):
        raise ValueError("not a PDF")
    name = result["name"]
    url = result["url"]
    if not name and urllib.parse.urlsplit(url).scheme in ("http", "https"):
        name = urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])
    name = safe_filename(name, "document.pdf")
    if not name.lower().endswith(".pdf"):
        name = safe_filename(name + ".pdf")
    return body, name, url


#: What the engine (and Playwright) says when a navigation turned into a download.
DOWNLOAD_STARTING = "Download is starting"


def _download_mark(session):
    """Where the engine's downloads stand now, or None for a session that
    does not hear them (an engine before 20f8a43, or a test double)."""
    if not hasattr(session, "downloads_since"):
        return None
    return getattr(session, "download_count", 0)


def _same_device(source, destination):
    return source.st_dev == destination.st_dev


def _keep_engine_download(directory, path, name, limits, check, env, expected):
    """Publish the verified engine inode, or copy and verify across devices."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    with _download_directory(directory, os.environ if env is None else env) as dir_fd:
        dest = directory if dir_fd is None else dir_fd
        opened_dir = os.stat(dest)
        with os.fdopen(os.open(path, flags), "rb") as src:
            initial = os.fstat(src.fileno())
            if (not stat.S_ISREG(initial.st_mode) or not initial.st_size
                    or not os.path.samestat(initial, os.lstat(path))):
                raise ValueError("the downloaded file is empty or not a regular file")
            if expected is not None and initial.st_size != expected:
                raise ValueError("incomplete download: file size differs from Content-Length")
            limits.check_size(initial.st_size)
            same = _same_device(initial, opened_dir)
            limits.check_space(_free_bytes(dest), 0 if same else initial.st_size)
            chunks = _stable_chunks(src, initial)
            first = next(chunks, b"")
            head = first[:16]
            if not os.path.splitext(name)[1]:
                name += mimetypes.guess_extension(sniff_mime(head, name)) or ""
            if not same:
                saved = _write_download(directory, name, chain((first,), chunks), dir_fd, limits, check)
            else:
                digest = hashlib.sha256(first)
                for chunk in chunks:
                    check()
                    digest.update(chunk)
                check()
                limits.check_space(_free_bytes(dest))
                for target in _new_names(directory, name):
                    entry = target if dir_fd is None else os.path.basename(target)
                    try:
                        os.link(path, entry, dst_dir_fd=dir_fd, follow_symlinks=False)
                    except FileExistsError:
                        continue
                    try:
                        if hasattr(os, "fchmod"):
                            os.fchmod(src.fileno(), 0o600)
                        else:
                            os.chmod(target, 0o600)
                        linked = os.stat(entry, dir_fd=dir_fd, follow_symlinks=False)
                        if (not os.path.samestat(initial, linked) or linked.st_size != initial.st_size
                                or linked.st_mtime_ns != initial.st_mtime_ns):
                            raise ValueError("the downloaded file did not verify; nothing was saved")
                    except BaseException:
                        os.unlink(entry, dir_fd=dir_fd)
                        raise
                    saved = {"path": target, "filename": os.path.basename(target), "head": head,
                             "size": initial.st_size, "sha256": digest.hexdigest()}
                    break
        try:
            check()
            if (os.path.normcase(os.path.realpath(directory)) != os.path.normcase(directory)
                    or not os.path.samestat(os.stat(directory), opened_dir)):
                raise PermissionError("download directory changed during verification")
            os.unlink(path)  # Windows requires the source descriptor to be closed first.
        except BaseException:
            os.unlink(saved["filename"] if dir_fd is not None else saved["path"], dir_fd=dir_fd)
            raise
        return saved


def _download_result(saved, how, url, notes, declared=None):
    return json.dumps({
        "saved": saved["path"], "filename": saved["filename"], "size": saved["size"],
        "mime": sniff_mime(saved["head"], saved["filename"], declared), "sha256": saved["sha256"],
        "from": {"download": "the browser's download", "engine": "the browser's download",
                 "page": "the document the page showed",
                 "viewer": "the PDF the browser's viewer showed"}[how],
        "url": url, "notes": notes, **remote_file(saved["path"])}, ensure_ascii=False)


class _EngineFailure(RuntimeError):
    """A failed transfer (a shown or landed copy can still succeed)."""


@dataclass
class DownloadJob:
    filename: str
    url: str
    limits: _DownloadLimits
    download_id: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    stop: threading.Event = field(default_factory=threading.Event)
    bytes_so_far: int = 0
    free_bytes: int = 0
    state: str = "in_progress"
    error: str = ""
    transfer_failed: bool = False
    task: asyncio.Task = field(init=False, repr=False)

    def check(self):
        if self.stop.is_set():
            raise RuntimeError("download cancelled; nothing was saved")

    def progress(self):
        host = file_host()
        notes = ["Call browser_download_status with this download_id."]
        if self.stop.is_set():
            notes.insert(0, "Cancellation requested.")
        return {"status": "in_progress", "download_id": self.download_id,
                "filename": self.filename, "url": self.url, "bytes_so_far": self.bytes_so_far,
                "free_bytes": self.free_bytes, "max_bytes": self.limits.maximum,
                "notes": notes,
                **({"host": _host_name(host) or host} if host else {})}

    async def answer(self, wait):
        await asyncio.wait([self.task], timeout=wait)
        if not self.task.done():
            return json.dumps(self.progress())
        if self.error:
            raise RuntimeError(self.error)
        return self.task.result()

    async def run(self, download, directory, env, lengths, tabs, path_slots):
        async def finished():
            async with path_slots:
                try:
                    path = await download.path()
                    failure = await download.failure()
                except Exception as exc:
                    raise _EngineFailure(f"the engine download failed: {exc}") from exc
                if failure:
                    raise _EngineFailure(f"the engine download failed: {failure}")
                return path

        path_task = asyncio.create_task(finished())
        source = None
        try:
            # invisible-playwright 0.45: _impl/_artifact.py:29 exposes the exact
            # UUID path at downloadCreated; public Download.path() waits for finish.
            artifact = getattr(getattr(download, "_impl_obj", None), "_artifact", None)
            source = getattr(artifact, "absolute_path", None)
            if not source or not os.path.isabs(source):
                raise RuntimeError("the engine did not expose an absolute path for monitoring the download")
            while True:
                self.check()
                try:
                    st = os.lstat(source)
                except FileNotFoundError:
                    st = None  # the announcement can precede file creation
                if st is not None and not stat.S_ISREG(st.st_mode):
                    raise ValueError("the engine download is not a regular file")
                self.bytes_so_far = st.st_size if st else 0
                expected = lengths.get(self.url)
                total = max(expected or 0, self.bytes_so_far)
                self.limits.check_size(total)
                # Bytes already written on the destination device need no second allocation.
                with _download_directory(directory, env) as dir_fd:
                    dest = dir_fd if dir_fd is not None else directory
                    self.free_bytes = _free_bytes(dest)
                    same = _same_device(st or os.stat(os.path.dirname(source)), os.stat(dest))
                remaining = total - self.bytes_so_far
                self.limits.check_space(self.free_bytes, remaining if same else total)
                if not same:
                    self.limits.check_space(_free_bytes(os.path.dirname(source)), remaining)
                if path_task.done():
                    path = path_task.result()
                    if os.fspath(path) != source:
                        raise ValueError("the engine download path changed; nothing was saved")
                    if not self.bytes_so_far:
                        raise _EngineFailure("the engine download came out empty")
                    break
                await asyncio.wait([path_task], timeout=_POLL_S)
            saved = await asyncio.to_thread(_keep_engine_download, directory, source, self.filename,
                                            self.limits, self.check, env, expected)
            with swallow("the verified file has already left the engine directory"):
                await download.delete()
            notes = []
            for tab, opened_url in tabs:
                with swallow("a tab the site already closed"):
                    if tab.url not in (opened_url, self.url, "about:blank"):
                        continue  # the caller used this tab for something else after handoff
                    await tab.close()
                    notes.append("closed the tab the file opened in")
            self.state = "saved"
            return _download_result(saved, "engine", self.url, notes)
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
            if env is not None and isinstance(exc, (DownloadDirectoryError, PermissionError)):
                self.error = "Download refused: your private download directory or file is unavailable."
            self.transfer_failed = isinstance(exc, _EngineFailure)
            try:
                try:
                    await download.cancel()
                finally:
                    try:
                        await download.delete()
                    finally:
                        if source and os.path.isabs(source):
                            Path(source).unlink(missing_ok=True)
            except Exception as cleanup:
                self.error += f"; engine cleanup: {cleanup}"
            self.state = "cancelled" if self.stop.is_set() else "failed"
        finally:
            path_task.cancel()
            await asyncio.gather(path_task, return_exceptions=True)


def _start_download_job(session, download, directory, limits, env, lengths, tabs):
    job = DownloadJob(safe_filename(download.suggested_filename), download.url, limits)
    session.background_downloads[job.download_id] = job
    job.task = asyncio.create_task(job.run(download, directory, env, lengths, tabs, session.download_slots))
    return job


async def download_status(session, download_id=None, wait_seconds=0, cancel=False):
    if not 0 <= wait_seconds <= 290:
        raise ValueError("wait_seconds must be between 0 and 290")
    jobs = session.background_downloads
    if download_id is None:
        if cancel:
            raise ValueError("cancelling a download requires its download_id")
        return json.dumps({"jobs": [{"download_id": j.download_id, "filename": j.filename,
                                     "status": j.state} for j in jobs.values()]})
    if download_id not in jobs:
        raise ValueError("unknown download_id for this browser")
    job = jobs[download_id]
    if cancel and not job.task.done():
        job.stop.set()
    return await job.answer(wait_seconds)


async def _navigation_download(session, downloads_from, url: str, *, env=None) -> str:
    """Keep the file a navigation turned into, and say the page stayed put."""
    deadline = time.monotonic() + NAVIGATION_TIMEOUT_MS / 1000
    failures: list = []
    taken: set = set()
    while time.monotonic() < deadline:
        for candidate in session.downloads_since(downloads_from):
            if id(candidate) in taken:
                continue
            taken.add(id(candidate))
            directory = download_target(None, env=env)
            job = _start_download_job(session, candidate, directory, _DownloadLimits.configured(),
                                      env, {}, [])
            await asyncio.wait([job.task], timeout=max(0, deadline - time.monotonic()))
            if not job.task.done():
                job.stop.set()
                await asyncio.shield(job.task)
                break
            if job.transfer_failed:
                failures.append(job.error)
                continue
            return (f"{url} answered with a file, not a page: the browser kept it and "
                    f"stayed on {session.page().url}.\n" + await job.answer(0))
        await asyncio.sleep(_POLL_S)
    raise RuntimeError(
        f"{url} answered with a file, not a page, and the download did not finish within "
        f"{NAVIGATION_TIMEOUT_MS // 1000} s; nothing was saved"
        + (": " + failures[-1] if failures else ""))


async def _arrival(session, landing: str, before: set, shown: list, deadline: float,
                   failures: list, *, page, pages_before: set, env=None,
                   limits, directory):
    """Wait for the file: ("download", path) once the browser has saved one
    and its size has held for a poll, or ("page", (body, response)) once the
    click showed a document and no saved copy followed it, or
    ("viewer", (body, name, url)) from a PDF viewer without a response."""
    sizes: dict = {}
    shown_at = None
    viewer_at: dict = {}
    tries = 0
    while time.monotonic() < deadline:
        for path, size in landed(landing, before, env=env):
            if sizes.get(path) == size:
                return "download", path
            sizes[path] = size
        if shown:
            shown_at = shown_at or time.monotonic()
            if time.monotonic() - shown_at >= SAVED_COPY_GRACE_S:
                response = shown[-1]
                length = _content_length(response)
                if length is not None:
                    limits.check_size(length)
                    limits.check_space(_free_bytes(directory), length)
                try:
                    async with asyncio.timeout(max(0, deadline - time.monotonic())):
                        await response.finished()
                        body = await response.body()
                    length = response.headers.get("content-length")
                    if (not body or (length is not None
                                     and not response.headers.get("content-encoding")
                                     and len(body) != int(length))):
                        raise ValueError("empty or incomplete document")
                    return "page", (body, response)
                except Exception as exc:
                    tries += 1
                    failures.append(f"{response.url}: {exc}".splitlines()[0][:200])
                    if tries < BODY_TRIES:
                        shown_at = time.monotonic() - SAVED_COPY_GRACE_S + 1.0
                    else:
                        # A download the browser diverted to disk has no body
                        # to read here; its saved copy is what to wait for.
                        shown.pop()
                        shown_at, tries = None, 0
        if not shown:
            candidates = [p for p in session.pages() if p is page or id(p) not in pages_before]
            ready = await asyncio.gather(*(_pdf_viewer_ready(p, deadline) for p in candidates))
            for candidate, loaded in zip(candidates, ready):
                key = (id(candidate), candidate.url)
                if not loaded:
                    viewer_at.pop(key, None)
                    continue
                first_seen = viewer_at.setdefault(key, time.monotonic())
                if time.monotonic() - first_seen < SAVED_COPY_GRACE_S:
                    continue
                # A saved copy or response can arrive while a viewer answers.
                if shown or landed(landing, before, env=env):
                    break
                try:
                    got = await _pdf_viewer_data(candidate, deadline, limits, directory)
                except _DownloadRefusal as exc:
                    raise RuntimeError(str(exc)) from exc
                except Exception as exc:
                    failures.append(f"{candidate.url}: {exc}".splitlines()[0][:200])
                    continue
                if shown or landed(landing, before, env=env):
                    break
                return "viewer", got
        await asyncio.sleep(_POLL_S)
    return None, None


def _content_length(response):
    value = response.headers.get("content-length", "")
    if value.isascii() and value.isdecimal() and not response.headers.get("content-encoding"):
        return int(value)
    return None


async def download(session, selector=None, x=None, y=None,
                   timeout_seconds: float = 30, save_to=None, max_bytes=None, *, env=None) -> str:
    """Click what hands over a file, and save the file it hands over."""
    by_point = x is not None or y is not None
    if bool(selector) == by_point or (by_point and (x is None or y is None)):
        raise ValueError("give either selector, or both x and y")
    if not 0 < float(timeout_seconds) <= DOWNLOAD_TIMEOUT_MAX_S:
        raise ValueError(f"timeout_seconds is above 0 and at most {DOWNLOAD_TIMEOUT_MAX_S}")
    limits = _DownloadLimits.configured(max_bytes)
    directory = download_target(save_to, env=env)
    limits.check_space(_free_bytes(directory))
    landing = getattr(session, "downloads", None)
    if not landing or not os.path.isdir(landing):
        raise RuntimeError("this browser was opened without a download directory; "
                           "browser_close it and browser_open it again")

    page = session.page()
    pages_before = set(map(id, session.pages()))
    with _download_directory(landing, env) as dir_fd:
        before = set(os.listdir(dir_fd if dir_fd is not None else landing))
    shown: list = []
    failures: list = []
    lengths: dict[str, int] = {}
    engine = asyncio.get_running_loop().create_future()
    # Leave time for the MCP response even when the caller asks for all 300s.
    deadline = time.monotonic() + min(float(timeout_seconds), 290)

    def on_download(candidate):
        if not engine.done():
            tabs = [(p, p.url) for p in session.pages() if id(p) not in pages_before]
            engine.set_result(_start_download_job(session, candidate, directory, limits, env, lengths, tabs))

    def document_arrival():
        return _arrival(session, landing, before, shown, deadline, failures, page=page,
                        pages_before=pages_before, env=env, limits=limits, directory=directory)

    def on_response(response) -> None:
        with swallow("a response whose headers cannot be read is not a document"):
            target = response.frame.page
            if target is page or id(target) not in pages_before:
                length = _content_length(response)
                if length is not None:
                    lengths[response.url] = length
                if _is_document(response):
                    shown.append(response)

    context = page.context
    context.on("response", on_response)
    session.download_started = on_download
    point = None
    arrival = None
    try:
        if selector:
            try:
                await click(session, selector)
            except Exception as e:
                advice = _aim_advice(None, await _download_links(page))
                if not advice:
                    raise
                raise RuntimeError(f"{e}\n" + "; ".join(advice)) from e
        else:
            point = await _point_target(page, float(x), float(y))
            await _press_at(page, float(x), float(y))
        if not engine.done():
            arrival = asyncio.create_task(document_arrival())
            await asyncio.wait([arrival, engine], return_when=asyncio.FIRST_COMPLETED)
        if engine.done():
            if arrival is not None:
                arrival.cancel()
                await asyncio.gather(arrival, return_exceptions=True)
                arrival = None
            job = engine.result()
            try:
                return await job.answer(max(0, deadline - time.monotonic()))
            except RuntimeError:
                if not job.transfer_failed:
                    raise
                failures.append(job.error)
        how, got = await (arrival if arrival is not None else document_arrival())
    finally:
        session.download_started = None
        if arrival is not None:
            arrival.cancel()
            await asyncio.gather(arrival, return_exceptions=True)
        with swallow("a context already gone has no listener to remove"):
            context.remove_listener("response", on_response)

    if how is None:
        # ⛔ SAY WHAT THE CLICK DID OPEN. "Nothing arrived" over a tab that is
        # sitting on a PDF reads as a dead link, and sends the next attempt
        # after the wrong cause.
        seen = []
        for opened in [p for p in session.pages() if id(p) not in pages_before]:
            kind = ""
            with swallow("a tab that will not answer is reported by its url alone"):
                kind = await asyncio.wait_for(opened.evaluate("document.contentType"), 5)
            seen.append(f"a new tab is on {opened.url}" + (f" showing {kind}" if kind else ""))
        if failures:
            seen.append("the shown document's body could not be read: " + failures[-1])
        seen += _aim_advice(point, await _download_links(page), x, y)
        raise RuntimeError(
            f"clicking {selector or f'({x}, {y})'} neither saved a file nor showed "
            f"one within {float(timeout_seconds):g} s; nothing was saved"
            + (". " + "; ".join(seen) if seen else "")
            + ". browser_snapshot shows what the click did instead")

    if how == "download":
        with _download_directory(landing, env) as dir_fd:
            entry = got if dir_fd is None else os.path.basename(got)
            initial = os.stat(entry, dir_fd=dir_fd, follow_symlinks=False)
            try:
                limits.check_size(initial.st_size)
                limits.check_space(_free_bytes(directory), initial.st_size)
                with closing(_read_chunks(got, env=env)) as chunks:
                    saved = save_download(directory, safe_filename(os.path.basename(got)), chunks,
                                          env=env, limits=limits)
            finally:
                if os.path.samestat(initial, os.stat(entry, dir_fd=dir_fd, follow_symlinks=False)):
                    os.unlink(entry, dir_fd=dir_fd)
        url, declared = "", None
    elif how == "viewer":
        body, name, url = got
        declared = "application/pdf"
        saved = save_download(directory, name, [body], env=env, limits=limits)
    else:
        body, response = got
        url, declared = response.url, response.headers.get("content-type")
        name = _response_name(response)
        if not os.path.splitext(name)[1]:
            name += mimetypes.guess_extension(sniff_mime(body[:16], name, declared)) or ""
        saved = save_download(directory, name, [body], env=env, limits=limits)

    notes = []
    for opened in [p for p in session.pages() if id(p) not in pages_before]:
        # A tab the click opened only to show or start the file goes, so the
        # page a command drives is the one the click was made on again.
        if opened.url in ("about:blank", url) or how == "download":
            with swallow("a tab the site already closed"):
                await opened.close()
                notes.append("closed the tab the file opened in")
    if how in ("page", "viewer") and page.url == url:
        notes.append("this page now shows the file; browser_navigate to leave it")
    return _download_result(saved, how, url, notes, declared)


PRINT_TIMEOUT_MAX_S = 120


def _whole_pdf(path: str) -> int:
    """The size of a finished PDF at `path`, or 0 while it is absent, empty or
    still being written (no `%%EOF` in its tail yet)."""
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if size < 8 or f.read(5) != b"%PDF-":
                return 0
            f.seek(max(0, size - 1024))
            return size if b"%%EOF" in f.read() else 0
    except OSError:
        return 0


async def _printed(session, deadline: float):
    """The path of the PDF the browser's silent print finished, once its size
    holds still, or None by `deadline`."""
    prints = getattr(session, "prints", None)
    if not prints:
        return None
    path, last = os.path.join(prints, PRINT_FILE), 0
    while True:
        size = _whole_pdf(path)
        if size and size == last:
            return path
        last = size
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.2)


def _keep_print(path: str, name: str, save_to=None, *, env=None) -> dict:
    directory = download_target(save_to, env=env)
    name = safe_filename(name, "page")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    # Read as a download is: refused unless the file really is inside this
    # caller's own download root, so a replaced print directory cannot hand
    # over another owner's PDF.
    with closing(_read_chunks(path, env=env)) as chunks:
        saved = save_download(directory, name, chunks, env=env)
    os.unlink(path)
    return saved


async def _print_name(session) -> str:
    title = ""
    with swallow("a page that will not give its title is saved as page.pdf"):
        title = await asyncio.wait_for(session.page().title(), 5)
    return title or "page"


async def collect_print(session, download_env=lambda: None) -> str:
    """The news line for a print the PAGE started (its own Print button), with
    the PDF moved where downloads are kept; "" when nothing was printed.
    `download_env` is the caller's download roots, asked for only when a print
    is there, so an owner with downloads off refuses rather than falling back."""
    prints = getattr(session, "prints", None)
    if not prints or not os.path.exists(os.path.join(prints, PRINT_FILE)):
        return ""
    path = await _printed(session, time.monotonic() + 10)
    if path is None:
        return "print: the page called window.print(); its PDF is still being written."
    try:
        saved = _keep_print(path, await _print_name(session), env=download_env())
    except Exception as exc:  # downloads off, or the root unavailable
        with swallow("a print that cannot be kept must not be kept half"):
            os.unlink(path)
        return f"print: the page called window.print(); its PDF was not kept: {exc}"
    where = remote_file(saved["path"])
    return ("print: the page called window.print(); no dialog opened. Saved the page "
            f"as a PDF: {saved['path']} ({saved['size']} bytes)"
            + (f". {where['where']}" if where else "") + ".")


async def print_pdf(session, filename=None, save_to=None,
                    timeout_seconds: float = 30, *, env=None) -> str:
    """Print this page to a PDF, as the browser's own Print would, and keep it."""
    if not 0 < float(timeout_seconds) <= PRINT_TIMEOUT_MAX_S:
        raise ValueError(f"timeout_seconds is above 0 and at most {PRINT_TIMEOUT_MAX_S}")
    download_target(save_to, env=env)  # refuse before printing, not after
    prints = getattr(session, "prints", None)
    if not prints or not os.path.isdir(prints):
        raise RuntimeError("this browser was opened without print-to-PDF; "
                           "browser_close it and browser_open it again")
    page = session.page()
    with swallow("a stale print is replaced by this one"):
        os.unlink(os.path.join(prints, PRINT_FILE))
    # Silent print: print() returns once the job is spooled, with no dialog.
    await page.evaluate("() => window.print()")
    path = await _printed(session, time.monotonic() + float(timeout_seconds))
    if path is None:
        raise RuntimeError(f"the browser did not finish printing {page.url} within "
                           f"{float(timeout_seconds):g} s; nothing was saved")
    saved = _keep_print(path, filename or await _print_name(session), save_to, env=env)
    return json.dumps({
        "saved": saved["path"], "filename": saved["filename"], "size": saved["size"],
        "mime": "application/pdf", "sha256": saved["sha256"],
        "from": "the browser's print of the page", "url": page.url,
        **remote_file(saved["path"])}, ensure_ascii=False)


async def press_key(session, key: str) -> str:
    await session.page().keyboard.press(key)
    return f"pressed {key}"


# --- the viewport ----------------------------------------------------------
#
# ⛔ THE CONTENT AREA, NOT AN EMULATED PHONE, AND NOT A CONSISTENT WINDOW.
# This sets the area the page lays out in, which is what a responsive check
# needs: CSS width breakpoints, `innerWidth`, `matchMedia('(max-width: ...)')`.
# The user agent, `devicePixelRatio`, `screen.*`, touch support and
# `pointer: fine` stay the identity's desktop. A phone-sized viewport claiming
# a phone's screen and touch with a desktop's user agent, GPU and fonts would
# be a combination nobody produces, so it is not offered.
#
# The window does NOT follow. The engine declares every window maximized: it
# answers `outerWidth`/`outerHeight` from the screen and the measured Windows
# frame (WINDOW_FRAME_BY_DPR in invisible_core), not from the content area.
# Measured on the browser host on 2026-11-01, seed-drawn 1920x1080 identity:
# before, inner 1920x947 in an outer 1936x1048; after a 390x844 resize, inner
# 390x844 in the same outer 1936x1048. Retail Firefox maximized answers
# outerWidth - innerWidth = 16, so a page that compares the two can see a
# window no real Firefox shows (responsive design mode in DevTools is the
# closest real case). Making the window follow needs the engine to answer a
# non-maximized frame; that is a firefox_antidetect_patch change, not one this
# wrapper can make. So: resize for a check, then restore with no arguments.
# A size larger than the screen is refused outright.

#: The narrowest and shortest content area accepted, CSS pixels. Below the
#: narrowest phones (320) nothing a responsive check needs is lost.
VIEWPORT_MIN = 200

_WINDOW_METRICS_JS = """() => ({
  inner: [innerWidth, innerHeight], outer: [outerWidth, outerHeight],
  screen: [screen.width, screen.height],
  avail: [screen.availWidth, screen.availHeight], dpr: devicePixelRatio})"""


async def window_metrics(page) -> dict:
    """What the page itself reads about its window, its screen and its DPR."""
    return await page.evaluate(_WINDOW_METRICS_JS)


def _viewport_dimension(name: str, value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
        raise ValueError("%s must be a whole number of CSS pixels" % name)
    if value < VIEWPORT_MIN:
        raise ValueError("%s must be at least %d CSS pixels" % (name, VIEWPORT_MIN))
    return int(value)


async def set_viewport(session, width=None, height=None) -> str:
    """Resize the page's content area to `width` x `height` CSS pixels, or
    with neither, back to the identity's own size. Answers JSON with what the
    page reads afterwards, so the caller sees the size it got, not the one it
    asked for."""
    if (width is None) != (height is None):
        raise ValueError("give both width and height, or neither to restore "
                         "this browser's own size")
    # Sizing comes before the first navigation in a responsive check (open,
    # size, then load the page at that size), and a fresh browser has no page
    # yet. Open one the way browser_navigate does; the size stays with that
    # page through every navigation after it.
    if not session.pages():
        await session.new_page()
    page = session.page()
    before = await window_metrics(page)
    own = getattr(session, "own_viewport", None)
    if own is None:
        # Remembered at the first change, never later: after one resize the
        # page's size is ours, not the identity's.
        size = page.viewport_size
        own = ({"width": size["width"], "height": size["height"]} if size else
               {"width": before["inner"][0], "height": before["inner"][1]})
        session.own_viewport = own
    if width is None:
        wanted = dict(own)
    else:
        wanted = {"width": _viewport_dimension("width", width),
                  "height": _viewport_dimension("height", height)}
        screen_w, screen_h = before["screen"]
        if wanted["width"] > screen_w or wanted["height"] > screen_h:
            raise ValueError(
                "refused: %dx%d is larger than this browser's own screen (%dx%d). "
                "A content area bigger than its screen is a window no real "
                "machine shows; nothing was changed."
                % (wanted["width"], wanted["height"], screen_w, screen_h))
    await page.set_viewport_size(wanted)
    after = await window_metrics(page)
    answer = {
        "viewport": {"width": after["inner"][0], "height": after["inner"][1]},
        "asked": wanted,
        "own": own,
        "window": {"width": after["outer"][0], "height": after["outer"][1]},
        "screen": {"width": after["screen"][0], "height": after["screen"][1]},
        "devicePixelRatio": after["dpr"],
        "note": ("Only the content area changed. The user agent, screen, "
                 "devicePixelRatio and touch are still this identity's desktop, "
                 "and the window still reads maximized, so a page comparing "
                 "outerWidth with innerWidth can see the resize. Restore with no "
                 "size when the check is done. A page the site opens, or a "
                 "reopen, starts at the own size."),
    }
    if [after["inner"][0], after["inner"][1]] != [wanted["width"], wanted["height"]]:
        answer["warning"] = ("the page reads %dx%d, not the %dx%d asked for"
                             % (after["inner"][0], after["inner"][1],
                                wanted["width"], wanted["height"]))
    return json.dumps(answer)


# ── evaluate, and the one thing it must not be used for ─────────────────────
#
# ⛔ THIS PACKAGE EXISTS SO THAT INTERACTION LOOKS REAL, AND A VALUE SET FROM
# SCRIPT IS THE OPPOSITE OF THAT. `el.value = 'beta'` changes the field without
# a keystroke, without focus, without a trusted event; `el.click()` fires a
# handler with `isTrusted === false`, which is one property read away from being
# the clearest bot signal a page can collect. Every other tool here goes through
# the humanised path - approach, hover, press, release - and this one would go
# around it.
#
# It is not a hypothetical. Measured 2026-09-02, first run with a real model:
# asked to pick an option from a dropdown, with no tool that could, it clicked
# the select, pressed ArrowDown twice, and then ran `s.value='beta'` through
# here. The model was not being careless - it was routing around a gap, which is
# what a capable model does. The gap is the defect; this refusal is what makes
# the gap visible instead of silently detectable.
#
# So the fix is in two halves and both are needed. The gaps are closed
# (`browser_select_option` exists, and the snapshot reports `checked` and the
# selected `value`, which is what sent it here to READ in the first place), and
# the shortcut is refused with the name of the tool to use instead. Closing the
# gaps alone leaves the shortcut for the next gap; refusing alone leaves the
# model stuck with a task it can see how to finish.
#
# ⛔ AND THIS IS A PATTERN CHECK, NOT A SANDBOX. JavaScript has unlimited ways
# to say the same thing and this catches the ones a model actually writes. It is
# a guardrail on the obvious road, not a wall around the field, and it must not
# be described as one anywhere.
_BY_SCRIPT = (
    (re.compile(r"""\.(?:value|checked|selected)\s*\+?=(?!=)"""),
     "browser_type for a text field, browser_select_option for a dropdown, "
     "browser_click for a checkbox or a radio"),
    (re.compile(r"""\[\s*['"](?:value|checked|selected)['"]\s*\]\s*\+?=(?!=)"""),
     "browser_type for a text field, browser_select_option for a dropdown, "
     "browser_click for a checkbox or a radio"),
    (re.compile(r"""\.click\s*\("""),
     "browser_click, or browser_click_at when no selector describes the target"),
    (re.compile(r"""\.dispatchEvent\s*\("""),
     "browser_click, browser_type or browser_press_key - whichever interaction you are synthesising, there is a tool that produces it for real"),
    (re.compile(r"""\.(?:submit|requestSubmit)\s*\("""),
     "browser_click on the form's submit button"),
    # The five below were measured passing on 2026-09-04: they are the ordinary
    # modern spellings of the same acts, not exotic ones. `requestSubmit` above
    # is the same story - it is what `submit()` has become, and only the older
    # name was refused.
    (re.compile(r"""\.setAttribute\s*\(\s*['"](?:value|checked|selected|disabled)['"]"""),
     "browser_type for a text field, browser_select_option for a dropdown, "
     "browser_click for a checkbox or a radio"),
    (re.compile(r"""Object\s*\.\s*assign\s*\("""),
     "browser_type, browser_select_option or browser_click - whichever of those "
     "properties you are setting, a tool sets it for real"),
    (re.compile(r"""Reflect\s*\.\s*set\s*\("""),
     "browser_type, browser_select_option or browser_click"),
    (re.compile(r"""\.execCommand\s*\("""),
     "browser_type, which types into the focused field through the keyboard"),
)


def _refuse_script_interaction(expression: str) -> None:
    for pattern, instead in _BY_SCRIPT:
        if pattern.search(expression):
            raise ValueError(
                "refused: this changes the page from script, which produces an "
                "untrusted event and is exactly what this browser exists to "
                "avoid. Use " + instead + ". Reading is fine - it is assigning "
                "and calling that is refused. If no tool fits, say so in your "
                "answer rather than working around it.")


async def evaluate(session, expression: str, frame=None) -> str:
    """Read from the page. Acting on it goes through the named tools.

    The refusal is deliberately narrow: it looks at what is being ASSIGNED or
    CALLED, so `el.value` reads and `el.value === 'x'` comparisons pass, and
    only `el.value = 'x'` does not.
    """
    _refuse_script_interaction(expression)
    target = await frame_target(session, frame)
    answer = json.dumps(await target.evaluate(expression))
    from .owners import _delegated_call
    if _delegated_call.get():
        # The credential filler reads a field's value to move it into a vault;
        # its own guard keeps it out of every transcript.
        return answer
    return await _without_secret_values(session, answer)


#: The values of the secret fields in one document and its open shadow roots,
#: read in the engine's utility world, once per frame. Never returned to a caller: only used
#: to take those values back out of an evaluate answer.
SECRET_VALUES_JS = """(element) => {
""" + clean.SECRET_FIELD_JS + """
    const out = [];
    function read(root) {
        for (const el of root.querySelectorAll('*')) {
            if (secretField(el) && el.value) out.push(String(el.value));
            if (el.shadowRoot) read(el.shadowRoot);
        }
    }
    read(element.ownerDocument);
    return out;
}"""

EVALUATE_WITHHELD = ("browser_evaluate answer withheld: the page's password fields "
                     "could not be checked against it")

#: The whole check's budget, shared by every frame.
SECRET_CHECK_SECONDS = 5.0


def _frame_origin(frame) -> str:
    """Scheme and host of a frame, for a diagnosis: never its path or query."""
    try:
        parts = urllib.parse.urlsplit(frame.url or "")
    except Exception:
        return "an unreadable address"
    if parts.scheme in ("http", "https") and parts.hostname:
        return "%s://%s" % (parts.scheme, parts.hostname)
    return parts.scheme + ":" if parts.scheme else "an unnamed frame"


def _detached(frame) -> bool:
    check = getattr(frame, "is_detached", None)
    return bool(check()) if callable(check) else False


async def _frame_secret_values(frame, deadline: float):
    """One frame's secret-field values, or None when the frame is GONE.

    ⛔ 2026-11-09 (billpay, three times on the first call after a fresh QBO
    sign-in): a frame removed between `page.frames` and its read does not
    always fail. Measured against the 2026-11-08 build on a page that adds and
    removes iframes: of 32 such reads, 18 raised TargetClosedError at once and
    14 HUNG until the 5 s budget ran out, and one hung read withheld the whole
    answer. So the read is raced against the frame detaching.

    A detached frame is skipped, not treated as a failed check. That is no
    weaker than before: a frame detached a moment earlier is not in
    `page.frames` at all, and was never read either. Anything else - the
    page not answering in time, a read that fails while the frame is still
    attached - still withholds, now naming the frame and what happened."""
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(frame.eval_on_selector("html", SECRET_VALUES_JS))
    try:
        while not task.done():
            if _detached(frame):
                return None
            left = deadline - loop.time()
            if left <= 0:
                raise ValueError("%s: %s did not answer within %g s" % (
                    EVALUATE_WITHHELD, _frame_origin(frame), SECRET_CHECK_SECONDS))
            await asyncio.wait({task}, timeout=min(0.1, left))
        try:
            found = task.result()
        except Exception as error:
            if _detached(frame):
                return None
            # The type only: an engine message can quote the page.
            raise ValueError("%s: reading %s failed (%s)" % (
                EVALUATE_WITHHELD, _frame_origin(frame), type(error).__name__)) from None
        if not isinstance(found, list) or not all(isinstance(v, str) for v in found):
            raise ValueError("%s: %s answered an unexpected shape" % (
                EVALUATE_WITHHELD, _frame_origin(frame)))
        return found
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)




async def _without_secret_values(session, answer: str) -> str:
    """⛔ `browser_evaluate` CAN READ A PASSWORD BOX'S `.value`.

    The snapshot and read_html report a secret field only as filled. An
    expression such as `document.querySelector('[type=password]').value`
    returned the value itself. Every secret field's current value is taken
    back out of the answer, in its plain and JSON-escaped spellings. A check
    that cannot run withholds the answer rather than returning it unchecked.

    EVERY frame, each read in its own document, whichever one the expression
    ran in: script in the top page reaches a same-origin iframe's fields
    (`frames[0].document...`), and reading only the evaluated document let
    such a password through (Copilot, MCP #858). As guard_pixels does."""
    page = session.page()
    frames = list(getattr(page, "frames", None) or [page])
    deadline = asyncio.get_running_loop().time() + SECRET_CHECK_SECONDS
    reads = [asyncio.ensure_future(_frame_secret_values(frame, deadline)) for frame in frames]
    try:
        answers = await asyncio.gather(*reads)
    except ValueError:
        raise
    except Exception:
        raise ValueError(EVALUATE_WITHHELD) from None
    finally:
        for read in reads:
            read.cancel()
        await asyncio.gather(*reads, return_exceptions=True)
    values = []
    for found in answers:
        if found is not None:
            values.extend(found)
    forms = set()
    for value in values:
        if len(value) < 4:
            continue
        forms.update({value, json.dumps(value, ensure_ascii=True)[1:-1],
                      json.dumps(value, ensure_ascii=False)[1:-1]})
    for form in sorted(forms, key=len, reverse=True):
        answer = answer.replace(form, clean.MASKED_PASSWORD)
    return answer
