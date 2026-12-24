"""Start an ephemeral profile with Firefox's own certificate data.

⛔ A NEW PROFILE CANNOT OPEN A SITE THAT OMITS ITS INTERMEDIATE. Many servers
send only their leaf certificate. Firefox completes the chain from Mozilla's
preloaded intermediates, which it downloads through Remote Settings on a timer
about two minutes after launch, and never from the certificate's AIA url. A
person's profile downloads the list once and keeps it. An owner's profile is
new at every browser_open, so for its first two minutes such a site fails with
SEC_ERROR_UNKNOWN_ISSUER (employer.oag.texas.gov, 2026-12-24) and then loads.

So when a browser that finished that download closes, the two places Firefox
keeps the result are saved, and the next new profile starts from them:

- `security_state/`: the intermediates, OneCRL and the CRLite filters
- the `remote-settings` IndexedDB: which records those came from, so the next
  poll applies Mozilla's additions AND removals to them as it would in any
  profile that is a day old, instead of starting over

Nothing here relaxes validation. An intermediate is not a trust anchor: a chain
still has to end at a root Firefox ships, and revocation data comes along.
Neither place holds anything about the sites a browser visited.
"""
from __future__ import annotations

import configparser
import os
import re
import shutil
import stat
import tempfile
import time
from pathlib import Path

#: Beside the owner instances in the profile temp root. The prefix is NOT one
#: that `Instances.sweep` removes: this has to outlive every browser.
STORE = "stealthfox-security-state"
#: A saved copy older than this is replaced by the next browser that synced.
REFRESH_SECONDS = 6 * 3600
STATE = "security_state"
CERTIFICATES = "data.safe.bin"
IDB = Path("storage/permanent/chrome/idb")
#: Quota Manager's file name for the chrome database "remote-settings": the
#: name's hash, then its letters interleaved from both ends.
DATABASE = "3870112724rsegmnoittet-es"
#: cert_storage writes this key in the transaction that stores the
#: intermediates, and nothing else does (DATA_TYPE_CERTIFICATE is 3).
IMPORTED = b"datatype\x03"
#: Set when this browser itself synced the collection, so a browser that only
#: ever ran on seeded data is not saved again as if it were fresh.
SYNCED = re.compile(
    rb'^user_pref\("services\.settings\.security-state\.intermediates\.last_check", \d+\);',
    re.MULTILINE)
_GENERATION = re.compile(r"(\d{20})-(\d+)")


def imported(profile: Path) -> bool:
    """Whether this profile holds the preloaded intermediates."""
    try:
        return IMPORTED in (profile / STATE / CERTIFICATES).read_bytes()
    except OSError:
        return False


def engine_build(executable: str | os.PathLike) -> int:
    """The BuildID of the engine a profile is about to be opened with."""
    ini = configparser.ConfigParser(interpolation=None)
    with open(Path(executable).parent / "application.ini", encoding="utf-8") as source:
        ini.read_file(source)
    return int(ini["App"]["BuildID"])


def _profile_build(profile: Path) -> int:
    """The BuildID that last wrote a profile: LastVersion is version_build/platform."""
    ini = configparser.ConfigParser(interpolation=None)
    with open(profile / "compatibility.ini", encoding="utf-8") as source:
        ini.read_file(source)
    return int(ini["Compatibility"]["LastVersion"].split("_", 1)[1].split("/", 1)[0])


def _generations(store: Path) -> list[tuple[int, int, Path]]:
    """Complete saved copies, newest first, as (saved at in ns, build, path)."""
    try:
        names = os.listdir(store)
    except FileNotFoundError:
        return []
    found = [(int(m[1]), int(m[2]), store / name)
             for name in names if (m := _GENERATION.fullmatch(name))]
    return sorted(found, reverse=True)


def _copy(source: Path, target: Path) -> None:
    """Copy a file or tree of regular files. A browser wrote the source, so a
    link in it is refused rather than followed out of the profile."""
    mode = source.lstat().st_mode
    if stat.S_ISDIR(mode):
        target.mkdir(mode=0o700)
        for entry in source.iterdir():
            _copy(entry, target / entry.name)
    elif stat.S_ISREG(mode):
        shutil.copyfile(source, target, follow_symlinks=False)
        target.chmod(0o600)
    else:
        raise OSError("not a regular file: %s" % source)


def _copy_state(source: Path, target: Path) -> None:
    _copy(source / STATE, target / STATE)
    (target / IDB).mkdir(mode=0o700, parents=True, exist_ok=True)
    for suffix in (".sqlite", ".sqlite-wal", ".files"):
        name = DATABASE + suffix
        if suffix == ".sqlite" or (source / IDB / name).exists():
            _copy(source / IDB / name, target / IDB / name)


def saved(root: Path) -> bool:
    return bool(_generations(root / STORE))


def seed(root: Path, profile: Path, build: int) -> bool:
    """Put the newest usable copy into a profile Firefox has not opened yet.

    A copy an engine NEWER than this one wrote is skipped, because Firefox
    does not read a downgraded profile's databases. Raises OSError with the
    profile as it was, which is only ever as good as having no copy."""
    for _, wrote, source in _generations(root / STORE):
        if wrote > build:
            continue
        try:
            _copy_state(source, profile)
        except BaseException:
            shutil.rmtree(profile / STATE, ignore_errors=True)
            shutil.rmtree(profile / IDB.parts[0], ignore_errors=True)
            raise
        return True
    return False


def save(root: Path, profile: Path, *, now_ns: int | None = None) -> bool:
    """Keep a CLOSED browser's certificate data for the next new profile.

    Published by rename, so a reader finds a whole copy or none, and the
    previous copy stays for a reader that already chose it."""
    now_ns = time.time_ns() if now_ns is None else now_ns
    try:
        prefs = (profile / "prefs.js").read_bytes()
        build = _profile_build(profile)
    except (OSError, KeyError, ValueError, IndexError, configparser.Error):
        return False  # it never got as far as a profile
    if not SYNCED.search(prefs) or not imported(profile):
        return False
    store = root / STORE
    newest = next(iter(_generations(store)), None)
    if (newest is not None and newest[1] == build
            and 0 <= now_ns - newest[0] < REFRESH_SECONDS * 10**9):
        return False
    store.mkdir(mode=0o700, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".new-", dir=store))
    try:
        _copy_state(profile, staging)
        staging.rename(store / ("%020d-%d" % (now_ns, build)))
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    for _, _, old in _generations(store)[2:]:
        shutil.rmtree(old, ignore_errors=True)
    for abandoned in store.glob(".new-*"):
        try:
            if now_ns - abandoned.stat().st_mtime_ns > REFRESH_SECONDS * 10**9:
                shutil.rmtree(abandoned, ignore_errors=True)
        except OSError:
            pass
    return True
