"""One InvisiblePlaywright browser and the page it drives. The browser is
ALWAYS launched by InvisiblePlaywright, never Playwright directly, so the full
stealth stack applies.

⛔ ONE PAGE, AND NO BOOKKEEPING OF ITS OWN. Until 0.53.0 this kept a map of
tab ids to pages, an active id, a counter that survived rebuilds, and a page
lookup with a strict path for named tabs and a fallback for the rest - the
machinery of the tab tools, which went on 2026-09-11 when a browser became one
page. The context already knows its pages; the page a command drives is the
newest live one; that is the whole of it.
"""
from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import os
import shutil
import tempfile
import time
from typing import Any, Callable, TYPE_CHECKING

from ..quiet import swallow
from . import certificates, network, passkeys

from invisible_playwright.async_api import InvisiblePlaywright, TargetClosedError

if TYPE_CHECKING:
    from .actions import DownloadJob


class StealthSession:
    def __init__(self, *, download_root: str | None = None,
                 cert_pins: tuple[certificates.Pin, ...] = (),
                 lan_domains: tuple[str, ...] = (),
                 network_limits: network.Limits | None = None, **kwargs: Any) -> None:
        if cert_pins and not kwargs.get("profile_dir"):
            raise ValueError("refused: accept_lan_certs requires a profile directory.")
        self.cert_pins = cert_pins
        self.lan_domains = lan_domains
        # ⛔ NO FALLBACK TO THE ENVIRONMENT. This used to be
        # `kwargs or launch_kwargs(os.environ)`, which made this a THIRD place
        # that decided how a browser is configured, behind the tool arguments
        # and `plan_session`. A session now uses what it is handed and nothing
        # else; deciding is `plan.plan_session`'s job, and only its job.
        self._kwargs = kwargs
        self._ipw: Any = None
        # `Any` rather than the engine's own types, which this package does not
        # resolve: an attribute left to be inferred from `None` makes every later
        # use read as an error on a type that cannot have one.
        self._browser: Any = None
        self._context: Any = None
        # The live window capture on a page: the latest JPEG frame and the
        # event that says one has arrived, keyed by the page object. Started
        # lazily by `watch_frame`, stopped with the session.
        self._watch: dict[int, dict[str, Any]] = {}
        # The clock a frame's age is read from. An attribute so a test can move
        # time instead of sleeping through STALE_AFTER.
        self._clock = time.monotonic
        # Directories this browser was given files from (upload snapshots),
        # removed when it closes: Firefox reads a picked file when the page
        # sends it, so they must last exactly as long as the browser does.
        self._kept: list[str] = []
        self.downloads: str | None = None
        # Where Firefox's silent print writes `PRINT_FILE` (see print_prefs).
        self.prints: str | None = None
        self._download_root = download_root
        # The engine's own downloads (Juggler's interceptor), newest last, each
        # numbered so a tool can ask for those after a point; see _on_download.
        self.download_events: deque = deque(maxlen=DOWNLOAD_EVENTS_KEPT)
        self.download_count = 0
        self.download_started: Callable[[Any], None] | None = None
        self.background_downloads: dict[str, DownloadJob] = {}
        # path() occupies one of Juggler's four RPC workers until completion.
        # Keep workers available for cancellation and other browser commands.
        self.download_slots = asyncio.Semaphore(2)
        self.network = network.Network(network_limits)
        # The identity's own content-area size, remembered by
        # `actions.set_viewport` the first time it changes it, so a call with
        # no size can put it back.
        self.own_viewport: dict | None = None
        self._dialog_arm: dict | None = None
        self._dialogs: deque[dict] = deque(maxlen=20)
        self._dialog_unreported: deque[dict] = deque(maxlen=20)
        self._dialog_dropped = 0
        self._dialog_tasks: set[asyncio.Task] = set()
        # This browser's end of the virtual authenticator bridge, or None when
        # it was launched without it (passkeys.py).
        self.passkeys: passkeys.Channel | None = None

    @property
    def seed(self):
        """The seed this browser was launched with: the identity, and the hand
        its typing rhythm is drawn from. None when it was launched without one."""
        return self._kwargs.get("seed")

    def keep_until_closed(self, path: str) -> None:
        self._kept.append(path)

    async def _attach(self, result) -> None:
        """`InvisiblePlaywright.__aenter__()` returns a Browser in ephemeral
        mode, or a persistent BrowserContext directly when profile_dir is
        set (that object has no .new_context()). Branch on capability so
        both paths are exercised."""
        if hasattr(result, "new_context"):        # a Browser (ephemeral mode)
            self._browser = result
            self._context = await result.new_context()
        else:                                     # a persistent BrowserContext (profile_dir)
            self._context = result

    async def start(self) -> None:
        self.downloads = tempfile.mkdtemp(prefix="invisible-downloads-", dir=self._download_root)
        # A directory of its own, beside the landing area, so a print is never
        # mistaken for a download nor a download for a print.
        self.prints = tempfile.mkdtemp(prefix="invisible-prints-", dir=self._download_root)
        kwargs = dict(self._kwargs)
        extra = {**(kwargs.get("extra_prefs") or {}),
                 **download_prefs(self.downloads),
                 **print_prefs(self.prints),
                 **webauthn_prefs()}
        if passkeys.enabled():
            try:
                engine = await asyncio.to_thread(_passkey_engine, kwargs.get("binary_path"))
                self.passkeys = passkeys.Channel.create()
                kwargs["binary_path"] = str(engine)
                extra.update(self.passkeys.prefs())
            except Exception as exc:
                # Without the bridge the browser is exactly what it was before
                # it existed: every WebAuthn request refused at once.
                logging.getLogger(__name__).warning(
                    "launching without passkey support: %s", exc)
        kwargs["extra_prefs"] = extra
        try:
            if self.cert_pins:
                await asyncio.to_thread(
                    certificates.write_overrides, kwargs["profile_dir"], self.cert_pins)
            self._ipw = InvisiblePlaywright(**kwargs)
            await self._attach(await self._ipw.__aenter__())
            self.network.attach(self._context)
            self._arm_choosers()
            self._arm_downloads()
            self._context.on("dialog", self._on_dialog)
        except BaseException:
            self._drop_downloads()
            raise

    def _drop_downloads(self) -> None:
        if self.passkeys is not None and self._ipw is None:
            # A failed start: no browser holds the channel.
            self.passkeys.close()
            self.passkeys = None
        if self.prints:
            if os.path.islink(self.prints):
                os.unlink(self.prints)
            elif os.path.exists(self.prints):
                shutil.rmtree(self.prints)
            self.prints = None
        if self.downloads:
            if os.path.islink(self.downloads):
                os.unlink(self.downloads)
            elif os.path.exists(self.downloads):
                shutil.rmtree(self.downloads)
            self.downloads = None

    def arm_dialog(self, accept: bool, prompt_text: str | None, timeout_s: float) -> None:
        if not 0 < timeout_s <= 600:
            raise ValueError("refused: timeout_seconds must be > 0 and <= 600.")
        if prompt_text is not None and not accept:
            raise ValueError("refused: prompt_text requires accept=true.")
        self._dialog_arm = {
            "accept": accept, "prompt_text": prompt_text,
            "expires": self._clock() + timeout_s,
        }

    def dialog_arm(self) -> dict | None:
        if self._dialog_arm and self._dialog_arm["expires"] <= self._clock():
            self._dialog_arm = None
        return dict(self._dialog_arm) if self._dialog_arm is not None else None

    def _queue_dialog(self, event: dict) -> None:
        if len(self._dialog_unreported) == self._dialog_unreported.maxlen:
            self._dialog_dropped += 1
        self._dialog_unreported.append(event)

    def _on_dialog(self, dialog) -> None:
        arm = self.dialog_arm()
        self._dialog_arm = None
        accept = arm["accept"] if arm else dialog.type == "beforeunload"
        prompt_text = arm["prompt_text"] if arm and accept and dialog.type == "prompt" else None
        event = {
            "type": dialog.type, "message": "", "url": "",
            "action": "accepted" if accept else "dismissed",
            "source": "armed" if arm else "default", "succeeded": None,
        }
        if prompt_text is not None:
            event["prompt_text"] = prompt_text

        async def answer():
            try:
                if accept:
                    if prompt_text is None:
                        await dialog.accept()
                    else:
                        await dialog.accept(prompt_text=prompt_text)
                else:
                    await dialog.dismiss()
                event["succeeded"] = True
            except Exception as exc:
                event["succeeded"] = False
                event["error"] = str(exc)[:500]
                logging.getLogger(__name__).warning("dialog answer failed: %s", exc)
            finally:
                # A slow answer may have been reported as pending. Report its
                # completion too, but never resurrect events after close.
                if event.pop("_reported_pending", False) and any(
                        held is event for held in self._dialogs):
                    with swallow("recording a completed dialog must not fail its answer task"):
                        self._queue_dialog(event)

        # Schedule BEFORE reading metadata: even broken recording must not
        # leave the content process blocked inside a native dialog.
        task = asyncio.create_task(answer())
        self._dialog_tasks.add(task)
        task.add_done_callback(self._dialog_tasks.discard)
        with swallow("dialog metadata must never prevent its native answer"):
            self._dialogs.append(event)
            self._queue_dialog(event)
            event["message"] = dialog.message[:500]
            if dialog.type == "prompt":
                event["default_value"] = dialog.default_value[:500]
        with swallow("a dialog's page may already be gone"):
            event["url"] = dialog.page.url if dialog.page else ""

    async def settle_dialogs(self) -> None:
        # A ready dialog event can follow the action's own reply on the loop.
        await asyncio.sleep(0)
        if self._dialog_tasks:
            await asyncio.wait(tuple(self._dialog_tasks), timeout=0.25)

    def take_dialog_news(self) -> list[dict]:
        events = list(self._dialog_unreported)
        self._dialog_unreported.clear()
        for event in events:
            if event["succeeded"] is None:
                event["_reported_pending"] = True
        return events

    def dialog_news(self, *, recent: bool = False) -> str:
        events = self.take_dialog_news()
        if recent:
            events += [event for event in list(self._dialogs)[-5:]
                       if not any(event is new for new in events)]
        lines = []
        if self._dialog_dropped:
            lines.append("dialog: %d older unreported events dropped." % self._dialog_dropped)
            self._dialog_dropped = 0
        lines.extend(_describe_dialog(event) for event in events)
        return "\n".join(lines)

    def dialog_status(self) -> str:
        arm = self.dialog_arm()
        state = "dialog arm: none."
        if arm:
            state = "dialog arm: %s, %.1f seconds left." % (
                "accept" if arm["accept"] else "dismiss", arm["expires"] - self._clock())
        return "\n" + state + "\n" + self.dialog_news(recent=True)

    def is_usable(self) -> bool:
        """Whether this object is worth handing out, asked WITHOUT talking to
        the browser.

        ⛔ AND THAT IS THE LIMIT, MEASURED, BECAUSE THE NAME IT HAD -
        `is_alive` - PROMISED MORE THAN ANY LOCAL QUESTION CAN ANSWER. With
        the engine ended from outside, this object goes on reporting a
        connected browser: measured 2026-09-14 against firefox-30, the
        process killed and `is_connected()` still true six seconds later,
        with `page.url` answering from cache the whole time. Nothing local
        can see a process that is gone; what sees it is the first ROUND TRIP,
        which raises `TargetClosedError` - `page.title()` and
        `context.new_page()` both, measured the same day.

        So this catches the two failures that ARE local: a session that never
        finished starting, which leaves the context unset, and one this
        process closed. Anything unexpected while asking counts as unusable:
        the cost of dropping a good browser is one `browser_open`, and the
        cost of keeping a bad one is an error that names nothing.
        """
        try:
            if self._context is None:
                return False
            if self._browser is not None and not self._browser.is_connected():
                return False
            return True
        except Exception:
            return False

    async def round_trip(self) -> None:
        """Ask the browser something, at the browser and not at a page.

        ⛔ FOR THE SWEEP THAT RELEASES EXITED BROWSERS, AND ONLY AFTER /proc
        SAID THE PROCESS IS GONE. `describe_pages` is not a round trip when no
        page is open: it answers `[]` from the local list, so a browser killed
        before its first navigation looked alive to it (measured live,
        2026-10-07). The context's cookie jar lives in the browser process, so
        reading it raises a closed target, carrying the exit code and the
        browser's last output, whenever that process is gone - and touches no
        page while it is not.
        """
        if self._context is None:
            raise RuntimeError("this browser never finished starting")
        await self._context.cookies()

    # --- the page ---------------------------------------------------------------

    def pages(self) -> list:
        """The live pages of the context, in the order they were opened.

        A page can appear without `new_page` being called - a target with
        `_blank`, or `window.open` - and closed ones are left out, so a tab a
        site closed does not come back as a handle that raises on the next
        tool.
        """
        if self._context is None:
            return []
        return [p for p in getattr(self._context, "pages", [])
                if not (getattr(p, "is_closed", None) and p.is_closed())]

    async def new_page(self):
        return await self._context.new_page()

    def _arm_choosers(self) -> None:
        """Keep every page's file chooser intercepted for the life of the page.

        ⛔ THE ENGINE INTERCEPTS ONLY WHILE SOMEBODY LISTENS, and until
        2026-10-24 somebody listened only inside browser_upload_files. Any
        other click that opened a chooser - browser_click_at on a drop zone,
        browser_click on a "browse" link - opened FIREFOX'S OWN GTK dialog, on
        a display nobody can see and no tool can answer. Firefox opens no
        second picker for an input whose first is still up, so every upload
        to that input afterwards failed with "opened no file chooser" until
        the page built a new input (Helcim's product import, 2026-10-24; the
        dialog was still listed by `xwininfo` on :90). An intercepted chooser
        nobody answers holds nothing open, measured the same day: the next
        click on that input opens a fresh one, which the upload answers.
        """
        self._context.on("page", _arm_page)
        for page in self.pages():
            _arm_page(page)

    def _arm_downloads(self) -> None:
        """Hear every download the engine takes, on every page, for the life
        of the page.

        ⛔ SINCE invisible-playwright 20f8a43 (2026-10-30) THE ENGINE TAKES
        EVERY DOWNLOAD ITSELF. It sends `Browser.setDownloadOptions` at context
        creation, so Juggler's interceptor saves each one into the engine's own
        `invpw-downloads-*` directory under a uuid and raises a page
        `download` event; Firefox's download manager, and with it the
        `browser.download.dir` landing area download_prefs() sets, never sees
        it. browser_download watched only that landing area, so from that pin
        on every click that downloaded - an attachment, a blob link made after
        the click (Indeed's "Download resume", 2026-11-11) - answered
        "neither saved a file nor showed one" with the file sitting in the
        engine's directory, and a browser_navigate to an attachment raised
        "Download is starting" and saved nothing anywhere a caller could reach.
        """
        self._context.on("page", self._watch_page_downloads)
        for page in self.pages():
            self._watch_page_downloads(page)

    def _watch_page_downloads(self, page) -> None:
        page.on("download", self._on_download)

    def _on_download(self, download) -> None:
        self.download_count += 1
        self.download_events.append((self.download_count, download))
        if self.download_started is not None:
            self.download_started(download)

    def downloads_since(self, count: int) -> list:
        """The engine's downloads numbered above `count`, oldest first."""
        return [d for n, d in self.download_events if n > count]

    def page(self):
        """The page a command drives: the newest live one.

        Newest and not first, because a site that opens a page of its own has
        moved the person's attention there, and acting on the one behind it
        would be acting where nobody is looking.
        """
        live = self.pages()
        if not live:
            raise RuntimeError("this browser has no page open; browser_navigate opens one")
        return live[-1]

    async def describe_pages(self) -> list[dict]:
        """Each page as url, title and whether it is the one a command drives.

        Title costs a round trip per page and url does not, so a page that will
        not answer contributes what it can rather than failing the whole list -
        a page mid-navigation must not make the others unreadable. A closed
        target is the exception: see below.
        """
        live = self.pages()
        out: list[dict] = []
        for page in live:
            row = {"active": page is live[-1], "url": "", "title": ""}
            # ⛔ `page.url` IS CACHED AND `page.title()` IS A ROUND TRIP, and
            # that is the whole difference between a row that reports and a
            # row that pretends. A browser whose engine has been killed goes
            # on answering its url from memory, so a description built out of
            # urls alone reads exactly like a healthy one - measured
            # 2026-09-14, a status answering "page: https://..." over a
            # process that no longer existed.
            with swallow("a page that cannot say where it is answers blank"):
                row["url"] = page.url
            # A title that will not come is ordinary - a page mid-navigation
            # must not make the others unreadable - but a CLOSED TARGET is
            # the browser being gone, and it goes to the caller, which is the
            # only thing that can say so.
            with swallow("a page mid-navigation cannot say its title",
                         unless=(TargetClosedError,)):
                row["title"] = await page.title()
            out.append(row)
        return out

    # --- the window -------------------------------------------------------------

    #: The bound the window frame is scaled to fit. The frame is the whole
    #: window, chrome included, so this is a ceiling on the picture handed to
    #: whoever is watching, not a viewport size; the engine never scales up.
    WATCH_SIZE = {"width": 1280, "height": 800}

    #: Frames a second to ask the engine for.
    #:
    #: ⛔ THE WRAPPER'S DEFAULT IS TEN AND THIS IS SOMEBODY WATCHING, which is
    #: the case the parameter exists for. The default is ten because a batch
    #: job that never looks at a frame should not pay for a live view: measured
    #: 2026-09-08, ten costs 257 KB/s and twenty-five costs 629. Here there IS
    #: somebody looking, so the bandwidth buys something.
    WATCH_FPS = 25

    #: A capture that has delivered nothing for this long is not a quiet page:
    #: it is a capture that has stopped. The engine delivers at WATCH_FPS
    #: whether or not anything on the page changed - measured 2026-09-14 on a
    #: page that never moves: 93 frames in 4 s, the longest gap 78 ms - so two
    #: seconds of silence is fifty missing frames.
    #:
    #: ⛔ A FRAME SERVED WITHOUT AN AGE IS A FROZEN PANE THAT LOOKS LIVE. The
    #: engine's window capture can end for good on its own: the WebRTC capturer
    #: it rests on reports a PERMANENT error the first time a headed window is
    #: minimised, the capture timer is cancelled, and nothing tells the client.
    #: This method then answered the last frame it held, forever, and the pane
    #: showed a search page while the browser was two sites further on. Now a
    #: frame older than this is a reason to stop and start the capture again;
    #: a restart that stays silent is dropped with the reason, so the pane says
    #: what is wrong instead of showing where the browser was.
    STALE_AFTER = 2.0

    async def watch_frame(self, timeout: float = 3.0) -> bytes:
        """The latest JPEG frame of the WINDOW the page lives in.

        `page.screenshot()` is the content viewport and can never show the
        pointer, which the engine draws in the browser chrome precisely so
        that no page can see it. A person watching an agent work wants the
        pointer, the tab strip and the address bar, and that is what the
        engine's screencast captures: the window, through the operating
        system, in the parent process, with nothing injected into the page.

        The capture is started on first use and kept running for the life of
        the page, so the frame answered here is at most a twenty-fifth of a
        second old - and if it is older than STALE_AFTER the capture is
        started again, because the engine does not say when one ends.
        """
        from . import masked

        protected = bool(masked.registry(self).raw)
        if not protected:
            return await self._watch_frame(timeout)
        await self.stop_watching()
        await masked.guard_pixels(self)
        try:
            frame = await self._watch_frame(timeout, protected=True)
        finally:
            await self.stop_watching()
        await masked.guard_pixels(self)
        return frame

    async def _watch_frame(self, timeout: float, *, protected: bool = False) -> bytes:
        page = self.page()
        key = id(page)
        state = self._watch.get(key)
        if (state is not None and state["latest"]
                and self._clock() - state["at"] > self.STALE_AFTER):
            await self._stop_watch(key)
            state = None
        if state is None:
            state = {"page": page, "latest": b"", "arrived": asyncio.Event(),
                     "at": self._clock()}

            def on_frame(frame: dict) -> None:
                state["latest"] = frame["data"]
                state["at"] = self._clock()
                state["arrived"].set()

            self._watch[key] = state
            try:
                await page.screencast.start(on_frame=on_frame,
                                            size=dict(self.WATCH_SIZE),
                                            fps=self.WATCH_FPS)
            except Exception as refused:
                if not protected:
                    self._watch.pop(key, None)
                # The installed engine or wrapper predates the screencast.
                # Say which feature is missing rather than surfacing a
                # protocol sentence about a guid.
                raise RuntimeError(
                    "the live window view needs invisible-playwright with "
                    "page.screencast and an engine from firefox-28 on: the "
                    "browser answered %s" % refused) from refused
        if not state["latest"]:
            try:
                await asyncio.wait_for(state["arrived"].wait(), timeout)
            except asyncio.TimeoutError:
                # Dropped, not kept: a capture that delivered nothing from the
                # start may have died at birth - the engine ends one on a
                # minimised window without a word - and keeping it would make
                # every later look wait on a capture that cannot answer. The
                # next look starts its own, which succeeds the moment the window
                # can be captured again.
                if not protected:
                    await self._stop_watch(key)
                raise RuntimeError(
                    "the window capture started but no frame arrived in "
                    "%.0f s; a minimised window is captured as nothing" % timeout)
        return state["latest"]

    async def stop_watching(self) -> None:
        for key in list(self._watch):
            state = self._watch[key]
            try:
                await state["page"].screencast.stop()
            except Exception:
                from .masked import MaskRefusal, SCREENSHOT_REFUSED

                raise MaskRefusal(SCREENSHOT_REFUSED) from None
            finally:
                state["latest"] = b""
            self._watch.pop(key, None)

    async def _stop_watch(self, key: int) -> None:
        state = self._watch.pop(key, None)
        if state is None:
            return
        with swallow("the page may already be gone, and the engine stops the "
                     "capture with the page either way"):
            await state["page"].screencast.stop()

    # --- the end ----------------------------------------------------------------

    async def close(self) -> None:
        self.stop_downloads()
        if self.background_downloads:
            await asyncio.wait([job.task for job in self.background_downloads.values()])
        self.background_downloads.clear()
        self._dialog_arm = None
        self._dialogs.clear()
        self._dialog_unreported.clear()
        self._dialog_dropped = 0
        self._dialog_tasks.clear()
        self.download_events.clear()
        if self._context is not None:
            with swallow("a context already gone may have dropped its dialog listener"):
                self._context.remove_listener("dialog", self._on_dialog)
        await self.network.close()
        for key in list(self._watch):
            await self._stop_watch(key)
        if self._context is not None:
            with swallow("a context already gone cannot be closed twice"):
                await self._context.close()
            self._context = None
        if self._ipw is not None:
            await self._ipw.__aexit__(None, None, None)
            # A failed close retains the engine handle and files for a retry.
            self._ipw = None
            self._browser = None
        self._forget_kept()
        self._drop_downloads()
        if self.passkeys is not None:
            self.passkeys.close()
            self.passkeys = None
        from .masked import forget

        forget(self)

    def stop_downloads(self) -> None:
        self.download_started = None
        for job in self.background_downloads.values():
            job.stop.set()

    def _forget_kept(self) -> None:
        """Remove what was kept for the browser, now that nothing can read it."""
        import shutil

        for path in self._kept:
            shutil.rmtree(path, ignore_errors=True)
        self._kept.clear()


#: How many of the engine's downloads a session remembers. Each is a handle to
#: a file in the engine's directory, which goes with the browser either way.
DOWNLOAD_EVENTS_KEPT = 64


def _describe_dialog(event: dict) -> str:
    where = " on " + " ".join(event["url"].split()) if event["url"] else ""
    why = ("armed by browser_handle_dialog" if event["source"] == "armed"
           else "default; nothing was armed")
    outcome = event["action"]
    if event["succeeded"] is False:
        outcome = "answer failed (attempted %s): %s" % (
            outcome, " ".join(event["error"].split()))
    elif event["succeeded"] is None:
        outcome = "answer pending (attempted %s)" % outcome
    line = "dialog: %s %s%s - %s (%s)." % (
        event["type"], json.dumps(event["message"]), where, outcome, why)
    if "prompt_text" in event:
        line += " prompt_text: %s." % json.dumps(event["prompt_text"])
    if event["source"] == "default" and event["action"] == "dismissed":
        line += (" To accept it, call browser_handle_dialog(accept=true) "
                 "and repeat the action.")
    return line


def _arm_page(page) -> None:
    """A listener that answers nothing: being there is what arms the engine."""
    page.on("filechooser", lambda _chooser: None)


def download_prefs(directory: str) -> dict:
    """Keep spontaneous downloads in this browser's private landing area."""
    return {
        "browser.download.folderList": 2,
        "browser.download.dir": os.path.abspath(directory),
        "browser.download.useDownloadDir": True,
        "browser.download.always_ask_before_handling_new_types": False,
        "browser.download.alwaysOpenPanel": False,
    }


def _passkey_engine(binary_path: str | None):
    """The hard-linked engine carrying the virtual authenticator bridge."""
    from invisible_playwright._engine import resolve_executable

    return passkeys.prepare_engine(resolve_executable(binary_path))


def webauthn_prefs() -> dict:
    """Make a WebAuthn request fail at once with NotAllowedError.

    ⛔ WITHOUT THESE, A PASSKEY OR SECURITY-KEY REQUEST NEVER ANSWERS. Firefox
    hands navigator.credentials.get()/create() to its USB token manager and
    shows a "use your security key" doorhanger, which is browser chrome: no
    screenshot, snapshot, click or key press here can see or dismiss it, and
    no key will ever be plugged in, so the promise stays pending and the site
    never offers its password or code fallback (Meta Business Suite's
    "confirm it's you" passkey modal spun forever, 2026-11-25).

    With no authenticator transport enabled, Firefox's authrs bridge refuses
    the request and WebAuthnTransactionParent rejects it with
    NotAllowedError, which is exactly what a person cancelling the prompt
    produces. PublicKeyCredential and navigator.credentials stay as stock
    Firefox has them, so the API surface a page fingerprints is unchanged.
    The soft token stays off: it is Mozilla's test authenticator and would
    answer with a credential instead of refusing."""
    return {
        "security.webauth.webauthn_enable_usbtoken": False,
        "security.webauth.webauthn_enable_softtoken": False,
    }


#: The one name Firefox's silent print writes; collected and renamed after.
PRINT_FILE = "page.pdf"


def print_prefs(directory: str) -> dict:
    """Make window.print() save a PDF silently instead of opening a dialog.

    ⛔ WITHOUT THESE, window.print() WEDGES THE BROWSER. Firefox opens its
    print preview and the page's script waits inside print() until somebody
    answers it, which nobody here can: the click that called it fails with
    "the page did not handle mouse event", and every later click, navigation
    and resize hangs until browser_close (Texas Comptroller account-status
    page, 2026-11-06; reproduced headless and headed). Saving to a file is
    what a person printing a page for a record wants anyway."""
    return {
        "print.always_print_silent": True,
        "print.show_print_progress": False,
        "print_printer": "Mozilla Save to PDF",
        "print.printer_Mozilla_Save_to_PDF.print_to_file": True,
        "print.printer_Mozilla_Save_to_PDF.print_to_filename":
            os.path.join(os.path.abspath(directory), PRINT_FILE),
    }
