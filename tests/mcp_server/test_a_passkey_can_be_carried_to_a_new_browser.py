"""A passkey made in one browser signs in from another (fork-only).

2026-12-02: Google Admin's step-up re-authentication offers only "Use your
passkey". passkeys.py gives each browser Firefox's own virtual authenticator,
off until `enable`; a credential a site creates there is exported (delegated
calls only) and imported into a later, fresh browser.

The e2e test below is the whole life of one: refused before enable (as PR #62
made every request), created after it, exported, the browser closed, imported
into a new browser and used for both an allow-listed and a discoverable get().
"""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import sys
import threading

import pytest

from invisible_playwright_mcp.mcp import actions, passkeys, server
from invisible_playwright_mcp.mcp.session import StealthSession
from invisible_playwright_mcp.mcp.work import Work


# --- unit ------------------------------------------------------------------


class FakeChannel:
    def __init__(self):
        self.enabled = False
        self.creds = []
        self.calls = []

    async def call(self, op, timeout=10.0, **args):
        self.calls.append((op, args))
        if op in ("enable", "add"):
            self.enabled = True
        if op == "add":
            self.creds.append({**args, "resident": True})
        if op == "remove":
            self.creds = [c for c in self.creds if c["credential_id"] != args["credential_id"]]
        return {"enabled": self.enabled, "credentials": [dict(c) for c in self.creds]}


CRED = {"credential_id": "Y3JlZA", "rp_id": "example.com", "private_key": "a2V5", "user_handle": "dXNlcg"}


async def test_import_and_export_are_refused_unless_delegated():
    channel = FakeChannel()
    for action in ("import", "export"):
        with pytest.raises(ValueError, match="delegated"):
            await passkeys.act(channel, action, rp_id="example.com", credential=CRED)
    assert channel.calls == []


async def test_status_never_carries_a_key_or_an_id():
    channel = FakeChannel()
    await passkeys.act(channel, "import", credential=CRED, delegated=True)
    text = json.dumps(await passkeys.act(channel, "status"))
    for secret in CRED.values():
        if secret != "example.com":
            assert secret not in text
    assert '"rp_id": "example.com"' in text


async def test_hashes_are_over_the_decoded_bytes():
    import base64, hashlib
    channel = FakeChannel()
    status = await passkeys.act(channel, "import", credential=CRED, delegated=True)
    [c] = status["credentials"]
    assert c["credential_id_sha256"] == hashlib.sha256(base64.urlsafe_b64decode("Y3JlZA==")).hexdigest()[:12]
    assert c["user_handle_sha256"] == hashlib.sha256(b"user").hexdigest()[:12]


async def test_import_keeps_one_credential_per_rp():
    channel = FakeChannel()
    await passkeys.act(channel, "import", credential=CRED, delegated=True)
    await passkeys.act(channel, "import", credential={**CRED, "credential_id": "b3RoZXI"}, delegated=True)
    assert [c["credential_id"] for c in channel.creds] == ["b3RoZXI"]


async def test_export_reads_only_the_named_rp():
    channel = FakeChannel()
    await passkeys.act(channel, "import", credential=CRED, delegated=True)
    await passkeys.act(channel, "import", credential={**CRED, "rp_id": "other.org"}, delegated=True)
    out = await passkeys.act(channel, "export", rp_id="example.com", delegated=True)
    assert [c["rp_id"] for c in out["credentials"]] == ["example.com"]
    assert out["credentials"][0]["private_key"] == "a2V5"


@pytest.mark.parametrize("bad", [
    {**CRED, "private_key": "a2V5=="},          # padded
    {**CRED, "rp_id": "https://example.com"},   # a URL, not an RP ID
    {**CRED, "rp_id": "Example.com"},
    {**CRED, "extra": "x"},
    "not a dict",
])
async def test_a_malformed_credential_is_refused(bad):
    channel = FakeChannel()
    with pytest.raises(ValueError, match="refused"):
        await passkeys.act(channel, "import", credential=bad, delegated=True)
    assert all(op != "add" for op, _ in channel.calls)


async def test_a_browser_without_the_bridge_says_so():
    with pytest.raises(ValueError, match="not available"):
        await passkeys.act(None, "status")


def test_sign_count_rises_with_time():
    assert passkeys.sign_count(passkeys.SIGN_COUNT_EPOCH + 100) == 100
    assert passkeys.sign_count(passkeys.SIGN_COUNT_EPOCH + 101) > passkeys.sign_count(passkeys.SIGN_COUNT_EPOCH + 100)


def test_the_engine_copy_is_hard_linked_and_carries_the_bridge(tmp_path):
    install = tmp_path / "cache" / "firefox-1_1.0_1"
    (install / "defaults" / "pref").mkdir(parents=True)
    (install / "firefox").write_text("binary")
    (install / "lock").write_text("held")
    (install / "updates").mkdir()
    built = passkeys.prepare_engine(install / "firefox")
    assert built.parent.parent == tmp_path / "cache" / "passkey-engines"
    assert os.stat(built).st_ino == os.stat(install / "firefox").st_ino
    assert not (built.parent / "lock").exists()
    assert not (built.parent / "updates").exists()
    assert "sandbox_enabled\", false" in (built.parent / "defaults/pref" / passkeys.PREF_FILE).read_text()
    assert (built.parent / passkeys.CFG_NAME).read_text() == passkeys.CFG_SOURCE
    # The sealed install itself is untouched.
    assert sorted(p.name for p in (install / "defaults" / "pref").iterdir()) == []
    assert passkeys.prepare_engine(install / "firefox") == built


async def test_the_channel_times_out_and_says_the_bridge_never_started(tmp_path):
    channel = passkeys.Channel.create(str(tmp_path))
    with pytest.raises(passkeys.ChannelError, match="never started"):
        await channel.call("status", timeout=0.2)
    assert os.listdir(channel.directory) == []
    channel.close()


# --- e2e -------------------------------------------------------------------


PAGE = b"""<!doctype html><title>Passkey</title><h1>Sign in</h1>"""

CEREMONY = """async ([kind, allow]) => {
  const challenge = crypto.getRandomValues(new Uint8Array(32));
  const b64 = buf => btoa(String.fromCharCode(...new Uint8Array(buf)))
      .replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, '');
  const unb64 = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
  const race = p => Promise.race([p, new Promise((_, r) => setTimeout(() => r(new Error('pending')), 8000))]);
  try {
    if (kind === 'uvpaa') return String(await PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable());
    if (kind === 'create') {
      const c = await race(navigator.credentials.create({publicKey: {
        challenge, rp: {id: 'localhost', name: 'test'},
        user: {id: new TextEncoder().encode('user-1'), name: 'u@example.com', displayName: 'U'},
        pubKeyCredParams: [{type: 'public-key', alg: -7}],
        authenticatorSelection: {residentKey: 'required', userVerification: 'required'}}}));
      return 'created:' + b64(c.rawId);
    }
    const opts = {challenge, rpId: 'localhost', userVerification: 'required'};
    if (allow) opts.allowCredentials = [{type: 'public-key', id: unb64(allow)}];
    const a = await race(navigator.credentials.get({publicKey: opts}));
    return 'signed:' + b64(a.rawId) + ':' + b64(a.response.userHandle || new ArrayBuffer(0));
  } catch (e) { return e.name === 'Error' ? e.message : e.name; }
}"""


@pytest.fixture
def passkey_site():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

        def log_message(self, *_args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://localhost:%d/" % httpd.server_port
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


async def _open(work, monkeypatch):
    options = {"headless": True}
    if os.environ.get("STEALTHFOX_BINARY"):
        options["binary_path"] = os.environ["STEALTHFOX_BINARY"]
    session = StealthSession(**options)
    await session.start()
    work._open["main"] = session
    return session


@pytest.mark.e2e
@pytest.mark.skipif(sys.platform not in ("linux", "win32"),
                    reason="the engine supports Linux and Windows, not darwin")
async def test_a_passkey_created_in_one_browser_signs_in_from_another(
        passkey_site, tmp_path, monkeypatch):
    monkeypatch.setenv(actions.DOWNLOAD_DIRS_ENV, str(tmp_path))
    monkeypatch.setenv(passkeys.ENGINE_ROOT_ENV, str(tmp_path / "engines"))
    work = Work("passkey-e2e")
    monkeypatch.setattr(server, "owners", None)
    monkeypatch.setattr(server, "work", work)

    async def ceremony(session, kind, allow=None):
        return await session.page().evaluate(CEREMONY, [kind, allow])

    first = await _open(work, monkeypatch)
    try:
        async with asyncio.timeout(180):
            assert first.passkeys is not None, "launched without the bridge"
            await server.browser_navigate(passkey_site)
            # Before enable: exactly PR #62's browser.
            assert await ceremony(first, "uvpaa") == "false"
            assert await ceremony(first, "get") == "NotAllowedError"
            status = json.loads(await server.browser_passkey("enable"))
            assert status == {"enabled": True, "credentials": []}
            assert await ceremony(first, "uvpaa") == "true"
            created = await ceremony(first, "create")
            assert created.startswith("created:"), created
            credential_id = created.split(":", 1)[1]
            status = json.loads(await server.browser_passkey("status"))
            assert [c["rp_id"] for c in status["credentials"]] == ["localhost"]
            assert credential_id not in json.dumps(status)
            # A direct call cannot read the key.
            with pytest.raises(ValueError, match="delegated"):
                await server.browser_passkey("export", rp_id="localhost")
            exported = await passkeys.act(first.passkeys, "export", rp_id="localhost", delegated=True)
            [cred] = exported["credentials"]
            assert cred["credential_id"] == credential_id
    finally:
        await first.close()
    assert first.passkeys is None

    second = await _open(work, monkeypatch)
    try:
        async with asyncio.timeout(180):
            await server.browser_navigate(passkey_site)
            assert await ceremony(second, "get") == "NotAllowedError"
            await passkeys.act(second.passkeys, "import", delegated=True, credential={
                k: cred[k] for k in ("credential_id", "rp_id", "private_key", "user_handle")})
            signed = await ceremony(second, "get", credential_id)
            assert signed.startswith("signed:" + credential_id + ":"), signed
            # Discoverable: no allow list, the authenticator offers the one it holds.
            discovered = await ceremony(second, "get")
            assert discovered.startswith("signed:" + credential_id + ":"), discovered
            assert discovered.split(":")[2] == cred["user_handle"]
            status = json.loads(await server.browser_passkey("status"))
            assert status["credentials"][0]["sign_count"] > 2
            json.loads(await server.browser_passkey("remove", rp_id="localhost"))
            assert await ceremony(second, "get", credential_id) == "NotAllowedError"
    finally:
        await second.close()
