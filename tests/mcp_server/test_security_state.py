"""A new profile starts with Firefox's certificate data from an earlier one."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="owner mode requires POSIX")

from invisible_playwright.async_api import Error

from invisible_playwright_mcp.mcp import actions, security_state as state
from test_owners import call, owners as owners, success, text

BUILD = 20261104013450
LAST_CHECK = 'user_pref("services.settings.security-state.intermediates.last_check", 1798082175);\n'


def profile(path, *, synced=True, certificates=20, build=BUILD, content=b"certs"):
    (path / state.STATE).mkdir(parents=True)
    (path / state.STATE / state.CERTIFICATES).write_bytes(
        content + b"".join(state.STORED + bytes([n]) * 32 for n in range(certificates)))
    (path / state.STATE / "crlite.filter").write_bytes(b"filter")
    (path / state.IDB / (state.DATABASE + ".files")).mkdir(parents=True)
    # The tables and key bytes Firefox 159 writes.
    with closing(sqlite3.connect(path / state.IDB / (state.DATABASE + ".sqlite"))) as db, db:
        db.execute("CREATE TABLE object_store (id INTEGER, name TEXT)")
        db.execute("CREATE TABLE object_data (object_store_id INTEGER, key BLOB)")
        db.executemany("INSERT INTO object_store VALUES (?, ?)",
                       [(1, "records"), (3, "collections")])
        db.executemany("INSERT INTO object_data VALUES (?, ?)",
                       [(1, b"\x80" + state.RECORDS + b"\x00\x01%d" % n) for n in range(20)]
                       + [(3, b"\x80" + state.RECORDS), (1, b"\x80main/other\x00")])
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


@pytest.mark.parametrize("missing", [{"synced": False}, {"certificates": 0},
                                     {"certificates": 12}])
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


def test_a_store_somebody_else_could_write_is_not_used(tmp_path):
    assert state.save(tmp_path, profile(tmp_path / "old"))
    store = tmp_path / state.STORE
    store.chmod(0o777)
    new = fresh(tmp_path / "new")
    for use in (lambda: state.seed(tmp_path, new, BUILD),
                lambda: state.save(tmp_path, tmp_path / "old")):
        with pytest.raises(PermissionError):
            use()
    assert not list(new.iterdir())
    store.chmod(0o700)
    store.rename(tmp_path / "elsewhere")
    store.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(PermissionError):
        state.seed(tmp_path, new, BUILD)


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


def test_an_unreadable_copy_gives_way_to_the_one_before(tmp_path):
    now = time.time_ns()
    old = profile(tmp_path / "old")
    assert state.save(tmp_path, old, now_ns=now)
    assert state.save(tmp_path, old, now_ns=now + 7 * 3600 * 10**9)
    newest = state._generations(tmp_path / state.STORE)[0][2]
    (newest / state.IDB / (state.DATABASE + ".sqlite")).unlink()
    new = fresh(tmp_path / "new")
    assert state.seed(tmp_path, new, BUILD)
    assert state.imported(new) == 20
    assert (new / state.IDB / (state.DATABASE + ".sqlite")).is_file()


def test_browsers_closing_together_publish_one_copy(tmp_path):
    old = profile(tmp_path / "old")
    with ThreadPoolExecutor(4) as pool:
        published = list(pool.map(lambda _: state.save(tmp_path, old), range(4)))
    assert sorted(published) == [False, False, False, True]
    assert len(state._generations(tmp_path / state.STORE)) == 1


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


@pytest.mark.parametrize("tool", ["browser_open", "browser_close"])
async def test_a_cancelled_call_waits_for_its_copy(owners, monkeypatch, tool):
    """The copy reads or writes the profile that the cancelled call removes."""
    started, release, seen = threading.Event(), threading.Event(), []

    def slow(*args):
        started.set()
        release.wait(5)
        seen.append(next(p for p in args if p.name.startswith("stealthfox-owner-")).exists())

    if tool == "browser_close":
        success(await call("A", "browser_open"))
        monkeypatch.setattr(state, "save", slow)
    else:
        monkeypatch.setattr(state, "saved", lambda root: True)
        monkeypatch.setattr(state, "engine_build", lambda _: BUILD)
        monkeypatch.setattr("invisible_playwright._engine.resolve_executable", lambda _: "firefox")
        monkeypatch.setattr(state, "seed", slow)
    running = asyncio.ensure_future(call("A", tool))
    await asyncio.to_thread(started.wait, 5)
    running.cancel()
    await asyncio.sleep(0.05)
    assert not running.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert seen == [True]
