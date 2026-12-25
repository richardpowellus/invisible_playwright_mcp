"""Owner mode: what a client that shows only `structuredContent` shows.

Claude Code shows its model the structured content of a result in place of its
text blocks. On 2026-12-24 that hid the fill handle, the private directories
and the scp lines of browser_open and browser_status from every session.
"""
import os

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="mcpd owner mode requires POSIX flock")

from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

from invisible_playwright_mcp.mcp import server
from invisible_playwright_mcp.mcp.owners import HANDLE_KEY
from test_owners import call, handle, identity, owners as owners, success, text


def shown(result):
    """The words a structured-content client shows: the text blocks count only
    when there is no structured content."""
    if result.structuredContent is None:
        return text(result)
    return "\n".join(v for v in result.structuredContent.values() if isinstance(v, str))


@pytest.mark.parametrize("role", ["main", "support"])
async def test_a_structured_client_is_shown_the_handle_and_the_directories(
        owners, monkeypatch, tmp_path, role):
    for name in ("uploads", "downloads"):
        (tmp_path / name).mkdir()
    owners.upload_roots = [str(tmp_path / "uploads")]
    owners.download_roots = [str(tmp_path / "downloads")]
    monkeypatch.setenv(server.actions.FILE_HOST_ENV, "files.invalid")
    opened = await call("A", "browser_open", {"browser": role})
    status = await call("A", "browser_status", {"browser": role})
    for result in (opened, status):
        lines = shown(result).splitlines()
        assert shown(result) == success(result)
        assert lines[-1] == "fill handle: " + handle(opened)
        for start in ("upload dir: ", "download dir: ", "files host: ", "fetch with: "):
            assert any(line.startswith(start) for line in lines), start
    assert "seed" in shown(opened)
    assert opened.structuredContent["opened"] is True
    assert status.structuredContent["typing"]["state"] == "idle"
    # The filler reads the text blocks: the handle stays their final line.
    assert text(status).splitlines()[-1] == "fill handle: " + handle(opened)


async def test_the_handle_is_shown_only_to_its_owner(owners):
    a = handle(await call("A", "browser_open"))
    b = await call("B", "browser_open")
    assert handle(b) != a
    for result in (b, await call("B", "browser_status"), await call("B", "browser_list"),
                   await call("C", "browser_status")):
        assert a not in result.model_dump_json()


async def test_the_copy_is_redacted_like_the_text(owners, monkeypatch):
    success(await call("A", "browser_open"))
    from invisible_playwright_mcp.mcp.state import Answer, TypingAnswer, TypingState
    seed = "secret key: JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"

    async def leaks(role):
        return Answer(seed, TypingAnswer(typing=TypingState(state="idle")))

    monkeypatch.setattr(owners.entries["A"].work, "status", leaks)
    result = await call("A", "browser_status")
    assert "JBSWY3DPEHPK3PXP" not in result.model_dump_json()
    assert shown(result) == text(result)


async def test_an_error_with_a_state_is_shown_whole(owners, monkeypatch):
    from invisible_playwright_mcp.mcp.state import OpenAnswer, Refusal

    success(await call("A", "browser_open"))

    async def refuses(*args, **kwargs):
        raise Refusal("libgtk-3.so.0 is missing", OpenAnswer(opened=False, cause="missing_libraries"))

    monkeypatch.setattr(owners.entries["A"].work, "open", refuses)
    result = await call("A", "browser_open", {"seed": 7})
    assert result.isError and "libgtk-3.so.0" in shown(result)


async def test_every_tool_with_an_output_schema_says_where_its_text_is(owners):
    """Any tool, including one an upstream merge adds or converts later."""
    seen = set()
    for tool in await server.mcp.list_tools():
        properties = set((tool.outputSchema or {}).get("properties") or {})
        if tool.outputSchema is None:
            continue
        assert properties == {"result"} or "text" in properties, tool.name
        seen.add(tool.name)
    assert {"browser_open", "browser_status", "browser_type", "browser_download",
            "browser_download_status"} <= seen


async def test_the_sdk_client_accepts_the_result_against_the_schema(owners):
    async with create_connected_server_and_client_session(server.mcp._mcp_server) as client:
        opened = await client.call_tool("browser_open", {}, meta=identity("A"))
        assert shown(opened).splitlines()[-1].startswith("fill handle: bh_")


async def test_a_delegated_status_still_ends_with_the_handle(owners):
    capability = handle(await call("A", "browser_open"))
    result = await call("filler", "browser_status",
                        meta={**identity("filler"), HANDLE_KEY: capability})
    assert text(result).splitlines()[-1] == "fill handle: " + capability
    assert "upload dir: " not in shown(result)
