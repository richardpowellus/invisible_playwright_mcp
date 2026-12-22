"""Fork-only, credential-bearing export from the engine's cookie jar, and import into it."""
from __future__ import annotations

import json
import os
import re
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from ipaddress import ip_address
from typing import Literal

from invisible_playwright.async_api import TargetClosedError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import masked

TOOL = "browser_cookies_export"
IMPORT_TOOL = "browser_cookies_import"
#: Both carry cookie values, one in its result and one in its arguments.
TOOLS = frozenset({TOOL, IMPORT_TOOL})
DOMAINS_ENV = "STEALTHFOX_COOKIE_EXPORT_DOMAINS"
#: Domains exportable ONLY through a delegated call: one carrying the owner's
#: fill handle in ``_meta`` (the trusted credential filler, which stores the
#: value without returning it). The owner itself cannot export these, so a
#: cookie on this list never reaches the agent driving the browser.
DELEGATED_DOMAINS_ENV = "STEALTHFOX_COOKIE_EXPORT_DELEGATED_DOMAINS"
MAX_COOKIES = 200
MAX_BYTES = 256 * 1024
DISABLED = "cookie export is not enabled on this server"
DELEGATED_DISABLED = "delegated cookie export is not enabled on this server"
FAILED = "cookie export failed; no cookies were exported"
IMPORT_DELEGATED_ONLY = "cookie import is served only to a delegated call"
IMPORT_ARGUMENTS = ("cookie import requires cookies: 1..200 objects in browser_cookies_export's "
                    "shape, and nothing else but browser")
IMPORT_FAILED = "cookie import failed; the browser may hold some of the cookies"
active: ContextVar[bool] = ContextVar("cookie_export_active", default=False)
result: ContextVar[str | None] = ContextVar("cookie_export_result", default=None)
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                   r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", re.ASCII)


class ExportError(ValueError):
    """A fixed diagnostic that never includes engine data or arguments."""


class ExportArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    browser_handle: str
    origins: list[str] = Field(min_length=1, max_length=8)


class _Cookie(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True, allow_inf_nan=False)
    name: str
    value: str
    domain: str
    path: str
    expires: float
    http_only: bool = Field(alias="httpOnly")
    secure: bool
    same_site: Literal["Lax", "Strict", "None"] = Field(alias="sameSite")


class _ImportedCookie(BaseModel):
    """One cookie as `export` returns it, every field required."""
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True,
                              allow_inf_nan=False)
    name: str  # may be empty, as in an export; import_ leaves those out
    value: str
    domain: str
    path: Literal["/"]
    expires: float
    http_only: bool
    secure: bool
    same_site: Literal["Lax", "Strict", "None"]


class ImportArguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    browser: Literal["main", "support"] | None = None
    cookies: list[_ImportedCookie] = Field(min_length=1, max_length=MAX_COOKIES)


def _host(value: str) -> str:
    host = value.lower()
    if len(host) > 253 or _HOST.fullmatch(host) is None:
        raise ExportError("cookie export requires DNS hosts without ports or URL components")
    try:
        ip_address(host)
    except ValueError:
        return host
    raise ExportError("cookie export requires DNS hosts, not IP addresses")


def matches_suffix(host: str, suffix: str) -> bool:
    return host == suffix or host.endswith("." + suffix)


def allowed_origins(origins: list[str], delegated: bool = False) -> tuple[list[str], list[str]]:
    suffixes = _suffixes(delegated)
    hosts = []
    for origin in origins:
        if not origin.startswith("https://"):
            raise ExportError("cookie export requires https://<host> origins")
        host = _host(origin[len("https://"):])
        if not any(matches_suffix(host, suffix) for suffix in suffixes):
            raise ExportError("cookie export origin is outside the server allowlist")
        hosts.append(host)
    return hosts, suffixes


def _suffixes(delegated: bool) -> list[str]:
    # The two lists never mix: a direct call reads only DOMAINS_ENV and a
    # delegated one only DELEGATED_DOMAINS_ENV.
    configured = os.environ.get(DELEGATED_DOMAINS_ENV if delegated else DOMAINS_ENV, "")
    if not any(item.strip() for item in configured.split(",")):
        raise ExportError(DELEGATED_DISABLED if delegated else DISABLED)
    try:
        return [_host(item.strip()) for item in configured.split(",")]
    except ExportError:
        raise ExportError("cookie export domain allowlist is invalid") from None


def arguments(arguments: dict) -> ExportArguments:
    try:
        return ExportArguments.model_validate(arguments)
    except ValidationError:
        raise ExportError(
            "cookie export requires only browser_handle (string) and origins "
            "(array of 1..8 strings)") from None


async def export(session, origins: list[str], hosts: list[str], suffixes: list[str]) -> str:
    try:
        # The engine supplies httpOnly cookies and URL applicability, never page JS.
        jar = await session._context.cookies(origins)
        selected = []
        now = time.time()
        for raw in jar:
            cookie = _Cookie.model_validate(raw)
            domain = cookie.domain.removeprefix(".").lower()
            if not any(matches_suffix(domain, suffix) for suffix in suffixes):
                continue
            domain = _host(domain)
            if not any(host == domain or (cookie.domain.startswith(".")
                                         and matches_suffix(host, domain)) for host in hosts):
                continue
            # Origins have the root path; narrower cookies must not be exported.
            if cookie.path != "/" or (cookie.expires != -1 and cookie.expires <= now):
                continue
            selected.append(cookie.model_dump())
            if len(selected) > MAX_COOKIES:
                raise ExportError("cookie export exceeds the 200-cookie limit")
        payload = json.dumps({
            "cookies": selected, "count": len(selected), "origins": origins,
            "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }, separators=(",", ":"), allow_nan=False)
        if len(payload.encode("utf-8")) > MAX_BYTES:
            raise ExportError("cookie export exceeds the 256 KiB limit")
        values = masked.registry(session)
        for cookie in selected:
            if len(cookie["value"]) >= 16:
                values.register_exact(cookie["value"])
        session.network.protect(values)
        result.set(payload)
        return payload
    except ExportError:
        raise
    except TargetClosedError:
        raise TargetClosedError(FAILED) from None
    except Exception:
        # Engine/validation diagnostics can contain the entire jar.
        raise ExportError(FAILED) from None


def import_arguments(arguments: dict, delegated: bool) -> list[_ImportedCookie]:
    """The cookies one import may set, or a refusal that repeats none of them.

    Delegated only, and only for domains a delegated export may read: a cookie
    can come back into a browser exactly where it could have left one.
    """
    if not delegated:
        raise ExportError(IMPORT_DELEGATED_ONLY)
    suffixes = _suffixes(delegated=True)
    try:
        given = ImportArguments.model_validate(arguments).cookies
    except ValidationError:
        raise ExportError(IMPORT_ARGUMENTS) from None
    if sum(len(c.model_dump_json().encode("utf-8")) for c in given) > MAX_BYTES:
        raise ExportError("cookie import exceeds the 256 KiB limit")
    now = time.time()
    for cookie in given:
        host = _host(cookie.domain.removeprefix("."))
        if not any(matches_suffix(host, suffix) for suffix in suffixes):
            raise ExportError("cookie import domain is outside the server allowlist")
        if cookie.expires != -1 and cookie.expires <= now:
            raise ExportError("cookie import refuses an expired cookie")
    return given


async def import_(session, given: list[_ImportedCookie]) -> dict:
    # The engine drops a nameless cookie without saying so; do not count it.
    given = [c for c in given if c.name]
    # Masked before the browser holds them, so no read can come first.
    values = masked.registry(session)
    for cookie in given:
        if len(cookie.value) >= 16:
            values.register_exact(cookie.value)
    session.network.protect(values)
    try:
        await session._context.add_cookies([{
            "name": c.name, "value": c.value, "domain": c.domain, "path": c.path,
            "expires": c.expires, "httpOnly": c.http_only, "secure": c.secure,
            "sameSite": c.same_site} for c in given])
    except TargetClosedError:
        raise TargetClosedError(IMPORT_FAILED) from None
    except Exception:
        # Engine diagnostics can contain the cookies.
        raise ExportError(IMPORT_FAILED) from None
    return {"imported": len(given)}
