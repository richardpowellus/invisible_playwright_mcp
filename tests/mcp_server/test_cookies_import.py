"""Putting cookies back into a browser: delegated only, all or none, never echoed."""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from unittest.mock import AsyncMock

import pytest
from invisible_playwright.async_api import TargetClosedError

from invisible_playwright_mcp.mcp import cookies, masked, server
from invisible_playwright_mcp.mcp.owners import HANDLE_ERROR, HANDLE_KEY
from invisible_playwright_mcp.mcp.session import StealthSession
from test_network import Context
from test_owners import call, handle, identity, owners as owners, success, text

pytestmark = pytest.mark.skipif(os.name != "posix", reason="mcpd owner mode requires POSIX flock")
CANARY = "CookieCanary9-private<&-'value"


def cookie(**changes):
    return dict({"name": "device", "value": CANARY, "domain": ".chase.com", "path": "/",
                 "expires": time.time() + 86400, "http_only": True, "secure": True,
                 "same_site": "None"}, **changes)


@pytest.fixture
async def opened(owners, monkeypatch):
    monkeypatch.setenv(cookies.DELEGATED_DOMAINS_ENV, "claude.com,chase.com")
    capability = handle(await call("A", "browser_open"))
    session = owners.entries["A"].work._open["main"]
    context = Context()
    context.add_cookies = AsyncMock()
    session._context = context
    session.network.attach(context)
    return capability, session, context


async def restore(opened, given=None, **changes):
    arguments = dict({"cookies": [cookie()] if given is None else given}, **changes)
    return await call("filler", cookies.IMPORT_TOOL, arguments,
                      meta={**identity("filler"), HANDLE_KEY: opened[0]})


async def test_an_export_goes_back_in_as_it_came_out(opened):
    raw = {"name": "device", "value": CANARY, "domain": ".chase.com", "path": "/",
           "expires": 4102444800.5, "httpOnly": True, "secure": True, "sameSite": "Lax"}
    opened[2].cookies = AsyncMock(return_value=[raw])
    exported = json.loads(success(await call(
        "filler", cookies.TOOL, {"browser_handle": opened[0], "origins": ["https://secure.chase.com"]},
        meta={**identity("filler"), HANDLE_KEY: opened[0]})))["cookies"]
    assert json.loads(success(await restore(opened, exported))) == {"imported": 1}
    opened[2].add_cookies.assert_awaited_once_with([raw])


async def test_the_owner_cannot_import_even_with_its_own_handle_as_an_argument(opened):
    for extra in ({}, {"browser_handle": opened[0]}):
        result = await call("A", cookies.IMPORT_TOOL, {"cookies": [cookie()], **extra})
        assert result.isError and text(result) == cookies.IMPORT_DELEGATED_ONLY
    opened[2].add_cookies.assert_not_awaited()


async def test_a_revoked_handle_imports_nothing(opened):
    success(await call("A", "browser_close"))
    result = await restore(opened)
    assert result.isError and text(result) == HANDLE_ERROR
    opened[2].add_cookies.assert_not_awaited()


async def test_only_the_delegated_list_opens_the_way_in(opened, monkeypatch):
    monkeypatch.setenv(cookies.DOMAINS_ENV, "intuit.com")
    result = await restore(opened, [cookie(domain=".intuit.com")])
    assert result.isError and "outside the server allowlist" in text(result)
    monkeypatch.delenv(cookies.DELEGATED_DOMAINS_ENV)
    result = await restore(opened)
    assert result.isError and text(result) == cookies.DELEGATED_DISABLED
    opened[2].add_cookies.assert_not_awaited()


@pytest.mark.parametrize("bad", [
    {"domain": ".evilchase.com"}, {"domain": ".com"}, {"domain": "chase.com.evil.com"},
    {"domain": "127.0.0.1"}, {"domain": ""}, {"path": "/private"}, {"expires": 1.0},
    {"expires": CANARY}, {"expires": float("inf")}, {"name": None}, {"value": 1},
    {"http_only": "yes"}, {"same_site": "none"}, {"extra": CANARY},
])
async def test_one_bad_cookie_refuses_them_all_without_repeating_any(opened, bad):
    result = await restore(opened, [cookie(), cookie(**bad)])
    assert result.isError and CANARY not in text(result)
    opened[2].add_cookies.assert_not_awaited()


@pytest.mark.parametrize("given", [[], "[]", None, [1], [cookie()] * 201,
                                   [cookie(value="x" * cookies.MAX_BYTES)]])
async def test_the_list_is_bounded_and_not_coerced(opened, given):
    result = await call("filler", cookies.IMPORT_TOOL, {"cookies": given},
                        meta={**identity("filler"), HANDLE_KEY: opened[0]})
    assert result.isError
    opened[2].add_cookies.assert_not_awaited()


async def test_unknown_arguments_are_refused(opened):
    result = await restore(opened, origins=["https://secure.chase.com"])
    assert result.isError and text(result) == cookies.IMPORT_ARGUMENTS
    opened[2].add_cookies.assert_not_awaited()


async def test_long_values_are_masked_before_the_browser_has_them(opened, monkeypatch):
    seen = []

    async def add(given):
        seen.append(masked.registry(opened[1]).redact(CANARY))
    opened[2].add_cookies.side_effect = add
    success(await restore(opened, [cookie(), cookie(name="locale", value="en")]))
    assert seen == [masked.MASKED_PASSWORD]

    async def echo(*args, **kwargs):
        return "en " + CANARY
    monkeypatch.setattr(server.actions, "evaluate", echo)
    answer = await call("A", "browser_evaluate", {"expression": "document.cookie"})
    assert text(answer) == "en " + masked.MASKED_PASSWORD


@pytest.mark.parametrize("failure", [RuntimeError(CANARY), TargetClosedError(CANARY)])
async def test_an_engine_failure_says_nothing_about_the_cookies(opened, caplog, failure):
    caplog.set_level(logging.DEBUG)

    async def add(given):
        logging.getLogger("invisible_playwright_mcp").error("engine %s", CANARY)
        raise failure
    opened[2].add_cookies.side_effect = add
    result = await restore(opened)
    assert result.isError and CANARY not in result.model_dump_json()
    assert CANARY not in caplog.text
    assert not cookies.active.get()


async def test_a_nameless_cookie_is_left_out_and_not_counted(opened):
    assert json.loads(success(await restore(opened, [cookie(name=""), cookie()]))) == {"imported": 1}
    assert [c["name"] for c in opened[2].add_cookies.await_args.args[0]] == ["device"]


async def test_dialog_news_stays_out_of_the_answer(opened):
    opened[1].dialog_news = lambda: "dialog: hello"
    assert json.loads(success(await restore(opened))) == {"imported": 1}


async def test_a_support_handle_restores_the_support_browser_only(opened, owners):
    support = handle(await call("A", "browser_open", {"browser": "support"}))
    context = Context()
    context.add_cookies = AsyncMock()
    owners.entries["A"].work._open["support"]._context = context
    result = await call("filler", cookies.IMPORT_TOOL, {"cookies": [cookie()]},
                        meta={**identity("filler"), HANDLE_KEY: support})
    success(result)
    context.add_cookies.assert_awaited_once()
    opened[2].add_cookies.assert_not_awaited()


@pytest.mark.e2e
@pytest.mark.skipif(sys.platform not in ("linux", "win32"),
                    reason="the engine supports Linux and Windows, not darwin")
async def test_a_new_browser_holds_what_another_exported(monkeypatch):
    monkeypatch.setenv(cookies.DELEGATED_DOMAINS_ENV, "chase.com")
    options = {"headless": True}
    if os.environ.get("STEALTHFOX_BINARY"):
        options["binary_path"] = os.environ["STEALTHFOX_BINARY"]
    origin = "https://secure.chase.com"
    given = [cookie(name="", value="nameless"), cookie(),
             # What export says of a cookie set with no SameSite and no Secure.
             cookie(name="noattr", value="v", http_only=False, secure=False),
             cookie(name="plain", value="v", http_only=False, same_site="Lax")]
    for _ in range(2):  # the second round imports what the first browser exported
        session = StealthSession(**options)
        await session.start()
        try:
            # Before any page: a site must find the cookies on its first request.
            await cookies.import_(session, cookies.import_arguments({"cookies": given}, True))
            hosts, suffixes = cookies.allowed_origins([origin], delegated=True)
            back = json.loads(await cookies.export(session, [origin], hosts, suffixes))["cookies"]
            given = [c for c in given if c["name"]]
        finally:
            await session.close()
        assert [{k: c[k] for k in c if k != "expires"} for c in sorted(back, key=lambda c: c["name"])] == \
            [{k: c[k] for k in c if k != "expires"} for c in given]
        assert all(abs(b["expires"] - g["expires"]) < 2 for b, g in
                   zip(sorted(back, key=lambda c: c["name"]), given))
        given = sorted(back, key=lambda c: c["name"])
