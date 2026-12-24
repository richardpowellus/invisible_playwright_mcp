"""A new profile starts with Firefox's certificate data from an earlier one."""
from __future__ import annotations

import os
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="owner mode requires POSIX")

from invisible_playwright.async_api import Error

from invisible_playwright_mcp.mcp import actions, security_state as state
from test_owners import call, owners as owners, success, text

BUILD = 20261104013450
LAST_CHECK = 'user_pref("services.settings.security-state.intermediates.last_check", 1798082175);\n'


def profile(path, *, synced=True, certificates=True, build=BUILD, content=b"certs"):
    (path / state.STATE).mkdir(parents=True)
    (path / state.STATE / state.CERTIFICATES).write_bytes(
        content + (state.IMPORTED if certificates else b""))
    (path / state.STATE / "crlite.filter").write_bytes(b"filter")
    (path / state.IDB / (state.DATABASE + ".files")).mkdir(parents=True)
    (path / state.IDB / (state.DATABASE + ".sqlite")).write_bytes(b"records")
    (path / state.IDB / "1657114595AmcateirvtiSty.sqlite").write_bytes(b"other")
    (path / "cookies.sqlite").write_bytes(b"private")
    (path / "prefs.js").write_text('user_pref("a", 1);\n' + (LAST_CHECK if synced else ""))
    (path / "compatibility.ini").write_text(
        "[Compatibility]\nLastVersion=159.0_%d/%d\n" % (build, build))
    return path


def fresh(path):
    path.mkdir()
    return path


def files(path):
    return {str(p.relative_to(path)) for p in path.rglob("*") if p.is_file()}


def test_a_synced_profile_seeds_the_next_with_certificate_data_only(tmp_path):
    assert state.save(tmp_path, profile(tmp_path / "old"))
    new = fresh(tmp_path / "new")
    assert not state.imported(new)
    assert state.seed(tmp_path, new, BUILD)
    assert state.imported(new)
    assert files(new) == {"security_state/data.safe.bin", "security_state/crlite.filter",
                          "%s/%s.sqlite" % (state.IDB, state.DATABASE)}


@pytest.mark.parametrize("missing", [{"synced": False}, {"certificates": False}])
def test_a_profile_that_did_not_finish_syncing_is_not_saved(tmp_path, missing):
    assert not state.save(tmp_path, profile(tmp_path / "old", **missing))
    assert not state.saved(tmp_path)
    assert not state.save(tmp_path, fresh(tmp_path / "never-started"))


def test_a_recent_copy_is_kept_and_an_old_one_replaced(tmp_path):
    hour = 3600 * 10**9
    now = time.time_ns()
    old = profile(tmp_path / "old")
    assert state.save(tmp_path, old, now_ns=now)
    assert not state.save(tmp_path, old, now_ns=now + 5 * hour)
    for step in (7, 14, 21):
        assert state.save(tmp_path, old, now_ns=now + step * hour)
    assert len(state._generations(tmp_path / state.STORE)) == 2
    assert state.save(tmp_path, profile(tmp_path / "upgraded", build=BUILD + 1),
                      now_ns=now + 21 * hour + 1)


def test_an_older_engine_never_opens_a_newer_engines_copy(tmp_path):
    now = time.time_ns()
    assert state.save(tmp_path, profile(tmp_path / "a", content=b"older"), now_ns=now)
    assert state.save(tmp_path, profile(tmp_path / "b", build=BUILD + 1), now_ns=now + 1)
    new = fresh(tmp_path / "new")
    assert state.seed(tmp_path, new, BUILD)
    assert (new / state.STATE / state.CERTIFICATES).read_bytes().startswith(b"older")
    assert not state.seed(tmp_path, fresh(tmp_path / "ancient"), BUILD - 1)


def test_a_link_in_a_profile_is_refused_and_leaves_nothing(tmp_path):
    old = profile(tmp_path / "old")
    (old / state.STATE / "stolen").symlink_to(old / "cookies.sqlite")
    with pytest.raises(OSError):
        state.save(tmp_path, old)
    assert not state.saved(tmp_path)
    assert not list((tmp_path / state.STORE).iterdir())


def test_a_copy_that_fails_halfway_leaves_the_profile_empty(tmp_path):
    assert state.save(tmp_path, profile(tmp_path / "old"))
    [(_, _, copy)] = state._generations(tmp_path / state.STORE)
    (copy / state.IDB / (state.DATABASE + ".sqlite")).unlink()
    new = fresh(tmp_path / "new")
    with pytest.raises(OSError):
        state.seed(tmp_path, new, BUILD)
    assert not list(new.iterdir())


def test_the_engine_build_is_read_from_the_install(tmp_path):
    (tmp_path / "application.ini").write_text("[App]\nVersion=159.0\nBuildID=%d\n" % BUILD)
    assert state.engine_build(tmp_path / "firefox") == BUILD


async def test_one_owners_synced_browser_seeds_another_owners_new_one(owners, monkeypatch, tmp_path):
    monkeypatch.setattr(state, "engine_build", lambda _: BUILD)
    monkeypatch.setattr("invisible_playwright._engine.resolve_executable", lambda _: "firefox")
    success(await call("A", "browser_open"))
    first = owners.entries["A"].work.profiles["main"]
    assert not state.imported(first)
    profile(first)
    success(await call("A", "browser_close"))
    assert not first.exists()
    success(await call("B", "browser_open"))
    second = owners.entries["B"].work.profiles["main"]
    assert state.imported(second)
    assert not (second / "cookies.sqlite").exists()
    # Server cleanup at startup removes instances, never the saved copy.
    owners.instances.sweep([tmp_path])
    assert state.saved(tmp_path)


async def test_an_unusable_copy_never_stops_a_browser_opening(owners, monkeypatch, tmp_path):
    assert state.save(tmp_path, profile(tmp_path / "old"))
    def broken(_):
        raise OSError("no application.ini")
    monkeypatch.setattr(state, "engine_build", broken)
    monkeypatch.setattr("invisible_playwright._engine.resolve_executable", lambda _: "firefox")
    success(await call("A", "browser_open"))


async def test_an_unknown_issuer_before_the_download_says_to_try_again(owners, monkeypatch):
    async def refused(*args, **kwargs):
        raise Error("Page.goto: SEC_ERROR_UNKNOWN_ISSUER")
    monkeypatch.setattr(actions, "navigate", refused)
    success(await call("A", "browser_open"))
    url = {"url": "https://incomplete-chain.example/"}
    early = await call("A", "browser_navigate", url)
    assert early.isError and "navigate again" in text(early)
    profile(owners.entries["A"].work.profiles["main"])
    late = await call("A", "browser_navigate", url)
    assert late.isError and "navigate again" not in text(late)
