"""Masked text stays private at the owner result boundary, not in page markup."""
from __future__ import annotations

import ast
import asyncio
import html
import inspect
import json
import logging
from pathlib import Path
from urllib.parse import quote, quote_plus

import pytest

from invisible_playwright_mcp.mcp import actions, clean, server
from test_owners import call, handle, owners as owners, success, text
from test_a_credential_is_typed_only_on_its_origin import (
    guarded_readback_in_node as guarded_readback_in_node, login_page as login_page,
)

VALUE = 'Q7secret<&"\'\\\u00e9 X9answer-' * 4
ORIGIN = "https://login.example.com"
REFUSAL = "screenshot refused: a masked value is on the page; nothing was captured"
PIXEL_TOOLS = [
    ("browser_take_screenshot", {}),
    ("browser_watch", {}),
    ("browser_click_at", {"x": 10, "y": 10}),
]


class Page:
    def __init__(self):
        self.value = ""
        self.captures = 0
        self.error = False

    async def fill(self, selector, value, **kwargs):
        self.value = value

    async def eval_on_selector(self, selector, expression, arg=None):
        if arg is not None:
            return {"kept": self.value == arg["text"], "empty": not self.value}
        if self.error:
            raise RuntimeError(VALUE)
        return [self.value]

    async def screenshot(self):
        self.captures += 1
        return b"png"


@pytest.fixture
async def filled(owners, monkeypatch):
    monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
    monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)
    success(await call("A", "browser_open"))
    session = owners.entries["A"].work._open["main"]
    page = Page()
    monkeypatch.setattr(session, "page", lambda: page)
    success(await call("A", "browser_type", {
        "selector": "#p", "text": VALUE, "expect_origin": ORIGIN,
        "expect_input_type": "text", "mask_value": True}))
    return session, page


async def test_catalogue_declares_a_boolean_default_false():
    tool = next(t for t in await server.mcp.list_tools() if t.name == "browser_type")
    assert tool.inputSchema["properties"]["mask_value"] == {
        "default": False, "title": "Mask Value", "type": "boolean"}


@pytest.mark.parametrize("value", ["true", 1, None])
async def test_mask_value_is_a_json_boolean_not_a_coerced_flag(owners, value):
    result = await call("A", "browser_type", {
        "selector": "#p", "text": VALUE, "expect_origin": ORIGIN, "mask_value": value})
    assert result.isError and "valid boolean" in text(result)
    assert not owners.entries["A"].work._open


@pytest.mark.parametrize("value,origin,reason", [
    (VALUE, None, "requires expect_origin"),
    ("short", ORIGIN, "text must be at least 8 characters"),
    ("123456x", ORIGIN, "text must be at least 8 characters"),
    ("", None, "requires expect_origin"),
])
async def test_mask_refusals_write_nothing(owners, monkeypatch, value, origin, reason):
    success(await call("A", "browser_open"))
    page = Page()
    monkeypatch.setattr(owners.entries["A"].work._open["main"], "page", lambda: page)
    args = {"selector": "#p", "text": value, "mask_value": True}
    if origin is not None:
        args["expect_origin"] = origin
    result = await call("A", "browser_type", args)
    assert result.isError
    assert text(result) == "mask_value refused: " + reason + "; nothing was written"
    assert page.value == ""


@pytest.mark.parametrize("value", ["123", "0729", "12345", "123456", "1234567", "1/2 3"])
async def test_short_numeric_values_are_accepted(owners, monkeypatch, value):
    monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
    monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)
    success(await call("A", "browser_open"))
    page = Page()
    monkeypatch.setattr(owners.entries["A"].work._open["main"], "page", lambda: page)
    result = await call("A", "browser_type", {
        "selector": "#p", "text": value, "expect_origin": ORIGIN, "mask_value": True})
    assert success(result) == "typed into #p"
    assert page.value == value


@pytest.mark.parametrize("value", ["abc", "ab123", "12a456", "123456x", "1/2", "12/"])
async def test_short_non_numeric_values_keep_the_original_refusal(owners, monkeypatch, value):
    success(await call("A", "browser_open"))
    page = Page()
    monkeypatch.setattr(owners.entries["A"].work._open["main"], "page", lambda: page)
    result = await call("A", "browser_type", {
        "selector": "#p", "text": value, "expect_origin": ORIGIN, "mask_value": True})
    assert result.isError
    assert text(result) == "mask_value refused: text must be at least 8 characters; nothing was written"
    assert page.value == ""


def test_short_value_matches_whole_with_digit_boundaries():
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    registry.register("123")
    for shown in ("123", "1 2 3", "1/2-3"):
        assert registry.redact(shown) == clean.MASKED_PASSWORD
    assert registry.redact("x123y") == "x" + clean.MASKED_PASSWORD + "y"
    for shown in ("41234", "1234", "4123", "٥123", "123١", "12", "124"):
        assert registry.redact(shown) == shown


def test_short_unicode_digits_and_their_json_form_are_masked():
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    registry.register("١٢٣")
    assert registry.redact("١ ٢/٣") == clean.MASKED_PASSWORD
    assert registry.redact(json.dumps("١ ٢/٣")) == '"' + clean.MASKED_PASSWORD + '"'


@pytest.mark.parametrize("shown", ["07 / 29", "07/29", "0729", "0 7.2-9"])
def test_short_expiry_redacts_all_separator_shapes(shown):
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    registry.register("0729")
    assert registry.redact(shown) == clean.MASKED_PASSWORD


@pytest.mark.parametrize("shown", ["07\t/29", "07\n/29", "07\u00a0/29", "07\u2010/29"])
def test_short_expiry_redacts_json_escaped_separators(shown):
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    registry.register("0729")
    assert registry.redact(json.dumps(shown)) == json.dumps(clean.MASKED_PASSWORD, ensure_ascii=False)


def test_short_values_redact_url_escaped_original_form():
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    registry.register("1/2 3")
    for form in (quote("1/2 3", safe=""), quote_plus("1/2 3")):
        assert registry.redact(form) == clean.MASKED_PASSWORD


def test_short_patterns_do_not_collide_with_long_values():
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    value = "\ue001123456789012345"
    registry.register_exact(value)
    registry.register("123")
    assert registry.redact(value) == clean.MASKED_PASSWORD


def test_long_value_matches_across_slashes():
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    registry.register("123456789012")
    assert registry.redact("1234/5678/9012") == clean.MASKED_PASSWORD


async def test_short_expiry_refuses_screenshot_when_input_is_reformatted(owners, monkeypatch):
    from invisible_playwright_mcp.mcp import masked

    success(await call("A", "browser_open"))
    session = owners.entries["A"].work._open["main"]
    page = Page()
    page.value = "07 / 29"
    monkeypatch.setattr(session, "page", lambda: page)
    masked.registry(session).register("0729")
    result = await call("A", "browser_take_screenshot")
    assert result.isError and text(result) == REFUSAL
    assert page.captures == 0


@pytest.mark.parametrize("shown", ["407 / 29", "07 / 294"])
async def test_short_screenshot_guard_respects_digit_boundaries(owners, monkeypatch, shown):
    from invisible_playwright_mcp.mcp import masked

    success(await call("A", "browser_open"))
    session = owners.entries["A"].work._open["main"]
    page = Page()
    page.value = shown
    monkeypatch.setattr(session, "page", lambda: page)
    masked.registry(session).register("0729")
    await masked.guard_pixels(session)


@pytest.mark.parametrize("value,shown", [("123", "123"), ("0729", "07 / 29")])
async def test_short_value_in_snapshot_is_exactly_eight_bullets(
        owners, monkeypatch, value, shown):
    from invisible_playwright_mcp.mcp import masked

    class SnapshotPage(Page):
        async def evaluate_read(self, expression):
            assert expression == actions.SNAPSHOT_JS
            return {"interactive_elements": [{"selector": "#p", "text": shown}]}

    success(await call("A", "browser_open"))
    session = owners.entries["A"].work._open["main"]
    monkeypatch.setattr(session, "page", lambda: SnapshotPage())
    masked.registry(session).register(value)
    snapshot = json.loads(success(await call("A", "browser_snapshot")))
    assert snapshot["interactive_elements"][0]["text"] == clean.MASKED_PASSWORD


@pytest.mark.parametrize("value,shown", [("0729", "07 / 29"), ("123456789012", "1234/5678/9012")])
async def test_slash_readback_reports_reformatting(owners, monkeypatch, guarded_readback_in_node, value, shown):
    class ExpiryPage(Page):
        async def fill(self, selector, value, **kwargs):
            self.value = shown

        async def eval_on_selector(self, selector, expression, arg=None, **kwargs):
            if arg is None:
                return [self.value]
            return guarded_readback_in_node(expression, self.value, arg, ORIGIN)

    monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
    monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)
    success(await call("A", "browser_open"))
    page = ExpiryPage()
    monkeypatch.setattr(owners.entries["A"].work._open["main"], "page", lambda: page)
    result = await call("A", "browser_type", {
        "selector": "#p", "text": value, "expect_origin": ORIGIN, "mask_value": True})
    assert success(result) == ("typed into #p; the page reformatted it, adding or "
                               "removing only spaces, dashes, dots or slashes")
    assert page.value == shown


async def test_registration_precedes_the_write_and_an_empty_clear_registers_nothing(
        filled, owners, monkeypatch):
    from invisible_playwright_mcp.mcp import masked

    session, page = filled
    registry = masked.registry(session)
    assert registry.redact(VALUE) == clean.MASKED_PASSWORD
    second = "Another-private-answer"

    async def fill(selector, value, **kwargs):
        if value:
            assert registry.redact(value) == clean.MASKED_PASSWORD
        page.value = value

    monkeypatch.setattr(page, "fill", fill)
    for value in (second, ""):
        result = await call("A", "browser_type", {
            "selector": "#p", "text": value, "expect_origin": ORIGIN, "mask_value": True})
        assert success(result) == "typed into #p"
    assert registry.redact(VALUE + second) == clean.MASKED_PASSWORD
    assert registry.redact("ordinary text") == "ordinary text"


@pytest.mark.parametrize("form", [
    lambda v: v, lambda v: html.escape(v, quote=True), lambda v: html.escape(v, quote=False),
    lambda v: json.dumps(v, ensure_ascii=True)[1:-1],
    lambda v: json.dumps(v, ensure_ascii=False)[1:-1],
    lambda v: quote(v, safe=""), quote_plus,
], ids=["raw", "html-quotes", "html", "json-ascii", "json-unicode", "url", "url-plus"])
async def test_raw_escaped_and_truncated_forms_are_one_mask(filled, form):
    from invisible_playwright_mcp.mcp import masked

    registry = masked.registry(filled[0])
    value = form(VALUE)
    for fragment in (value, value[:60], value[5:13], value[-8:]):
        assert registry.redact("before|" + fragment + "|after") == (
            "before|" + clean.MASKED_PASSWORD + "|after")
    assert registry.redact(value[:7]) == value[:7]


async def test_overlapping_and_adjacent_windows_merge_without_cascading(filled):
    from invisible_playwright_mcp.mcp import masked

    registry = masked.registry(filled[0])
    assert registry.redact(VALUE[:8] + VALUE[-8:]) == clean.MASKED_PASSWORD
    assert registry.redact(VALUE[:8] + "|" + VALUE[-8:]) == (
        clean.MASKED_PASSWORD + "|" + clean.MASKED_PASSWORD)


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("short", [False, True], ids=["long", "short"])
async def test_every_registered_tool_and_a_new_tool_pass_the_result_boundary(
        filled, monkeypatch, fails, short):
    """Walk the actual registry, not a hand-maintained list of tool names."""
    from invisible_playwright_mcp.mcp import masked

    value = "07 / 29" if short else VALUE
    if short:
        masked.registry(filled[0]).register("0729")
    seen = []
    redact = masked.redact_result

    def record(result, registries, shapes=True):
        seen.append(result)
        return redact(result, registries, shapes)

    monkeypatch.setattr(masked, "redact_result", record)

    async def answer() -> str:
        if fails:
            raise ValueError(value)
        return value

    async def future_tool() -> str:
        return value

    server.mcp.add_tool(future_tool)
    try:
        from mcp.server.fastmcp.tools.base import Tool

        capability = handle(await call("A", "browser_status"))
        for tool in server.mcp._tool_manager.list_tools():
            if tool.name == "browser_cookies_import":
                continue  # refused before it runs without a handle: test_cookies_import.py
            # Keep the SDK's normalization/error path; only replace the operation.
            stub = Tool.from_function(answer, name=tool.name)
            monkeypatch.setattr(tool, "fn_metadata", stub.fn_metadata)
            monkeypatch.setattr(tool, "fn", stub.fn)
            monkeypatch.setattr(tool, "parameters", stub.parameters)
            # The lowlevel server validates against its own cached listing.
            tool.__dict__.pop("output_schema", None)
            server.mcp._mcp_server._tool_cache.pop(tool.name, None)
            before = len(seen)
            arguments = ({"browser_handle": capability, "origins": ["https://intuit.com"]}
                         if tool.name == "browser_cookies_export" else {})
            result = await call("A", tool.name, arguments)
            assert len(seen) == before + 1, tool.name
            assert result.isError == fails
            assert value not in result.model_dump_json()
            assert clean.MASKED_PASSWORD in text(result)
    finally:
        server.mcp.remove_tool("future_tool")
        # Both caches now describe the stubs; later tests need the real tools.
        for tool in server.mcp._tool_manager.list_tools():
            tool.__dict__.pop("output_schema", None)
        server.mcp._mcp_server._tool_cache.clear()


async def test_errors_validation_unknown_tools_and_structured_content_are_redacted(
        filled, monkeypatch):
    result = await call("A", "missing-" + VALUE)
    assert result.isError and VALUE not in text(result)
    result = await call("A", "browser_click_at", {"x": VALUE, "y": 0})
    assert result.isError and VALUE not in text(result)

    async def structured() -> dict[str, str | list[str]]:
        return {"value": VALUE, VALUE: [VALUE]}

    server.mcp.add_tool(structured)
    try:
        result = await call("A", "structured")
        assert not result.isError
        assert VALUE not in result.model_dump_json()
        assert result.structuredContent == {
            "value": clean.MASKED_PASSWORD, clean.MASKED_PASSWORD: [clean.MASKED_PASSWORD]}
    finally:
        server.mcp.remove_tool("structured")


async def test_policy_errors_and_a_close_result_are_scrubbed(filled, owners):
    from invisible_playwright_mcp.mcp import masked

    registry = masked.registry(filled[0])
    registry.register("refused in owner mode")
    result = await call("A", "browser_navigate", {"url": "file:///tmp/not-read"})
    assert result.isError and clean.MASKED_PASSWORD in text(result)
    assert "refused in owner mode" not in text(result)

    async def close_and_echo() -> str:
        await owners.entries["A"].work.close("main")
        return VALUE

    server.mcp.add_tool(close_and_echo)
    try:
        assert success(await call("A", "close_and_echo")) == clean.MASKED_PASSWORD
        assert registry.redact(VALUE) == VALUE
    finally:
        server.mcp.remove_tool("close_and_echo")


@pytest.mark.parametrize("tool,args", PIXEL_TOOLS)
async def test_all_pixel_tools_refuse_before_capture(filled, tool, args):
    result = await call("A", tool, args)
    assert result.isError and text(result) == REFUSAL
    assert filled[1].captures == 0


async def test_presence_check_errors_fail_closed(filled):
    filled[1].value = ""
    filled[1].error = True
    result = await call("A", "browser_take_screenshot")
    assert result.isError and text(result) == REFUSAL
    assert filled[1].captures == 0


async def test_click_checks_again_after_the_click_reveals_a_value(filled, monkeypatch):
    from types import SimpleNamespace

    page = filled[1]
    page.value = ""

    async def nothing(*args, **kwargs):
        pass

    async def reveal(*args, **kwargs):
        page.value = VALUE

    monkeypatch.setattr(page, "mouse", SimpleNamespace(
        move=nothing, down=nothing, up=reveal, click=reveal), raising=False)
    monkeypatch.setattr(page, "wait_for_timeout", nothing, raising=False)
    result = await call("A", "browser_click_at", {"x": 10, "y": 10})
    assert result.isError and text(result) == REFUSAL
    assert page.captures == 0


async def test_live_watch_stops_before_a_fill_and_never_reuses_a_secret_frame(monkeypatch):
    from invisible_playwright_mcp.mcp.session import StealthSession
    from test_watch import _FakeContext

    session = StealthSession()
    session._context = _FakeContext()
    page = await session.new_page()
    state = Page()
    monkeypatch.setattr(page, "eval_on_selector", state.eval_on_selector, raising=False)
    monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
    monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)

    async def fill(selector, value, **kwargs):
        assert not session._watch and page.screencast.on_frame is None
        state.value = value

    monkeypatch.setattr(page, "fill", fill, raising=False)
    asyncio.get_running_loop().call_later(0.02, page.screencast.deliver, b"old frame")
    assert await session.watch_frame() == b"old frame"
    assert await actions.type_text(session, "#p", VALUE, ORIGIN, "text", True) == "typed into #p"
    assert not session._watch and page.screencast.stops == 1
    with pytest.raises(ValueError, match="^" + REFUSAL + "$"):
        await session.watch_frame()
    await actions.type_text(session, "#p", "", ORIGIN, "text")
    asyncio.get_running_loop().call_later(0.02, page.screencast.deliver, b"new clean frame")
    assert await session.watch_frame() == b"new clean frame"
    assert not session._watch and page.screencast.stops == 2
    await session.close()


async def test_failed_watch_stop_never_allows_a_later_fill(monkeypatch):
    from invisible_playwright_mcp.mcp.session import StealthSession
    from test_watch import _FakeContext

    session = StealthSession()
    session._context = _FakeContext()
    page = await session.new_page()
    state = Page()
    monkeypatch.setattr(page, "fill", state.fill, raising=False)

    async def failed():
        raise RuntimeError(VALUE)

    asyncio.get_running_loop().call_later(0.02, page.screencast.deliver, b"old frame")
    await session.watch_frame()
    monkeypatch.setattr(page.screencast, "stop", failed)
    for _ in range(2):
        with pytest.raises(ValueError, match="^" + REFUSAL + "$"):
            await actions.type_text(session, "#p", VALUE, ORIGIN, "text", True)
        assert state.value == ""
        assert session._watch[id(page)]["latest"] == b""
    await session.close()


@pytest.mark.parametrize("ending", ["timeout", "cancel"])
async def test_protected_watch_is_stopped_even_without_a_frame(monkeypatch, ending):
    from invisible_playwright_mcp.mcp import masked
    from invisible_playwright_mcp.mcp.session import StealthSession
    from test_watch import _FakeContext

    session = StealthSession()
    session._context = _FakeContext()
    page = await session.new_page()
    monkeypatch.setattr(page, "eval_on_selector", Page().eval_on_selector, raising=False)
    masked.registry(session).register(VALUE)
    task = asyncio.create_task(session.watch_frame(timeout=0.03 if ending == "timeout" else 5))
    while not page.screencast.starts:
        await asyncio.sleep(0)
    if ending == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(RuntimeError, match="no frame arrived"):
            await task
    assert not session._watch and page.screencast.stops == 1
    await session.close()


@pytest.mark.parametrize("end", ["close", "reopen", "session"])
async def test_registry_is_owner_scoped_and_dropped_with_the_browser(filled, owners, end):
    from invisible_playwright_mcp.mcp import masked

    registry = masked.registry(filled[0])
    async def echo() -> str:
        return VALUE
    server.mcp.add_tool(echo)
    try:
        assert success(await call("A", "echo")) == clean.MASKED_PASSWORD
        assert success(await call("B", "echo")) == VALUE
        if end == "session":
            await owners.session_ended("A")
        else:
            success(await call("A", "browser_close" if end == "close" else "browser_open"))
        assert registry.redact(VALUE) == VALUE
    finally:
        server.mcp.remove_tool("echo")


async def test_fill_handle_can_probe_the_screenshot_guard(filled):
    from invisible_playwright_mcp.mcp.owners import HANDLE_KEY
    from test_owners import identity

    capability = handle(await call("A", "browser_status"))
    result = await call("filler", "browser_take_screenshot",
                        meta={**identity("filler"), HANDLE_KEY: capability})
    assert result.isError and text(result) == REFUSAL


async def test_logs_do_not_disclose_registered_values_or_incoming_masked_arguments(filled):
    from invisible_playwright_mcp.mcp.owner_transport import CapabilityRedactor

    for message in (VALUE, "browser_type mask_value=True text=" + VALUE):
        record = logging.LogRecord("mcp.server.lowlevel.server", logging.DEBUG,
                                   "", 0, message, (), None)
        for filter_ in logging.getLogger("mcp.server.lowlevel.server").filters:
            if isinstance(filter_, CapabilityRedactor):
                filter_.filter(record)
        assert VALUE not in record.getMessage()


def test_pixel_producers_remain_an_explicit_inventory():
    root = Path(inspect.getfile(server)).parent
    found = set()
    for file in root.glob("*.py"):
        tree = ast.parse(file.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"screenshot", "pdf", "watch_frame"}:
                    found.add((file.name, node.func.attr))
                if node.func.attr == "start" and isinstance(node.func.value, ast.Attribute):
                    if node.func.value.attr == "screencast":
                        found.add((file.name, "screencast.start"))
    assert found == {("actions.py", "screenshot"), ("server.py", "watch_frame"),
                     ("session.py", "screencast.start")}


@pytest.mark.e2e
async def test_real_masked_text_readers_pixels_and_utility_world(login_page, owners, monkeypatch):
    from invisible_playwright.async_api import InvisiblePlaywright
    from invisible_playwright_mcp.mcp.session import StealthSession

    async with InvisiblePlaywright(seed=1, headless=True) as browser:
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto(login_page)
        # Fixture setup is page-owned code, never production masking logic.
        await page.evaluate("""() => {
            const p = document.querySelector('#p');
            p.type = 'text';
            p.oninput = () => p.setAttribute('value', p.value);
            document.body.insertAdjacentHTML('beforeend', '<div id=copy></div><div id=host></div>');
        }""")
        session = StealthSession()
        session._context = ctx
        owner = owners.caller("A")
        owner.work._open["main"] = session
        monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
        monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)
        value = "Canary9-private-generated-answer-" * 3
        result = await call("A", "browser_type", {
            "selector": "#p", "text": value, "expect_origin": login_page,
            "expect_input_type": "text", "mask_value": True})
        assert success(result) == "typed into #p"
        snapshot = json.loads(success(await call("A", "browser_snapshot")))
        entry = next(e for e in snapshot["interactive_elements"] if e["selector"] == "#p")
        assert entry["text"] == clean.MASKED_PASSWORD
        markup = success(await call("A", "browser_read_html", {"mode": "form"}))
        assert f'value="{clean.MASKED_PASSWORD}"' in markup
        assert value[:8] not in markup
        result = await call("A", "browser_evaluate", {"expression": "() => document.querySelector('#p').value"})
        assert json.loads(success(result)) == clean.MASKED_PASSWORD
        # Page-world lies must not blind the utility-world presence reader.
        await page.evaluate("""() => {
            window.originalValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
            Object.defineProperty(HTMLInputElement.prototype, 'value',
                {get: () => '', configurable: true});
        }""")
        for name, args in PIXEL_TOOLS:
            result = await call("A", name, args)
            assert result.isError and text(result) == REFUSAL
        await page.evaluate("() => { Object.defineProperty(HTMLInputElement.prototype, 'value', window.originalValue); }")
        success(await call("A", "browser_type", {
            "selector": "#p", "text": "", "expect_origin": login_page}))
        for location in ("body", "shadow-input", "shadow-text", "frame"):
            await page.evaluate("""where => {
                const copy = document.querySelector('#copy'), host = document.querySelector('#host');
                const value = 'Canary9-private-generated-answer-';
                copy.textContent = ''; if (host.shadowRoot) host.shadowRoot.innerHTML = '';
                if (where === 'body') copy.innerText = value;
                if (where.startsWith('shadow')) {
                    const root = host.shadowRoot || host.attachShadow({mode: 'open'});
                    root.innerHTML = where === 'shadow-input' ? '<textarea>' + value + '</textarea>' :
                        '<span>' + value + '</span>';
                }
                if (where === 'frame') copy.innerHTML = '<iframe srcdoc="<input value=' + value + '>"></iframe>';
            }""", location)
            if location == "frame":
                await page.wait_for_timeout(200)
            result = await call("A", "browser_take_screenshot")
            assert result.isError and text(result) == REFUSAL, location
        await page.evaluate("""() => {
            document.querySelector('#copy').innerHTML = '';
            document.querySelector('#host').shadowRoot.innerHTML = '';
        }""")
        result = await call("A", "browser_take_screenshot")
        assert not result.isError and result.content[0].type == "image"
        await owner.work.close_all()


# A synthetic card number (the Visa test number), never a real one.
CARD = "4111111111111111"
SPACED = "4111 1111 1111 1111"


def _bare(value: str) -> str:
    return "".join(c for c in value if not (c.isspace() or c in "-."))


class FormattingPage(Page):
    """A card field: whatever is typed is shown in groups of four, as
    `_GUARDED_STATE_JS` would read it back."""

    def __init__(self, keeps=True):
        super().__init__()
        self.keeps = keeps

    async def fill(self, selector, value, **kwargs):
        digits = _bare(value)
        self.value = " ".join(digits[i:i + 4] for i in range(0, len(digits), 4))

    async def eval_on_selector(self, selector, expression, arg=None, **kwargs):
        if arg is None:
            return [self.value]
        if not self.keeps:
            return {"kept": False, "empty": False, "exact": False}
        exact = self.value == arg["text"]
        kept = exact or (_bare(self.value) != "" and _bare(self.value) == _bare(arg["text"]))
        return {"kept": kept, "empty": not self.value, "exact": exact}


@pytest.mark.parametrize("shown", [
    SPACED, "4111-1111-1111-1111", "4111.1111.1111.1111", "4111 1111 1111 1111",
    "4111  1111\t1111\n1111", '{"text": "4111 1111 1111 1111"}', "1111 1111",
], ids=["spaces", "dashes", "dots", "nbsp", "mixed", "json", "fragment"])
def test_a_reformatted_value_is_masked(shown):
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    registry.register(CARD)
    redacted = registry.redact("card|" + shown + "|end")
    assert _bare(CARD)[:8] not in _bare(redacted)
    assert "1111 1111" not in redacted and "4111" not in redacted
    assert redacted.startswith("card|") and redacted.endswith("|end")
    assert clean.MASKED_PASSWORD in redacted


def test_separator_matching_does_not_mask_ordinary_text():
    from invisible_playwright_mcp.mcp import masked

    registry = masked.MaskedValues()
    registry.register(CARD)
    for ordinary in ("4111 1112 and more", "order 41-11-11", "ordinary text", "1111111"):
        assert registry.redact(ordinary) == ordinary
    # A whole exported cookie is still matched only where it appears whole.
    exact = masked.MaskedValues()
    exact.register_exact("cookie-value-0123456789")
    assert exact.redact("cookie value 0123456789") == "cookie value 0123456789"


@pytest.mark.parametrize("keeps", [True, False], ids=["read-back-tolerates", "read-back-fails"])
async def test_a_field_that_formats_the_value_never_shows_it(owners, monkeypatch, keeps):
    monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
    monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)
    success(await call("A", "browser_open"))
    page = FormattingPage(keeps)
    monkeypatch.setattr(owners.entries["A"].work._open["main"], "page", lambda: page)
    result = await call("A", "browser_type", {
        "selector": "#n", "text": CARD, "expect_origin": ORIGIN,
        "mask_value": True, "strict": True})
    if keeps:
        assert success(result) == ("typed into #n; the page reformatted it, adding or "
                                   "removing only spaces, dashes, dots or slashes")
    else:
        assert result.isError and "the write outcome is unknown" in text(result)
    assert page.value == SPACED

    async def snapshot_echo() -> str:
        return json.dumps({"selector": "#n", "text": page.value, "value": page.value})

    server.mcp.add_tool(snapshot_echo)
    try:
        answer = success(await call("A", "snapshot_echo"))
        assert SPACED not in answer and CARD not in answer and "1111" not in answer
        assert json.loads(answer)["text"] == clean.MASKED_PASSWORD
    finally:
        server.mcp.remove_tool("snapshot_echo")
    result = await call("A", "browser_take_screenshot")
    assert result.isError and text(result) == REFUSAL
    assert page.captures == 0


def test_the_read_back_accepts_only_its_documented_shapes():
    valid = actions._guarded_state_valid
    assert valid({"kept": True, "empty": False, "exact": True}, "x")
    assert valid({"kept": True, "empty": False, "exact": False}, "x")
    assert valid({"kept": False, "empty": True}, "x")
    assert valid({"kept": True, "empty": True}, "")
    assert not valid({"kept": False, "empty": False, "exact": False}, "x")
    assert not valid({"kept": True, "empty": True}, "x")
    assert not valid({"kept": True, "empty": False, "other": 1}, "x")
    assert not valid({"kept": 1, "empty": False}, "x")
    assert not valid(None, "x")


@pytest.mark.e2e
async def test_real_card_field_that_groups_digits(login_page, owners, monkeypatch):
    from invisible_playwright.async_api import InvisiblePlaywright
    from invisible_playwright_mcp.mcp.session import StealthSession

    async with InvisiblePlaywright(seed=1, headless=True) as browser:
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto(login_page)
        # Fixture setup is page-owned code: a card input that shows four groups.
        await page.evaluate("""() => {
            const p = document.querySelector('#p');
            p.type = 'text';
            p.addEventListener('input', () => {
                const digits = p.value.replace(/\\D/g, '');
                p.value = digits.replace(/(.{4})(?=.)/g, '$1 ');
            });
        }""")
        session = StealthSession()
        session._context = ctx
        owner = owners.caller("A")
        owner.work._open["main"] = session
        monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
        monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)
        result = await call("A", "browser_type", {
            "selector": "#p", "text": CARD, "expect_origin": login_page,
            "mask_value": True, "strict": True})
        assert success(result).startswith("typed into #p; the page reformatted it")
        assert await page.evaluate("() => document.querySelector('#p').value") == SPACED
        for name, args in (("browser_snapshot", {}), ("browser_read_text", {}),
                           ("browser_read_html", {"mode": "form"}),
                           ("browser_evaluate",
                            {"expression": "() => document.querySelector('#p').value"})):
            answer = (await call("A", name, args)).model_dump_json()
            assert SPACED not in answer and CARD not in answer, name
            assert "4111 1111" not in answer and "1111 1111" not in answer, name
        snapshot = json.loads(success(await call("A", "browser_snapshot")))
        entry = next(e for e in snapshot["interactive_elements"] if e["selector"] == "#p")
        assert entry["text"] == clean.MASKED_PASSWORD
        result = await call("A", "browser_take_screenshot")
        assert result.isError and text(result) == REFUSAL
        await owner.work.close_all()


@pytest.mark.e2e
@pytest.mark.parametrize("value,shown", [("123", "123"), ("0729", "07 / 29")])
async def test_real_short_masked_field(login_page, owners, monkeypatch, value, shown):
    from invisible_playwright.async_api import InvisiblePlaywright
    from invisible_playwright_mcp.mcp.session import StealthSession

    async with InvisiblePlaywright(seed=1, headless=True) as browser:
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto(login_page)
        await page.evaluate("""() => {
            const p = document.querySelector('#p');
            p.type = 'text';
            p.addEventListener('input', () => {
                const digits = p.value.replace(/\\D/g, '');
                p.value = digits.length === 4 ? digits.slice(0, 2) + ' / ' + digits.slice(2) : digits;
            });
        }""")
        session = StealthSession()
        session._context = ctx
        owner = owners.caller("A")
        owner.work._open["main"] = session
        monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
        monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)
        result = await call("A", "browser_type", {
            "selector": "#p", "text": value, "expect_origin": login_page, "mask_value": True})
        assert success(result).startswith("typed into #p")
        assert await page.evaluate("() => document.querySelector('#p').value") == shown
        snapshot = json.loads(success(await call("A", "browser_snapshot")))
        entry = next(e for e in snapshot["interactive_elements"] if e["selector"] == "#p")
        assert entry["text"] == clean.MASKED_PASSWORD
        for name, args in (("browser_read_text", {}), ("browser_read_html", {"mode": "form"}),
                           ("browser_evaluate", {
                               "expression": "() => document.querySelector('#p').value"})):
            answer = (await call("A", name, args)).model_dump_json()
            assert shown not in answer and value not in answer, name
        result = await call("A", "browser_take_screenshot")
        assert result.isError and text(result) == REFUSAL
        await owner.work.close_all()


class _TextFrame:
    def __init__(self, answer):
        self.answer = answer

    async def eval_on_selector(self, selector, expression):
        return self.answer


def _session_reading(*answers):
    class Page:
        frames = [_TextFrame(answer) for answer in answers]

    class Session:
        def page(self):
            return Page()

    return Session()


@pytest.mark.parametrize("value,shown", [
    ("302", "Version: 3.02"), ("947", "Total $9.47"), ("1029", "Delivered 10/29")])
async def test_a_short_value_in_page_text_does_not_refuse_pixels(value, shown):
    """2026-11-18: after a card fill, a CVC or expiry matched prices and
    version numbers on every later page, and screenshots were refused for the
    rest of the browser's life."""
    from invisible_playwright_mcp.mcp import masked

    session = _session_reading([{"text": shown}, ""])
    masked.registry(session).register(value)
    await masked.guard_pixels(session)


@pytest.mark.parametrize("value,shown", [("302", "302"), ("0729", "07 / 29")])
async def test_a_short_value_in_a_field_still_refuses_pixels(value, shown):
    from invisible_playwright_mcp.mcp import masked

    session = _session_reading([{"text": "nothing"}], [shown])
    masked.registry(session).register(value)
    with pytest.raises(masked.MaskRefusal):
        await masked.guard_pixels(session)


async def test_a_long_value_in_page_text_still_refuses_pixels():
    from invisible_playwright_mcp.mcp import masked

    session = _session_reading([{"text": "echo: Pw-0123456789-secret"}, ""])
    masked.registry(session).register("Pw-0123456789-secret")
    with pytest.raises(masked.MaskRefusal):
        await masked.guard_pixels(session)


@pytest.mark.parametrize("entry", [{"text": 1}, {"text": "x", "more": "y"}, {"value": "x"}, 7, None])
async def test_a_malformed_presence_entry_refuses_pixels(entry):
    from invisible_playwright_mcp.mcp import masked

    session = _session_reading([entry])
    masked.registry(session).register("302")
    with pytest.raises(masked.MaskRefusal):
        await masked.guard_pixels(session)


@pytest.mark.e2e
async def test_real_short_value_is_found_in_its_field_not_in_page_text(login_page, owners, monkeypatch):
    from invisible_playwright.async_api import InvisiblePlaywright
    from invisible_playwright_mcp.mcp.session import StealthSession

    async with InvisiblePlaywright(seed=1, headless=True) as browser:
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto(login_page)
        await page.evaluate("""() => {
            const p = document.querySelector('#p');
            p.type = 'text';
            const note = document.createElement('p');
            note.textContent = 'Version: 3.02 - total $3.02';
            document.body.appendChild(note);
        }""")
        session = StealthSession()
        session._context = ctx
        owner = owners.caller("A")
        owner.work._open["main"] = session
        monkeypatch.setattr(actions, "GUARD_SETTLE_S", 0)
        monkeypatch.setattr(actions, "GUARD_SINCE_START_S", 0)
        success(await call("A", "browser_type", {
            "selector": "#p", "text": "302", "expect_origin": login_page, "mask_value": True}))
        refused = await call("A", "browser_take_screenshot")
        assert refused.isError and text(refused) == REFUSAL
        success(await call("A", "browser_type", {
            "selector": "#p", "text": "", "expect_origin": login_page}))
        shot = await call("A", "browser_take_screenshot")
        assert not shot.isError
        assert "3.02" not in success(await call("A", "browser_read_text"))
        await owner.work.close_all()
