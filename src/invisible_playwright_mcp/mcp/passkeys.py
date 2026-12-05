"""A passkey this browser can answer with: Firefox's own virtual authenticator.

2026-12-02: Google Admin's step-up re-authentication offers ONLY "Use your
passkey", with no SMS or password route, and a 1Password passkey cannot be
read or used by any API (the onepassword server's `passkey_status`). Since
fork PR #62 every WebAuthn request here is refused at once, so the step-up was
a dead end.

Firefox ships a software authenticator for its own WebDriver tests:
`nsIWebAuthnService.addVirtualAuthenticator`, `addCredential` and
`getCredentials` (dom/webauthn/authrs_bridge, `TestTokenManager`). A request
reaches it only while `security.webauth.webauthn_enable_softtoken` is true and
`..._usbtoken` is false, and with no authenticator added it refuses at once,
exactly as PR #62's prefs do. Credentials are ES256 (P-256) keys, exported as
base64url PKCS#8, so one made by a site's `create()` can be read back, stored
outside the browser, and added to a later, fresh profile.

That service is reachable only from privileged (chrome) JavaScript, and
Juggler has no WebAuthn domain. Firefox's AUTOCONFIG is the one way to run
chrome JavaScript without rebuilding the engine: a `defaults/pref/*.js` naming
a `.cfg` file in the install directory, with `general.config.sandbox_enabled`
false. Measured on the deployed firefox-55 (Firefox 159) build, 2026-12-01: the
script ran and `addVirtualAuthenticator` answered an id.

So the engine is never edited in place. `prepare_engine` builds a hard-linked
copy of the sealed install (same files, same inodes, same seal identity) with
the two autoconfig files added, and the browser launches from that. The script
does nothing unless the profile names a channel directory in
`stealthfox.passkeys.dir`; there it answers JSON commands the MCP writes as
files (`Channel`). Until `enable`, the soft token stays off, so a page sees
exactly what PR #62 gave it: every request refused, and
`isUserVerifyingPlatformAuthenticatorAvailable()` false.

What it cannot do: answer a prompt the browser chrome raises. A discoverable
`get()` that matches two credentials for one RP shows an account chooser that
blocks until something picks, so `import` keeps ONE credential per RP.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TOOL = "browser_passkey"
#: The profile pref naming this browser's channel directory.
DIR_PREF = "stealthfox.passkeys.dir"
#: Set to "0" to launch from the sealed install, with no passkey support.
ENABLE_ENV = "STEALTHFOX_PASSKEYS"
#: Where the hard-linked engines live (default: beside the engine cache).
ENGINE_ROOT_ENV = "STEALTHFOX_PASSKEY_ENGINE_ROOT"
CFG_NAME = "stealthfox-passkeys.cfg"
PREF_FILE = "stealthfox-passkeys.js"
#: Sign counts start from this epoch's seconds, so every import counts higher
#: than any assertion an earlier import could have made (a falling counter is
#: what a relying party reads as a cloned authenticator) and nothing has to be
#: written back after a sign-in.
SIGN_COUNT_EPOCH = 1735689600  # 2025-01-01T00:00:00Z
DISABLED = "passkeys are not available in this browser: it was launched without the virtual authenticator engine"
DELEGATED_ONLY = "refused: import and export carry a private key and are only for a trusted credential filler (a delegated call)."
ACTIONS = ("status", "enable", "remove", "import", "export")
MAX_RESULT_BYTES = 64 * 1024
_B64URL = re.compile(r"^[A-Za-z0-9_-]+$")
_RP_ID = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")

# The autoconfig script. Its FIRST LINE IS IGNORED by Firefox (a comment by
# convention). It runs before the profile's prefs are read, so all work waits
# for `final-ui-startup`, by which time `stealthfox.passkeys.dir` is known.
# Every result is written to a temporary name and renamed, so the MCP never
# reads half a file; every file is created 0600 inside a 0700 directory.
CFG_SOURCE = r"""// invisible_playwright_mcp: Firefox virtual authenticator bridge (passkeys.py)
(function () {
  const Cc = Components.classes, Ci = Components.interfaces;
  const prefs = Cc["@mozilla.org/preferences-service;1"].getService(Ci.nsIPrefBranch);
  const DIR_PREF = "stealthfox.passkeys.dir";
  const SOFT = "security.webauth.webauthn_enable_softtoken";
  const USB = "security.webauth.webauthn_enable_usbtoken";
  const ATTEST = "security.webauthn.always_allow_direct_attestation";
  let authenticator = null;
  let timer = null;

  function service() {
    return Cc["@mozilla.org/webauthn/service;1"].getService(Ci.nsIWebAuthnService);
  }
  function file(dir, name) {
    const f = Cc["@mozilla.org/file/local;1"].createInstance(Ci.nsIFile);
    f.initWithPath(dir);
    if (name) f.append(name);
    return f;
  }
  function readText(f) {
    const fis = Cc["@mozilla.org/network/file-input-stream;1"].createInstance(Ci.nsIFileInputStream);
    fis.init(f, 0x01, 0, 0);
    const cis = Cc["@mozilla.org/intl/converter-input-stream;1"].createInstance(Ci.nsIConverterInputStream);
    cis.init(fis, "UTF-8", 0, 0);
    let out = "";
    const chunk = {};
    while (cis.readString(65536, chunk) > 0) out += chunk.value;
    cis.close();
    return out;
  }
  function writeText(dir, name, text) {
    const tmp = file(dir, name + ".tmp");
    const fos = Cc["@mozilla.org/network/file-output-stream;1"].createInstance(Ci.nsIFileOutputStream);
    fos.init(tmp, 0x02 | 0x08 | 0x20, 0o600, 0);
    const cos = Cc["@mozilla.org/intl/converter-output-stream;1"].createInstance(Ci.nsIConverterOutputStream);
    cos.init(fos, "UTF-8");
    cos.writeString(text);
    cos.close();
    tmp.moveTo(null, name);
  }
  function credentials() {
    if (authenticator === null) return [];
    return service().getCredentials(authenticator).map(c => ({
      credential_id: c.credentialId, rp_id: c.rpId, private_key: c.privateKey,
      user_handle: c.userHandle, sign_count: c.signCount, resident: c.isResidentCredential,
    }));
  }
  function enable() {
    if (authenticator !== null) return;
    prefs.setBoolPref(USB, false);
    prefs.setBoolPref(ATTEST, true);
    prefs.setBoolPref(SOFT, true);
    // ctap2, built-in ("internal") transport, discoverable keys, user
    // verification; the person is always present and always verified.
    authenticator = service().addVirtualAuthenticator("ctap2", "internal", true, true, true, true);
  }
  function run(cmd) {
    switch (cmd.op) {
      case "status":
        return {enabled: authenticator !== null, credentials: credentials()};
      case "enable":
        enable();
        return {enabled: true, credentials: credentials()};
      case "add":
        enable();
        service().addCredential(authenticator, cmd.credential_id, true, cmd.rp_id,
                                cmd.private_key, cmd.user_handle || "", cmd.sign_count >>> 0);
        return {enabled: true, credentials: credentials()};
      case "remove":
        if (authenticator !== null) service().removeCredential(authenticator, cmd.credential_id);
        return {enabled: authenticator !== null, credentials: credentials()};
      default:
        throw new Error("unknown op " + cmd.op);
    }
  }
  // screenshot.py: the page drawn at a scale the browser was not opened with.
  // drawSnapshot paints in the parent from the page's own display list; the
  // page's devicePixelRatio, layout and media queries never change, and the
  // page is told nothing. The tab is found by its URL: one match, or the one
  // selected among several; anything else is refused, never guessed.
  function browserFor(url) {
    const wm = Cc["@mozilla.org/appshell/window-mediator;1"].getService(Ci.nsIWindowMediator);
    const found = [], selected = [];
    const windows = wm.getEnumerator("navigator:browser");
    while (windows.hasMoreElements()) {
      const win = windows.getNext();
      if (!win.gBrowser) continue;
      for (const b of win.gBrowser.browsers) {
        if (b.currentURI && b.currentURI.spec === url) {
          found.push([win, b]);
          if (b === win.gBrowser.selectedBrowser) selected.push([win, b]);
        }
      }
    }
    if (found.length === 1) return found[0];
    if (selected.length === 1) return selected[0];
    throw new Error(found.length ? found.length + " tabs show the page and none of them uniquely is selected"
                                 : "no tab shows the page");
  }
  async function snapshot(dir, id, cmd) {
    const [win, browser] = browserFor(cmd.url);
    const wg = browser.browsingContext && browser.browsingContext.currentWindowGlobal;
    if (!wg) throw new Error("the page has no window to draw");
    const r = cmd.rect;
    const rect = r ? new win.DOMRect(r.x, r.y, r.width, r.height) : null;
    const bitmap = await wg.drawSnapshot(rect, cmd.scale, "rgb(255,255,255)");
    try {
      const canvas = win.document.createElementNS("http://www.w3.org/1999/xhtml", "canvas");
      canvas.width = bitmap.width;
      canvas.height = bitmap.height;
      canvas.getContext("2d").drawImage(bitmap, 0, 0);
      const data = canvas.toDataURL("image/png");
      const name = id + ".png.b64";
      writeText(dir, name, data.slice(data.indexOf(",") + 1));
      return {width: bitmap.width, height: bitmap.height, file: name};
    } finally {
      bitmap.close();
    }
  }
  function poll(dir) {
    let entries;
    try { entries = file(dir).directoryEntries; } catch (e) { return; }
    const names = [];
    while (entries.hasMoreElements()) {
      const f = entries.nextFile;
      if (/^[0-9]{1,12}\.cmd$/.test(f.leafName)) names.push(f.leafName);
    }
    names.sort();
    const failed = e => ({ok: false, error: String(e && e.message || e).slice(0, 300)});
    for (const name of names) {
      const id = name.slice(0, -4);
      const f = file(dir, name);
      let cmd = null, reply;
      try {
        cmd = JSON.parse(readText(f));
      } catch (e) {
        reply = failed(e);
      }
      // Removed before any answer, so a command still being drawn is not
      // picked up again by the next tick.
      try { f.remove(false); } catch (e) {}
      if (cmd && cmd.op === "snapshot") {
        snapshot(dir, id, cmd).then(result => ({ok: true, result}), failed).then(r => {
          try { writeText(dir, id + ".res", JSON.stringify(r)); } catch (e) {}
        });
        continue;
      }
      if (cmd) {
        try {
          reply = {ok: true, result: run(cmd)};
        } catch (e) {
          reply = failed(e);
        }
      }
      try { writeText(dir, id + ".res", JSON.stringify(reply)); } catch (e) {}
    }
  }
  function start() {
    let dir = "";
    try { dir = prefs.getStringPref(DIR_PREF, ""); } catch (e) {}
    if (!dir) return;
    timer = Cc["@mozilla.org/timer;1"].createInstance(Ci.nsITimer);
    timer.initWithCallback({notify: () => poll(dir)}, 100, Ci.nsITimer.TYPE_REPEATING_SLACK);
    try { writeText(dir, "ready", "1"); } catch (e) {}
  }
  const obs = Cc["@mozilla.org/observer-service;1"].getService(Ci.nsIObserverService);
  obs.addObserver({observe: function () {
    obs.removeObserver(this, "final-ui-startup");
    start();
  }}, "final-ui-startup");
})();
"""

PREF_SOURCE = (
    "// invisible_playwright_mcp passkeys.py: run the virtual authenticator bridge.\n"
    f'pref("general.config.filename", "{CFG_NAME}");\n'
    'pref("general.config.obscure_value", 0);\n'
    'pref("general.config.sandbox_enabled", false);\n'
)


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return env.get(ENABLE_ENV, "1").strip() != "0"


def _digest() -> str:
    return hashlib.sha256((CFG_SOURCE + PREF_SOURCE).encode()).hexdigest()[:12]


def _engine_root(executable: Path, env=None) -> Path:
    env = os.environ if env is None else env
    configured = env.get(ENGINE_ROOT_ENV, "").strip()
    if configured:
        return Path(configured)
    return executable.parent.parent / "passkey-engines"


def prepare_engine(executable: str | os.PathLike, env=None) -> Path:
    """Return the executable of a hard-linked copy of `executable`'s install
    directory carrying the autoconfig bridge, building it once.

    Hard links, not a copy: the install is about 300 MB and the files are never
    written by the browser. `lock` and `updates` are not linked, so the copy
    shares nothing the browser writes. Older copies of the same engine root
    are removed. Raises OSError when the copy cannot be made."""
    executable = Path(os.path.realpath(executable))
    install = executable.parent
    root = _engine_root(executable, env)
    target = root / f"{install.name}-{_digest()}"
    built = target / executable.name
    if (target / ".complete").is_file():
        # Its mtime is when it was last launched from; _prune reads that.
        os.utime(target)
        return built
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".build-", dir=root))
    try:
        for dirpath, dirnames, filenames in os.walk(install):
            rel = Path(dirpath).relative_to(install)
            if rel == Path("."):
                dirnames[:] = [d for d in dirnames if d != "updates"]
            (staging / rel).mkdir(parents=True, exist_ok=True)
            for name in filenames:
                if rel == Path(".") and name == "lock":
                    continue
                src, dst = Path(dirpath) / name, staging / rel / name
                if os.path.islink(src):
                    os.symlink(os.readlink(src), dst)
                    continue
                try:
                    os.link(src, dst)
                except OSError:
                    shutil.copy2(src, dst)
        pref_dir = staging / "defaults" / "pref"
        pref_dir.mkdir(parents=True, exist_ok=True)
        (pref_dir / PREF_FILE).write_text(PREF_SOURCE)
        (staging / CFG_NAME).write_text(CFG_SOURCE)
        (staging / ".complete").write_text(str(install) + "\n")
        try:
            os.rename(staging, target)
        except OSError:
            if not (target / ".complete").is_file():
                raise
            shutil.rmtree(staging, ignore_errors=True)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    _prune(root, keep=target)
    return built


#: A superseded copy is removed only once this old, so a browser still running
#: from it (an engine upgrade mid-session) keeps its files.
PRUNE_AFTER_SECONDS = 7 * 24 * 3600


def _prune(root: Path, keep: Path) -> None:
    cutoff = time.time() - PRUNE_AFTER_SECONDS
    for old in root.iterdir():
        try:
            if old == keep or not old.is_dir() or old.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        shutil.rmtree(old, ignore_errors=True)


class ChannelError(RuntimeError):
    pass


class Channel:
    """The MCP's end of one browser's command directory."""

    def __init__(self, directory: str) -> None:
        self.directory = directory
        self._next = 0
        self._lock = asyncio.Lock()

    @classmethod
    def create(cls, parent: str | None = None) -> "Channel":
        return cls(tempfile.mkdtemp(prefix="invisible-passkeys-", dir=parent))

    def prefs(self) -> dict:
        return {DIR_PREF: os.path.abspath(self.directory)}

    def ready(self) -> bool:
        return os.path.exists(os.path.join(self.directory, "ready"))

    async def call(self, op: str, timeout: float = 10.0, **args: Any) -> dict:
        async with self._lock:
            self._next += 1
            name = "%012d" % self._next
            cmd = os.path.join(self.directory, name + ".cmd")
            res = os.path.join(self.directory, name + ".res")
            body = json.dumps({"op": op, **args})
            fd = os.open(cmd + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, body.encode())
            finally:
                os.close(fd)
            os.rename(cmd + ".tmp", cmd)
            deadline = time.monotonic() + timeout
            while not os.path.exists(res):
                if time.monotonic() > deadline:
                    for leftover in (cmd,):
                        try:
                            os.unlink(leftover)
                        except FileNotFoundError:
                            pass
                    raise ChannelError(
                        "the browser did not answer the %s command" % op
                        + ("" if self.ready() else "; its autoconfig bridge never started"))
                await asyncio.sleep(0.05)
            try:
                with open(res, encoding="utf-8") as fh:
                    reply = json.load(fh)
            finally:
                os.unlink(res)
            if not reply.get("ok"):
                raise ChannelError("the browser refused the %s command: %s" % (op, reply.get("error", "?")))
            return reply["result"]

    def close(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)


def _sha(value: str) -> str:
    """First 12 hex of SHA-256 over the DECODED bytes of a base64url value,
    the basis the onepassword server's fill verifies against."""
    if not value:
        return ""
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    return hashlib.sha256(raw).hexdigest()[:12]


def summary(result: dict) -> dict:
    """Status without a private key, a credential id or a user handle."""
    return {
        "enabled": bool(result.get("enabled")),
        "credentials": [{
            "rp_id": c.get("rp_id", ""),
            "credential_id_sha256": _sha(c.get("credential_id", "")),
            "user_handle_sha256": _sha(c.get("user_handle", "")),
            "sign_count": c.get("sign_count", 0),
            "resident": bool(c.get("resident")),
        } for c in result.get("credentials", [])],
    }


def check_rp_id(rp_id: Any) -> str:
    if not isinstance(rp_id, str) or not _RP_ID.match(rp_id):
        raise ValueError("refused: rp_id must be a lower-case host name such as google.com, with no scheme, port or path.")
    return rp_id


def _b64url(name: str, value: Any, *, required: bool = True) -> str:
    if value in (None, "") and not required:
        return ""
    if not isinstance(value, str) or not _B64URL.match(value) or len(value) > 8192:
        raise ValueError(f"refused: credential.{name} must be unpadded base64url.")
    try:
        base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except Exception:
        raise ValueError(f"refused: credential.{name} must be unpadded base64url.") from None
    return value


def check_credential(credential: Any) -> dict:
    if not isinstance(credential, dict):
        raise ValueError("refused: import needs credential = {credential_id, rp_id, private_key, user_handle}.")
    extra = set(credential) - {"credential_id", "rp_id", "private_key", "user_handle"}
    if extra:
        raise ValueError("refused: credential carries unknown keys: %s." % ", ".join(sorted(extra)))
    return {
        "credential_id": _b64url("credential_id", credential.get("credential_id")),
        "rp_id": check_rp_id(credential.get("rp_id")),
        "private_key": _b64url("private_key", credential.get("private_key")),
        "user_handle": _b64url("user_handle", credential.get("user_handle"), required=False),
    }


def sign_count(now: float | None = None) -> int:
    return max(1, int(now if now is not None else time.time()) - SIGN_COUNT_EPOCH) & 0xFFFFFFFF


async def act(channel: Channel | None, action: str, *, rp_id: Any = None,
              credential: Any = None, delegated: bool = False) -> dict:
    """Run one browser_passkey action and return its JSON-able result."""
    if action not in ACTIONS:
        raise ValueError("refused: action must be one of %s." % ", ".join(ACTIONS))
    if action in ("import", "export") and not delegated:
        raise ValueError(DELEGATED_ONLY)
    if channel is None:
        raise ValueError(DISABLED)
    if action == "status":
        return summary(await channel.call("status"))
    if action == "enable":
        return summary(await channel.call("enable"))
    if action == "remove":
        rp = check_rp_id(rp_id)
        state = await channel.call("status")
        for c in state.get("credentials", []):
            if c.get("rp_id") == rp:
                state = await channel.call("remove", credential_id=c["credential_id"])
        return summary(state)
    if action == "import":
        cred = check_credential(credential)
        if rp_id is not None and check_rp_id(rp_id) != cred["rp_id"]:
            raise ValueError("refused: rp_id and credential.rp_id differ.")
        state = await channel.call("enable")
        for c in state.get("credentials", []):
            # One credential per RP: two would raise Firefox's account chooser,
            # browser chrome that blocks get() until something picks.
            if c.get("rp_id") == cred["rp_id"]:
                await channel.call("remove", credential_id=c["credential_id"])
        return summary(await channel.call("add", sign_count=sign_count(), **cred))
    # export
    rp = check_rp_id(rp_id)
    state = await channel.call("status")
    creds = [{k: c.get(k) for k in ("credential_id", "rp_id", "private_key",
                                    "user_handle", "sign_count", "resident")}
             for c in state.get("credentials", []) if c.get("rp_id") == rp]
    return {"rp_id": rp, "credentials": creds,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
