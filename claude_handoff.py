#!/usr/bin/env python3
"""Claude Handoff - move Claude desktop app (Code tab) conversations between accounts and PCs.

How the desktop app stores a Code-tab conversation:

  1. The transcript (every message and tool call) is written by Claude Code to
        ~/.claude/projects/<project-folder>/<cliSessionId>.jsonl
     with sub-agent logs and large tool outputs in a folder of the same name.
     This belongs to your OS user, so every Claude account on this PC shares it.

  2. The sidebar entry (title, folder, model, which transcript to resume) is a
     small JSON record kept per account:
        <app data>/claude-code-sessions/<account-id>/<org-id>/local_<id>.json

Claude Handoff can
  * copy sidebar records between accounts on this PC, and
  * export conversations to a zip and import that zip on another PC, rewriting
    folder paths so the conversation opens against the folder you choose there.

It never touches sign-in tokens or credentials. Everything it changes is
journaled, so the last operation can be undone.

Run with no arguments for the GUI, or see --help for the command line.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import faulthandler
import hashlib
import json
import math
import os
import platform
import queue
import re
import shutil
import sys
import threading
import time
import traceback
import uuid
import zipfile
import zlib  # noqa: F401
from dataclasses import dataclass, field
from pathlib import Path

# Everything the program can need later is loaded here, at start. The single-file exe unpacks
# its libraries to a temporary folder; loading them late would fail if that folder is cleaned
# up (by Windows or a clean-up tool) during a long job.
try:
    import ctypes
    from ctypes import wintypes
except (ImportError, ValueError):  # not Windows
    ctypes = wintypes = None

__version__ = "2.6"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
SESSION_ID_RE = re.compile(r"^local_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
CWD_RE = re.compile(rb'"cwd":("(?:[^"\\]|\\.)*")')
TS_RE = re.compile(rb'"timestamp":"(\d{4}-\d\d-\d\dT[0-9:.]+Z)"')
SESSIONS_DIRNAME = "claude-code-sessions"
APP_NAME = "Claude Handoff"
OLD_STATE_DIR = Path.home() / ".claudely"  # the settings folder under this tool's first name, "Claudely"
NEW_STATE_DIR = Path.home() / ".claude-handoff"


def _state_dir() -> Path:
    override = os.environ.get("CLAUDE_HANDOFF_HOME") or os.environ.get("CLAUDELY_HOME")
    if override:
        return Path(override)
    return OLD_STATE_DIR if OLD_STATE_DIR.is_dir() and not NEW_STATE_DIR.exists() else NEW_STATE_DIR


STATE_DIR = _state_dir()

BUNDLE_FORMAT, BUNDLE_VERSION, MANIFEST_NAME = "claudely-export", 1, "claudely-export.json"
MAX_BUNDLE_BYTES = 1024 ** 4  # sanity limit only; files are streamed, so size is bounded by disk space
LONG_PREFIX = "\\\\?\\"


def long_path(path) -> Path:
    """The form of a Windows path that is not limited to 260 characters.

    Transcript folders are named after the whole project path, so files inside them
    regularly pass that limit, and most PCs do not have long paths switched on."""
    s = str(path)
    if sys.platform != "win32" or s.startswith(LONG_PREFIX):
        return Path(s)
    s = os.path.abspath(s)
    if s.startswith("\\\\"):
        return Path(LONG_PREFIX + "UNC" + s[1:])
    return Path(LONG_PREFIX + s)


def plain(path) -> str:
    """A path as people expect to read it."""
    s = str(path)
    if s.startswith(LONG_PREFIX + "UNC\\"):
        return "\\" + s[7:]
    return s[4:] if s.startswith(LONG_PREFIX) else s

# Fields that tie a record to the account it was created in.
REMOTE_CONTROL_KEYS = ("bridgeSessionIds", "remoteControlUserEnabled")
CONNECTOR_KEYS = ("remoteMcpServersConfig", "enabledMcpTools", "connectorKeyHolders")
LINEAGE_KEYS = ("forkedFromSessionId", "spawnedFrom")

POLICIES = {
    "newest": "Keep whichever is newer (recommended)",
    "skip": "Never replace anything already on this PC",
    "replace": "Always replace with the version in the zip",
    "copy": "Keep both: import as a separate copy",
}


# ----------------------------------------------------------------- discovery

def candidate_data_roots() -> list[Path]:
    """Every place the desktop app is known to keep its data folder."""
    home = Path.home()
    out: list[Path] = []
    local, roaming = os.environ.get("LOCALAPPDATA"), os.environ.get("APPDATA")
    if local:
        base = Path(local)
        out += sorted((base / "Claude-Data").glob("*"))                        # current Windows build
        out += sorted(base.glob("Packages/Claude_*/LocalCache/Roaming/Claude"))  # older Store build
        out += [base / "Claude", base / "Claude-3p"]
        out += sorted((base / "Claude-3p").glob("*"))
    if roaming:
        out.append(Path(roaming) / "Claude")                                   # classic installer
    out.append(home / "Library" / "Application Support" / "Claude")            # macOS
    out.append(Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "Claude")  # Linux
    return out


def find_data_roots(extra: list[str] | None = None) -> list[Path]:
    candidates = [Path(p) for p in extra] if extra else candidate_data_roots()
    seen, roots = set(), []
    for p in candidates:
        try:
            if (p / SESSIONS_DIRNAME).is_dir() and p.resolve() not in seen:
                seen.add(p.resolve())
                roots.append(p)
        except OSError:
            pass
    return roots


def default_projects_dir() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / "projects"


def find_projects_dirs(extra: list[str] | None = None) -> list[Path]:
    """Folders holding transcripts. The first one is where imports are written."""
    if extra:
        return [Path(p) for p in extra]
    dirs = [default_projects_dir()]
    fallback = Path.home() / ".claude" / "projects"
    if fallback not in dirs and fallback.is_dir():
        dirs.append(fallback)
    return dirs


def index_transcripts(projects_dirs: list[Path]) -> dict[str, Path]:
    """Map cliSessionId -> transcript file, whatever project folder it sits in."""
    index: dict[str, Path] = {}
    for root in projects_dirs:
        root = long_path(root)
        if root.is_dir():
            for f in root.glob("*/*.jsonl"):
                index.setdefault(f.stem, f)
    return index


def active_org(root: Path) -> str | None:
    """The organization the app last had open. Reads that one id only."""
    try:
        text = (root / "config.json").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    m = re.search(r'"lastActiveOrgUuid"\s*:\s*"([0-9a-fA-F-]{36})"', text)
    return m.group(1).lower() if m else None


# Files the desktop app itself writes into an organization folder once the account really uses it there.
APP_MARKERS = ("account-plugins-sent.json", "waiting-input")


def signed_in_account(root: Path) -> str | None:
    """The account the app last signed in to. Reads that one id only."""
    try:
        text = (root / "config.json").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    m = re.search(r'"lastKnownAccountUuid"\s*:\s*"([0-9a-fA-F-]{36})"', text)
    return m.group(1).lower() if m else None


def open_session_ids() -> set[str]:
    """Desktop sessions that have a Claude Code process attached right now."""
    ids = set()
    for f in (Path.home() / ".claude" / "sessions").glob("*.json"):
        try:
            host = json.loads(f.read_text(encoding="utf-8")).get("hostSessionId")
        except (OSError, ValueError):
            continue
        if host:
            ids.add(host)
    return ids


# --------------------------------------------------------------------- model

def related_cli_ids(data: dict) -> list[str]:
    """Every Claude Code transcript id a sidebar record refers to, primary first."""
    ids = [data.get("cliSessionId"), data.get("lastAssistantCliSessionId")]
    for key in ("givenUpCliSessionIds", "cliSessionIdsLeftSinceAnswer"):
        if isinstance(data.get(key), list):
            ids += data[key]
    out: list[str] = []
    for i in ids:
        if isinstance(i, str) and UUID_RE.match(i) and i not in out:
            out.append(i)
    return out


@dataclass
class Session:
    path: Path
    data: dict
    transcript: Path | None = None
    extra_transcripts: list[Path] = field(default_factory=list)

    @property
    def session_id(self) -> str:
        return self.data.get("sessionId") or self.path.stem

    @property
    def cli_id(self) -> str:
        return self.data.get("cliSessionId") or ""

    @property
    def title(self) -> str:
        t = self.data.get("title") or "(untitled)"
        return t + "  [archived]" if self.data.get("isArchived") else t

    @property
    def cwd(self) -> str:
        return self.data.get("cwd") or ""

    @property
    def stamp(self) -> int:
        """How recent the sidebar record is (ms). Used to tell which copy is newer."""
        return record_stamp(self.data)

    @property
    def activity(self) -> int:
        """Last time anything happened in the conversation (ms)."""
        t = self.stamp
        if self.transcript:
            try:
                t = max(t, int(self.transcript.stat().st_mtime * 1000))
            except OSError:
                pass
        return t

    @property
    def transcript_size(self) -> int:
        try:
            return self.transcript.stat().st_size if self.transcript else -1
        except OSError:
            return -1

    @property
    def all_transcripts(self) -> list[Path]:
        return ([self.transcript] if self.transcript else []) + self.extra_transcripts


def record_stamp(data: dict) -> int:
    return max(int(data.get(k) or 0) for k in ("lastActivityAt", "lastTurnEdgeAt", "createdAt"))


@dataclass
class Account:
    root: Path
    account_id: str
    org_id: str
    path: Path
    signed_in: bool = False
    multi_org: bool = False
    leftover: bool = False  # a folder the app made during an account switch and never reads
    sessions: list[Session] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.account_id}/{self.org_id}"

    def find(self, session_id: str) -> Session | None:
        return next((s for s in self.sessions if s.session_id == session_id), None)


def scan(data_roots: list[Path], projects_dirs: list[Path]) -> list[Account]:
    transcripts = index_transcripts(projects_dirs)
    accounts: list[Account] = []
    for root in data_roots:
        active = signed_in_account(root)
        for acct_dir in sorted((root / SESSIONS_DIRNAME).iterdir()):
            if not (acct_dir.is_dir() and UUID_RE.match(acct_dir.name)):
                continue
            orgs = [d for d in sorted(acct_dir.iterdir()) if d.is_dir() and UUID_RE.match(d.name)]
            for org_dir in orgs:
                acct = Account(root, acct_dir.name, org_dir.name, org_dir,
                               signed_in=(acct_dir.name.lower() == active), multi_org=len(orgs) > 1)
                for f in org_dir.glob("local_*.json"):
                    try:
                        data = json.loads(f.read_bytes())
                    except (OSError, ValueError):
                        acct.unreadable.append(f.name)
                        continue
                    if not isinstance(data, dict):
                        acct.unreadable.append(f.name)
                        continue
                    ids = related_cli_ids(data)
                    primary = transcripts.get(data.get("cliSessionId") or "")
                    extras = [transcripts[i] for i in ids if i in transcripts and transcripts[i] != primary]
                    acct.sessions.append(Session(f, data, primary, extras))
                acct.sessions.sort(key=lambda s: s.activity, reverse=True)
                accounts.append(acct)
        mark_leftovers([a for a in accounts if a.root == root], active, active_org(root))
    return accounts


def mark_leftovers(accounts: list[Account], active_acct: str | None, active_org_id: str | None) -> None:
    """Flag organization folders that belong to a different account.

    When you switch accounts, the desktop app can create a folder for the NEW organization under the
    OLD account id a moment before it learns the new account id. That folder looks like a second
    organization of the old account, but the app never reads it: anything written there is invisible.
    The same organization id then sits under several accounts. Its real owner is the account the app
    is using it with (signed in there now, or app files in the folder), or else the account for which
    it is the only organization. The copies under other accounts are leftovers.
    """
    by_org: dict[str, list[Account]] = {}
    for a in accounts:
        by_org.setdefault(a.org_id.lower(), []).append(a)
    for org, group in by_org.items():
        if len(group) < 2:
            continue

        def used(a: Account) -> bool:
            if a.account_id.lower() == active_acct and org == active_org_id:
                return True
            return any((a.path / m).exists() for m in APP_MARKERS)

        owners = [a for a in group if used(a)] or [a for a in group if not a.multi_org]
        if owners:
            for a in group:
                if a not in owners and not used(a):
                    a.leftover = True


def status_in(target: Account, s: Session) -> str:
    other = target.find(s.session_id)
    if other is None:
        return "Not in target"
    if other.stamp == s.stamp:
        return "Up to date"
    return "Target is older" if other.stamp < s.stamp else "Target is NEWER"


# ---------------------------------------------------------------- nicknames

def load_names() -> dict[str, str]:
    try:
        return json.loads((STATE_DIR / "accounts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_names(names: dict[str, str]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "accounts.json").write_text(json.dumps(names, indent=2), encoding="utf-8")


def short_name(acct: Account, names: dict[str, str]) -> str:
    if names.get(acct.key):
        return names[acct.key]
    return f"Account {acct.account_id[:8]}" + (f" / org {acct.org_id[:8]}" if acct.multi_org else "")


def label(acct: Account, names: dict[str, str]) -> str:
    parts = [short_name(acct, names), f"{len(acct.sessions)} session{'s' if len(acct.sessions) != 1 else ''}"]
    if acct.sessions:
        parts.append(f"latest: {acct.sessions[0].title[:40]}")
    if acct.signed_in:
        parts.append("SIGNED IN NOW")
    if acct.leftover:
        parts.append("LEFTOVER FOLDER - Claude never shows these")
    return "  |  ".join(parts)


LEFTOVER_WARNING = ("is a leftover folder the Claude app made while switching accounts. The app never reads it, "
                    "so anything put there will not appear in any sidebar. Pick the account whose label does not "
                    "say LEFTOVER (sign in to it once and start a Code session if it is not listed).")


# ------------------------------------------------------------------ progress

class Cancelled(Exception):
    """The user asked a long operation to stop."""


class SourceUnreadable(Exception):
    """A file being exported could not be read (locked, deleted, no permission)."""


class Progress:
    """Shared between a worker doing the job and whatever shows it to the user."""

    def __init__(self):
        self.phase, self.item, self.unit = "", "", "bytes"
        self.total = self.done = 0
        self.started = time.monotonic()
        self._cancel = threading.Event()

    def begin(self, phase: str, total: int = 0, unit: str = "bytes") -> None:
        """Start a phase. total=0 means 'cannot be measured' (shown as a moving bar)."""
        self.check()
        self.phase, self.total, self.done, self.unit = phase, total, 0, unit
        self.started = time.monotonic()

    def advance(self, n: int = 1) -> None:
        self.done += n
        self.check()

    def cancel(self) -> None:
        self._cancel.set()

    def check(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()


CHUNK = 1 << 20
BUSY_ERRORS = (5, 32, 33)  # access denied, sharing violation, lock violation


def retry(fn, *args, attempts: int = 6):
    """Call fn(*args), trying again when Windows says a file is briefly busy.

    Antivirus, the search indexer and backup tools open files for a moment right
    after they are written; a rename or delete in that moment fails for no lasting reason."""
    for n in range(attempts):
        try:
            return fn(*args)
        except OSError as exc:
            busy = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in BUSY_ERRORS
            if not busy or n == attempts - 1:
                raise
            time.sleep(0.15 * 2 ** n)


def iter_chunks(source, limit: int | None = None):
    """Yield a file's (or a bytes object's) content a megabyte at a time, at most limit bytes."""
    if isinstance(source, (bytes, bytearray)):
        view = memoryview(source)
        for i in range(0, len(view), CHUNK):
            yield view[i:i + CHUNK]
        return
    try:
        fh = retry(open, source, "rb", attempts=4)
        with fh:
            left = limit
            while left is None or left > 0:
                chunk = fh.read(CHUNK if left is None else min(CHUNK, left))
                if not chunk:
                    return
                if left is not None:
                    left -= len(chunk)
                yield chunk
    except OSError as exc:
        raise SourceUnreadable(str(exc)) from None


def whole_lines(chunks):
    """Regroup chunks so each ends at a line break, so that text edits never straddle two of them."""
    parts: list[bytes] = []
    for chunk in chunks:
        cut = chunk.rfind(b"\n") + 1
        if cut:
            parts.append(chunk[:cut])
            yield b"".join(parts)
            parts = [chunk[cut:]] if cut < len(chunk) else []
        else:
            parts.append(chunk)
    if parts:
        yield b"".join(parts)


def keep_awake(on: bool) -> None:
    """Stop Windows going to sleep part way through a long job. Applies to the calling thread."""
    if sys.platform == "win32" and ctypes is not None:
        try:
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)
        except Exception:
            pass


def memory_status() -> tuple[int, int, int]:
    """(bytes this program is using, bytes of memory free, bytes installed); zeros if unknown."""
    if sys.platform != "win32" or ctypes is None:
        return 0, 0, 0
    try:
        class Global(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
                (n, ctypes.c_ulonglong) for n in ("total", "avail", "page_total", "page_avail", "virt_total", "virt_avail", "ext")]

        class Mine(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
                (n, ctypes.c_size_t) for n in ("peak", "working", "qpp", "qp", "qpnp", "qnp", "pagefile", "peak_pagefile")]

        k = ctypes.windll.kernel32
        g, m = Global(), Mine()
        g.length, m.cb = ctypes.sizeof(Global), ctypes.sizeof(Mine)
        k.GlobalMemoryStatusEx(ctypes.byref(g))
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Mine), wintypes.DWORD]
        k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(m), m.cb)
        return m.working, g.avail, g.total
    except Exception:
        return 0, 0, 0


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def volume_info(path: Path) -> tuple[str, int]:
    """(file system name, free bytes) for the drive a path is on; ('', -1) if unknown."""
    fs, free = "", -1
    try:
        free = shutil.disk_usage(path if path.is_dir() else path.parent).free
    except OSError:
        pass
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(64)
            if ctypes.windll.kernel32.GetVolumeInformationW(str(Path(path.anchor)), None, 0, None, None, None, buf, 64):
                fs = buf.value
        except Exception:
            pass
    return fs, free


def is_removable(path: Path) -> bool:
    """True for USB sticks and similar drives that should be ejected before unplugging."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(str(Path(path.anchor))) == 2
    except Exception:
        return False


def explain_error(exc: BaseException) -> str:
    """Turn the errors people actually hit into something they can act on."""
    code, win = getattr(exc, "errno", None), getattr(exc, "winerror", None)
    if isinstance(exc, MemoryError):
        return "This PC ran out of memory. Close other programs and try again, or export fewer conversations at a time."
    if code == 28 or win in (39, 112):
        return "The destination drive is full. Free up space or choose another drive, then try again."
    if code == 27 or win == 223:
        return ("The file grew past what this drive's file system allows. FAT32 drives cannot hold a file over "
                "4 GB: reformat the drive as exFAT, or export fewer conversations at a time.")
    if isinstance(exc, PermissionError):
        return f"Windows denied access: {exc}. Close any program using the file or pick another location."
    if isinstance(exc, OSError) and (code in (5, 19, 2) or win in (21, 1167, 55)):
        return f"The drive stopped responding or was removed ({exc})."
    return str(exc) or exc.__class__.__name__


# ------------------------------------------------------------------- journal

def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Journal:
    """Writes files safely and remembers enough to undo the whole operation."""

    def __init__(self, what: str, dry_run: bool = False):
        self.what, self.dry_run = what, dry_run
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        base, n = STATE_DIR / "backups", 2
        self.dir = base / stamp
        while self.dir.exists():
            self.dir = base / f"{stamp}-{n}"
            n += 1
        self.entries: list[dict] = []
        self.dirs: list[str] = []
        self._log = None

    def _record(self, item: dict) -> None:
        """Note a change on disk before it is made, so that a job cut short by a crash or
        a power cut can still be undone (see recover_journals)."""
        if self._log is None:
            self.dir.mkdir(parents=True, exist_ok=True)
            Journal.active.add(self.dir)
            self._log = open(self.dir / "journal.jsonl", "a", encoding="utf-8")
            self._log.write(json.dumps({"what": self.what}) + "\n")
        self._log.write(json.dumps(item) + "\n")
        self._log.flush()

    def mkdir(self, folder: Path) -> bool:
        """Create a folder (and parents). Returns True if it did not exist."""
        missing, p = [], folder
        while not p.exists() and p != p.parent:
            missing.append(p)
            p = p.parent
        if missing and not self.dry_run:
            for m in missing:
                self._record({"dir": str(m)})
            folder.mkdir(parents=True, exist_ok=True)
            self.dirs += [str(m) for m in missing]
        return bool(missing)

    def write(self, dest: Path, payload: bytes, title: str) -> str:
        """Write payload to dest. Returns 'add', 'replace' or 'same'."""
        return self.put(dest, lambda: iter_chunks(payload), title)

    def put(self, dest: Path, source, title: str) -> str:
        """Write the chunks that source() yields to dest. Returns 'add', 'replace' or 'same'.

        The content goes to a temporary file first and is checked there, so dest is only
        ever replaced by a complete, verified file. source() is called a second time when
        the content has to be read twice; nothing is held in memory beyond one chunk."""
        exists = dest.exists()
        if exists or self.dry_run:
            digest = hashlib.sha256()
            for chunk in source():
                digest.update(chunk)
            if exists and file_sha(dest) == digest.hexdigest():
                return "same"
            if self.dry_run:
                return "replace" if exists else "add"
        self.mkdir(dest.parent)
        tmp, backup = dest.with_name(dest.name + TMP_SUFFIX), None
        try:
            digest = hashlib.sha256()
            with open(tmp, "wb") as fh:
                for chunk in source():
                    fh.write(chunk)
                    digest.update(chunk)
            if file_sha(tmp) != digest.hexdigest():
                raise OSError(f"{plain(dest)} did not verify after writing. The disk may be failing.")
            if exists:
                self.dir.mkdir(parents=True, exist_ok=True)
                backup = f"{len(self.entries):05d}_{dest.name}"
                shutil.copy2(dest, self.dir / backup)
            entry = {"dest": str(dest), "backup": backup, "title": title, "sha256": digest.hexdigest()}
            self._record({"entry": entry})
            retry(os.replace, tmp, dest)
        finally:
            if tmp.exists():
                with contextlib.suppress(OSError):
                    tmp.unlink()
        self.entries.append(entry)
        return "replace" if exists else "add"

    def commit(self, log=print) -> None:
        if self._log is not None:
            self._log.close()
            self._log = None
        Journal.active.discard(self.dir)
        if self.dry_run or not (self.entries or self.dirs):
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "manifest.json").write_text(json.dumps(
            {"created": self.dir.name, "what": self.what, "undone": False,
             "entries": self.entries, "dirs": self.dirs}, indent=1), encoding="utf-8")
        with contextlib.suppress(OSError):
            (self.dir / "journal.jsonl").unlink()
        log(f"Undo information saved in {self.dir}")


TMP_SUFFIX = ".claudely-tmp"
Journal.active = set()  # journals of jobs running in this process


def recover_journals() -> list[str]:
    """Turn the notes left by a job that never finished into a normal undo record.
    Returns a description of each job recovered."""
    found = []
    for notes in sorted((STATE_DIR / "backups").glob("*/journal.jsonl")):
        folder = notes.parent
        if folder in Journal.active or (folder / "manifest.json").exists():
            continue
        what, entries, dirs = "", [], []
        try:
            for line in notes.read_text(encoding="utf-8").splitlines():
                try:
                    item = json.loads(line)
                except ValueError:
                    continue  # the line being written when the program died
                what = item.get("what", what)
                if "entry" in item:
                    entries.append(item["entry"])
                if "dir" in item:
                    dirs.append(item["dir"])
            if entries or dirs:
                (folder / "manifest.json").write_text(json.dumps(
                    {"created": folder.name, "what": f"interrupted {what or 'job'}", "undone": False,
                     "entries": entries, "dirs": dirs}, indent=1), encoding="utf-8")
                found.append(f"{what or 'job'} ({len(entries)} file(s) written before it stopped)")
            notes.unlink()
        except OSError:
            continue
    return found


def pending_undo() -> tuple[Path, dict] | None:
    recover_journals()
    for mf in sorted((STATE_DIR / "backups").glob("*/manifest.json"), reverse=True):
        try:
            info = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not info.get("undone"):
            return mf, info
    return None


def undo_last(log=print, progress: Progress | None = None) -> bool:
    progress = progress or Progress()
    found = pending_undo()
    if not found:
        log("Nothing to undo.")
        return False
    mf, info = found
    removed = restored = 0
    kept: list[str] = []
    progress.begin("Undoing", len(info["entries"]), unit="files")
    for e in reversed(info["entries"]):
        progress.done += 1  # an undo is never left half done, so it does not honour Cancel
        progress.item = e.get("title") or ""
        dest = Path(e["dest"])
        try:
            if dest.exists() and file_sha(dest) != e["sha256"]:
                kept.append(f"{e['title']} ({dest.name}) - it has changed since, so it was not touched.")
            elif e["backup"]:
                retry(shutil.copy2, mf.parent / e["backup"], dest)
                restored += 1
            elif dest.exists():
                retry(dest.unlink)
                removed += 1
        except OSError as exc:  # one stubborn file must not stop the rest being put back
            kept.append(f"{e['title']} ({dest.name}) - could not be undone: {exc}")
    for d in sorted(info.get("dirs", []), key=len, reverse=True):
        try:
            Path(d).rmdir()  # only succeeds if still empty
        except OSError:
            pass
    info["undone"] = True
    mf.write_text(json.dumps(info, indent=1), encoding="utf-8")
    log(f"Undid {info.get('what') or 'the copy'} from {info['created']}: "
        f"{removed} file(s) removed, {restored} put back as they were.")
    for k in kept:
        log(f"  LEFT ALONE  {k}")
    return True


# ---------------------------------------------------------- copy on this PC

def prepare_record(data: dict, session_id: str, target: Account,
                   use_target_connectors: bool = True) -> tuple[dict, list[str]]:
    """Return the record as it should be written into the target account."""
    data = json.loads(json.dumps(data))  # deep copy, keeps key order
    notes: list[str] = []

    if [k for k in REMOTE_CONTROL_KEYS if data.pop(k, None) is not None]:
        notes.append("dropped the source account's remote-control link")

    if use_target_connectors:
        donors = [t for t in target.sessions
                  if t.session_id != session_id and "remoteMcpServersConfig" in t.data]
        if donors:
            donor = max(donors, key=lambda t: t.stamp).data
            for k in CONNECTOR_KEYS:
                if k in donor:
                    data[k] = donor[k]
                else:
                    data.pop(k, None)
            notes.append("using the target account's connector list")
        else:
            notes.append("target has no session to borrow connectors from; kept the original list")

    parent = data.get("forkedFromSessionId") or (data.get("spawnedFrom") or {}).get("sessionId")
    if parent and not (target.path / f"{parent}.json").exists():
        for k in LINEAGE_KEYS:
            data.pop(k, None)
        notes.append("parent session is not in the target; copied as a standalone session")
    return data, notes


def encode(data: dict) -> bytes:
    # Same compact form the app writes.
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")


def copy_sessions(sessions: list[Session], source: Account, target: Account, *,
                  use_target_connectors: bool = True, dry_run: bool = False, log=print,
                  include_memory: bool = True, progress: Progress | None = None) -> int:
    if source.path.resolve() == target.path.resolve():
        raise ValueError("Source and target are the same account.")
    journal = Journal(f"copy of {len(sessions)} conversation(s) between accounts", dry_run)
    done = 0
    try:
        for s in sessions:
            if s.transcript is None:
                log(f"SKIP  {s.title} - its transcript file was not found, nothing to resume.")
                continue
            if progress:
                progress.item = s.title
                progress.check()
            data, notes = prepare_record(s.data, s.session_id, target, use_target_connectors)
            status = journal.write(target.path / s.path.name, encode(data), s.title)
            verb = {"add": "ADD", "replace": "REPLACE", "same": "UNCHANGED"}[status]
            log(f"{('WOULD ' + verb.lower()) if dry_run and status != 'same' else verb:13} {s.title}"
                + "".join(f"\n                - {n}" for n in notes))
            done += status != "same"
        tested = include_memory and save_testing(sessions, journal, log, progress)
    finally:
        journal.commit(log)
    shared_note(sessions, log)
    log(f"{'Would copy' if dry_run else 'Copied'} {done} conversation(s).")
    if tested and not dry_run:
        log(f'Start the new session with: "{START_PROMPT}"')
    return done


# -------------------------------------------------------------- path mapping

def is_win_path(p: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", p)) or p.startswith("\\\\")


def msys_form(p: str) -> str:
    """C:\\Users\\me -> /c/Users/me (how Git Bash reports a Windows folder)."""
    return "/" + p[0].lower() + p[2:].replace("\\", "/")


def encode_project_dir(cwd: str) -> str:
    """The folder name Claude Code uses under ~/.claude/projects for a working folder."""
    name = "".join(c if (c.isascii() and c.isalnum()) else ("--" if ord(c) > 0xFFFF else "-") for c in cwd)
    if len(name) > 200:
        raise ValueError(f"the folder path is too long for Claude Code to index reliably ({len(name)} characters); "
                         "choose a shorter folder")
    return name


class PathMap:
    """Rewrites folder paths from the exporting PC to the importing PC."""

    def __init__(self, pairs: dict[str, str]):
        rules = []
        for old, new in pairs.items():
            old, new = old.rstrip("\\/") or old, new.rstrip("\\/") or new
            rules.append((old, new, is_win_path(old)))
            if is_win_path(old):
                rules.append((msys_form(old), msys_form(new) if is_win_path(new) else new, True))
        self.rules = sorted(rules, key=lambda r: len(r[0]), reverse=True)
        self.identity = all(o == n for o, n, _ in self.rules)

    def map(self, value: str) -> str:
        for old, new, nocase in self.rules:
            v, o = (value.lower(), old.lower()) if nocase else (value, old)
            if v == o:
                return new
            if v.startswith(o) and value[len(old)] in "\\/":
                sep = "\\" if is_win_path(new) else "/"
                return new + value[len(old):].replace("\\", "/").replace("/", sep)
        return value

    def remap_obj(self, v):
        if isinstance(v, str):
            return self.map(v)
        if isinstance(v, list):
            return [self.remap_obj(x) for x in v]
        if isinstance(v, dict):
            return {k: self.remap_obj(x) for k, x in v.items()}
        return v

    def remap_transcript(self, raw: bytes) -> bytes:
        """Rewrite every "cwd" value in a transcript; all other bytes stay untouched."""
        if self.identity:
            return raw

        def sub(m: re.Match) -> bytes:
            try:
                old = json.loads(m.group(1))
                new = self.map(old)
                return m.group(0) if new == old else b'"cwd":' + json.dumps(new, ensure_ascii=False).encode("utf-8")
            except (ValueError, UnicodeError):
                return m.group(0)
        return CWD_RE.sub(sub, raw)


def suggest_folder(cwd: str, src_home: str | None) -> str:
    """Best guess for where a folder from the exporting PC lives on this PC."""
    native = is_win_path(cwd) if os.name == "nt" else cwd.startswith("/")
    if native and Path(cwd).is_dir():
        return str(Path(cwd))
    internal = "scratch-workspaces" in cwd  # app-managed scratch folder, tied to the old account
    parts = [p for p in re.split(r"[\\/]", cwd) if p]
    if src_home and not internal:
        home_parts = [p for p in re.split(r"[\\/]", src_home) if p]
        same = [a.lower() for a in parts[:len(home_parts)]] == [b.lower() for b in home_parts]
        if same and len(parts) > len(home_parts):
            return str(Path.home().joinpath(*parts[len(home_parts):]))
    if native and not internal and Path(Path(cwd).anchor).exists():
        return str(Path(cwd))
    return str(Path.home() / "Claude Handoff Imports" / (parts[-1] if parts else "project"))


# ----------------------------------------------------------- learned context

# What Claude reads besides the transcript: instructions, memory, skills and the like.
LOADED_DIRS = ("rules", "skills", "commands", "agents", "output-styles", "workflows")  # picked up by file name
INNER_PRUNE = {".git", "node_modules", "__pycache__", ".venv", "venv"}
PROJECT_PRUNE = INNER_PRUNE | {"env", "dist", "build", "out", "target", "bin", "obj", "vendor", "site-packages",
                               ".next", ".cache", "appdata"}
PROJECT_DEPTH = 4  # how far below a project folder CLAUDE.md and .claude are looked for
PROJECT_DIR_LIMIT = 5000
SECRET_WORDS = re.compile(r"credential|secret|token", re.I)
SECRET_NAME = re.compile(r"^\.?(my[-_ ]?)?((api|access|auth)[-_ ]?)?(credentials?|secrets?|tokens?)$", re.I)
SIDE_MARK = ".from-handoff"
IMPORT_RE = re.compile(r"(?:^|(?<=\s))@([^\s`'\"()<>@]+)")
PLUGIN_RE = re.compile(r"^[\w.@-]{1,120}$")
HANDOFF_PROMPT = ("Before I switch accounts, save to memory everything lasting you learned in this session that a new "
                  "session would need: my preferences and corrections, decisions and why, options we rejected and why, "
                  "what we tried that failed, gotchas, and commands that work. Also save the project's testing routine: which "
                  "test suites and checks exist, what each covers, the exact commands, which rounds you run before "
                  "calling work done, and any that currently fail. Then write HANDOFF.md in the project "
                  "folder, replacing any old one, with the goal, the current state (done, half-finished, untested), "
                  "next steps and open questions. Keep it short; the full conversation moves too. Do not include "
                  "passwords, keys or other secrets.")


def left_out_reason(name: str, is_dir: bool = False) -> str:
    """Why a file or folder is never exported or imported, or '' if it may travel."""
    low = name.lower()
    if low in ("settings.json", "settings.local.json", ".mcp.json", "hooks.json", ".claude-plugin"):
        return "settings, connectors or hooks"
    if low.startswith(".env") or low in (".netrc", ".npmrc", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa") \
            or low.endswith((".env", ".key", ".pem", ".pfx", ".p12", ".ppk")):
        return "keys or environment files"
    stem = low if is_dir else os.path.splitext(low)[0]
    # A note about "token use" is something Claude learned; a file that IS "tokens" is not.
    loose = not is_dir and not low.endswith(".md")
    if low == ".credentials.json" or SECRET_NAME.match(stem) or (loose and SECRET_WORDS.search(low)):
        return "named like credentials, secrets or tokens"
    return ""


def context_kind(scope: str, rel: str) -> str:
    """What a context file is: 'instructions', 'memory', 'loaded' or 'plan'. '' means it is not allowed.

    This is the single list of what may travel; export collects by it and import enforces it."""
    if not safe_rel(rel):
        return ""
    parts = rel.split("/")
    if any(left_out_reason(p, i < len(parts) - 1) for i, p in enumerate(parts)):
        return ""
    if scope == "user":
        if rel == "CLAUDE.md":
            return "instructions"
        head, tail, memory = parts[0], parts[1:], ("agent-memory",)
    elif scope == "project":
        if rel == "HANDOFF.md":
            return "instructions"
        at = parts.index(".claude") if ".claude" in parts else len(parts) - 1
        if at > PROJECT_DEPTH or any(p.lower() in PROJECT_PRUNE for p in parts[:at]):
            return ""
        if ".claude" not in parts:
            return "instructions" if parts[-1] in ("CLAUDE.md", "CLAUDE.local.md") else ""
        if parts[at + 1:] == ["CLAUDE.md"]:
            return "instructions"
        head, tail = (parts[at + 1], parts[at + 2:]) if len(parts) > at + 1 else ("", [])
        memory = ("agent-memory", "agent-memory-local")
    else:
        return ""
    if not tail or any(p.lower() in INNER_PRUNE or p.lower() == ".claude" for p in tail):
        return ""
    if head in LOADED_DIRS:
        return "loaded"
    if head in memory:
        return "memory"
    return "plan" if head == "plans" and scope == "user" else ""


def is_link(path: Path) -> bool:
    """A symlink or a Windows junction: never followed."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return os.path.islink(path) or getattr(st, "st_reparse_tag", 0) in (0xA0000003, 0xA000000C)


def plain_file(path: Path) -> bool:
    return path.is_file() and not is_link(path)


def same_folder(a, b) -> bool:
    return os.path.normcase(os.path.abspath(plain(a))) == os.path.normcase(os.path.abspath(plain(b)))


def path_parts(p: str) -> list[str]:
    return [x for x in re.split(r"[\\/]", p) if x]


def relation(cwd: str, other: str) -> str:
    """How cwd stands to other: 'parent', 'child', 'sibling' (a worktree beside it) or ''."""
    a, b = [x.lower() for x in path_parts(cwd)], [x.lower() for x in path_parts(other)]
    if len(a) < 2 or ".." in a or ".." in b:
        return ""
    if len(a) < len(b) and b[:len(a)] == a:
        return "parent"
    if len(b) < len(a) and a[:len(b)] == b:
        return "child"
    if len(a) == len(b) and a[:-1] == b[:-1] and a != b:
        short, long_ = sorted((a[-1], b[-1]), key=len)
        if long_.startswith(short) and long_[len(short)] in "-_.":
            return "sibling"
    return ""


def too_broad(folder: Path) -> bool:
    """The home folder, a drive root, or something above the home folder: not a project."""
    f = os.path.normcase(os.path.abspath(plain(folder)))
    home = os.path.normcase(os.path.abspath(str(Path.home())))
    return f == os.path.dirname(f) or home == f or home.startswith(f.rstrip("\\/") + os.sep)


def git_root(folder: Path) -> Path | None:
    """The repository a folder belongs to; for a worktree, the main repository."""
    for p in (folder, *folder.parents):
        if too_broad(p):
            break
        dot = p / ".git"
        if dot.is_dir():
            return p
        if dot.is_file():
            try:
                m = re.match(r"gitdir:\s*(.+?)[\\/]\.git[\\/]worktrees[\\/]",
                             dot.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                return p
            return Path(os.path.normpath(p / m.group(1))) if m else p
    return None


def settings_memory_dir(config_dir: Path, cwd: str) -> Path | None:
    """The memory folder the settings name, if any. Only that one value is read from them."""
    files = [config_dir / "settings.json"]
    if cwd and os.path.isabs(cwd) and not too_broad(Path(cwd)):
        files = [Path(cwd) / ".claude" / "settings.local.json", Path(cwd) / ".claude" / "settings.json"] + files
    for f in files:
        try:
            value = json.loads(f.read_text(encoding="utf-8-sig")).get("autoMemoryDirectory")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(value, str) and value:
            folder = Path(os.path.expanduser(value))
            if folder.is_absolute() and not too_broad(folder):
                return folder
    return None


def dir_cwd(project_dir: Path) -> str:
    """The real working folder behind a folder under projects/, read from a transcript in it."""
    for t in sorted(project_dir.glob("*.jsonl"))[:5]:
        try:
            with open(t, "rb") as fh:
                head = fh.read(CHUNK)
        except OSError:
            continue
        for m in set(CWD_RE.findall(head)):
            try:
                cwd = json.loads(m)
                if encode_project_dir(cwd) == project_dir.name:
                    return cwd
            except ValueError:
                pass
    return ""


def related_memory(cwd: str, projects_root: Path) -> list[tuple[str, Path]]:
    """Memory folders of the repository, subfolders and worktrees around a working folder."""
    out: list[tuple[str, Path]] = []
    folder = Path(cwd)
    if not cwd or not os.path.isabs(cwd) or too_broad(folder):
        return out
    try:
        name = encode_project_dir(cwd)
    except ValueError:
        return out
    root = git_root(folder) if folder.is_dir() else None
    if root and not same_folder(root, folder) and not too_broad(root):
        with contextlib.suppress(ValueError):
            mem = projects_root / encode_project_dir(str(root)) / "memory"
            if mem.is_dir():
                out.append((str(root), mem))
    if projects_root.is_dir():
        for d in sorted(projects_root.iterdir()):
            if not d.name.startswith(name + "-") or not (d / "memory").is_dir():
                continue
            real = dir_cwd(d)
            if real and (relation(real, cwd) == "child" or
                         (root and Path(real).is_dir() and same_folder(git_root(Path(real)) or real, root))):
                out.append((real, d / "memory"))
    return out


def walk_files(top: Path, base: Path, left: dict) -> list[tuple[str, Path]]:
    """Files below top as (path relative to base, file), without following links or caches."""
    out: list[tuple[str, Path]] = []

    def note(reason: str) -> None:
        left[reason] = left.get(reason, 0) + 1

    if is_link(top):
        if os.path.lexists(top):
            note("links to somewhere else")
        return out
    for folder, dirs, names in os.walk(top):
        keep = []
        for d in sorted(dirs):
            reason = "links to somewhere else" if is_link(Path(folder) / d) else \
                "caches and dependencies" if d.lower() in INNER_PRUNE else left_out_reason(d, True)
            if reason:
                note(reason)
            else:
                keep.append(d)
        dirs[:] = keep
        for n in sorted(names):
            f = Path(folder) / n
            reason = "links to somewhere else" if is_link(f) else left_out_reason(n)
            rel = f.relative_to(base).as_posix()
            if reason:
                note(reason)
            elif not safe_rel(rel):
                note("names that cannot be used on every OS")
            elif f.is_file():
                out.append((rel, f))
    return out


def count_private(folder: Path, names, left: dict) -> None:
    """Count the never-exported files sitting next to what was collected."""
    for n in names:
        reason = left_out_reason(n)
        if reason and (folder / n).is_file():
            left[reason] = left.get(reason, 0) + 1


def listing(folder: Path) -> list[str]:
    try:
        return sorted(os.listdir(folder))
    except OSError:
        return []


def user_context(config_dir: Path, left: dict) -> list[tuple[str, Path]]:
    base = long_path(config_dir)
    count_private(base, listing(base), left)
    out = [("CLAUDE.md", base / "CLAUDE.md")] if plain_file(base / "CLAUDE.md") else []
    for name in (*LOADED_DIRS, "agent-memory", "plans"):
        out += walk_files(base / name, base, left)
    return [(rel, f) for rel, f in out if context_kind("user", rel)]


def project_context(folder: str, config_dir: Path, left: dict, deep: bool = True) -> list[tuple[str, Path]]:
    """The instructions, skills and agent memory kept inside a project folder."""
    if not folder or not os.path.isabs(folder) or not long_path(folder).is_dir():
        return []
    deep = deep and not too_broad(Path(folder))
    base = long_path(folder)
    out = [("HANDOFF.md", base / "HANDOFF.md")] if plain_file(base / "HANDOFF.md") else []
    stack, seen = [(base, 0)], 0
    while stack and seen < PROJECT_DIR_LIMIT:
        here, depth = stack.pop()
        seen += 1
        names = listing(here)
        for n in names:
            if n in ("CLAUDE.md", "CLAUDE.local.md") and plain_file(here / n):
                out.append(((here / n).relative_to(base).as_posix(), here / n))
        count_private(here, [n for n in names if n.lower().startswith((".env", ".mcp"))], left)
        dot = here / ".claude"
        if dot.is_dir() and not is_link(dot) and not same_folder(dot, config_dir):
            count_private(dot, listing(dot), left)
            if plain_file(dot / "CLAUDE.md"):
                out.append(((dot / "CLAUDE.md").relative_to(base).as_posix(), dot / "CLAUDE.md"))
            for name in (*LOADED_DIRS, "agent-memory", "agent-memory-local"):
                out += walk_files(dot / name, base, left)
        if deep and depth < PROJECT_DEPTH:
            for n in reversed(names):
                d = here / n
                if n.lower() not in PROJECT_PRUNE and n != ".claude" and d.is_dir() and not is_link(d) \
                        and not (d / "pyvenv.cfg").is_file() and not same_folder(d, config_dir):
                    stack.append((d, depth + 1))
    return [(rel, f) for rel, f in out if context_kind("project", rel)]


def gather_context(cwds: list[str], config_dir: Path, left: dict) -> list[dict]:
    """Everything to export besides conversations and project memory."""
    groups = []
    files = user_context(config_dir, left)
    if files:
        groups.append({"scope": "user", "files": files})
    done = {os.path.normcase(c) for c in cwds}
    for cwd in cwds:
        found = [{"scope": "project", "cwd": cwd, "files": project_context(cwd, config_dir, left)}]
        root = git_root(Path(cwd)) if cwd and os.path.isabs(cwd) and Path(cwd).is_dir() else None
        if root and relation(str(root), cwd) in ("parent", "sibling") and os.path.normcase(str(root)) not in done:
            done.add(os.path.normcase(str(root)))
            found.append({"scope": "project", "cwd": str(root), "for": cwd,
                          "files": project_context(str(root), config_dir, left, deep=False)})
        groups += [g for g in found if g["files"]]
    return groups


def external_imports(groups: list[dict], config_dir: Path) -> list[str]:
    """Files pulled in with @path from outside the project and the Claude folder: these do not travel."""
    found = set()
    for g in groups:
        inside = [config_dir] + ([Path(g["cwd"])] if g["scope"] == "project" else [])
        inside = [os.path.normcase(os.path.realpath(plain(d))) + os.sep for d in inside]
        for rel, f in g["files"]:
            if not f.name.endswith(".md") or not (f.name.startswith("CLAUDE") or "rules/" in rel):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            text = re.sub(r"(?s)```.*?```|`[^`\n]*`", " ", text)
            for ref in IMPORT_RE.findall(text):
                target = Path(os.path.expanduser(ref.rstrip(".,;:!?")))
                target = target if target.is_absolute() else Path(plain(f)).parent / target
                try:
                    if target.is_file():
                        real = os.path.realpath(target)
                        if not any(os.path.normcase(real).startswith(d) for d in inside):
                            found.add(real)
                except (OSError, ValueError):
                    pass
    return sorted(found)


def installed_plugins(config_dir: Path) -> list[str]:
    """The names of the installed plugins, and nothing else about them."""
    try:
        data = json.loads((config_dir / "plugins" / "installed_plugins.json").read_text(encoding="utf-8-sig"))
        return sorted(n for n in data["plugins"] if isinstance(n, str) and PLUGIN_RE.match(n))
    except (OSError, ValueError, KeyError, TypeError):
        return []


def mapped_folder(pm: PathMap, cwd: str, for_cwd: str | None) -> str | None:
    """Where a folder from the exporting PC is on this one. A repository or worktree that no
    conversation was filed under is placed by where the folder that led to it went."""
    direct = pm.map(cwd)
    if direct != cwd or not for_cwd:
        return direct
    moved = pm.map(for_cwd)
    if moved == for_cwd:
        return cwd
    how = relation(cwd, for_cwd)
    if how == "sibling":
        return str(Path(moved).parent / path_parts(cwd)[-1])
    if how == "parent":
        tail = [x.lower() for x in path_parts(for_cwd)[len(path_parts(cwd)):]]
        if [x.lower() for x in path_parts(moved)[-len(tail):]] == tail and len(Path(moved).parents) >= len(tail):
            return str(Path(moved).parents[len(tail) - 1])
    return None


def shared_note(sessions: list[Session], log) -> None:
    """Say what a copy between accounts on this PC does not need to move."""
    seen = set()
    for s in sessions:
        if s.transcript is None or s.cwd in seen:
            continue
        seen.add(s.cwd)
        projects_root = s.transcript.parent.parent
        override = settings_memory_dir(Path(plain(projects_root)).parent, s.cwd)
        folders = [override] if override else \
            [s.transcript.parent / "memory"] + [m for _, m in related_memory(s.cwd, projects_root)]
        notes = sum(1 for d in folders if d.is_dir() for f in d.rglob("*.md") if f.name != "MEMORY.md")
        name = (path_parts(s.cwd) or ["(unknown folder)"])[-1]
        log(f"  {name}: " + (f"project memory ({notes} note(s)) and instructions are shared by both accounts; no copy needed"
                             if notes or any((d / "MEMORY.md").is_file() for d in folders) else
                             "no project memory saved; instructions and skills are shared by both accounts"))


# ------------------------------------------------------------ testing record

# A new session can read the tests, but not know which of them were routine or how they were run.
# The transcripts show that, so a short memory note is made from them.
RECORD_NAME = "testing-handoff.md"
RECORD_LINE = (f"- [Testing record]({RECORD_NAME}) - test suites and commands this project relies on; "
               "run them before and after changes")
BEGIN_MARK, END_MARK = "<!-- claude-handoff:testing:begin -->", "<!-- claude-handoff:testing:end -->"
RECORD_LIMIT, COMMAND_LIMIT = 40, 200
RESULTS = ("passed", "failed", "finished", "ended with an error", "running in background", "no result recorded")
START_PROMPT = ("Read HANDOFF.md, the testing record and your memory first, then run the tests to confirm "
                "everything works before continuing.")
HINT_RE = re.compile(rb"test|spec|lint|type-?check|check|jest|mocha|playwright|cypress|tox|nox|rspec|phpunit|pester"
                     rb"|tsc|ruff|mypy|clippy|verify|e2e|smoke|build", re.I)
RESULT_ID_RE = re.compile(rb'"tool_use_id":\s*"([^"]+)"')
WORD_RE = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|[^\s"'])+|["']""")
ENV_RE = re.compile(r"^[A-Za-z_]\w*=")
SCRATCH_RE = re.compile(r"scratchpad|[\\/]te?mp[\\/]claude\b", re.I)  # throwaway checks, not the project's
SECRET_FLAG = r"(?:token|secret|passw(?!ithnotests)|pwd|api[-_]?key|key|auth|credential)"
UNSAFE_RE = re.compile(r"(?i)\b(?:bearer|basic)\s+[\w+/=.-]{8,}|authorization\s*:|://[^/\s\"']+@|-----BEGIN")
# a user:password pair, or a request header: too many shapes to mask, so the command is dropped
LOGIN_RE = re.compile(r"(?<!\S)(?:-u|--user)[\s=]*[\"']?[^\s\"':=]+:\S|(?<!\S)(?:-H|--headers?)(?![\w-])"
                      r"|(?i:\b(?:cookie|x-[\w-]*(?:key|token|auth|secret)[\w-]*)\s*:)")
KNOWN_KEY_RE = re.compile(r"\b(?:sk-|ghp_|gho_|github_pat_|glpat-|xox[abpr]-|AKIA|ASIA|eyJ|AIza)[\w-]{6,}")
TEST_TOOLS = {"pytest", "py.test", "tox", "nox", "vitest", "jest", "mocha", "phpunit", "rspec", "ctest", "eslint",
              "ruff", "mypy", "shellcheck", "invoke-pester"}
TEST_WORDS = {"test", "tests", "smoke", "verify", "e2e"}
CD_WORDS = {"cd", "set-location", "sl", "pushd", "push-location"}
INTERPRETERS = {"node", "bash", "sh", "zsh", "pwsh", "powershell", "deno", "tsx", "ts-node", "ruby"}
SCRIPT_EXTS = (".sh", ".ps1", ".py", ".cmd", ".bat", ".js", ".mjs", ".cjs", ".ts")


def redact_command(cmd: str) -> str | None:
    """The command with anything that may be a secret masked, or None if it cannot be made safe."""
    if UNSAFE_RE.search(cmd) or KNOWN_KEY_RE.search(cmd) or LOGIN_RE.search(cmd):
        return None

    def assignment(m: re.Match) -> str:
        name, value = m.group(1), m.group(2)
        plain_value = re.fullmatch(r"[\"']?[\w./:\\-]{0,40}[\"']?", value)
        return m.group(0) if plain_value and not re.search(SECRET_FLAG, name, re.I) else f"{name}=***"
    cmd = re.sub(r"(?<![\w$-])([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|[^\s;&|`]*)", assignment, cmd)
    cmd = re.sub(rf"(?i)((?<!\S)(?:--?[\w-]*{SECRET_FLAG}[\w-]*|--(?:[\w-]+-)?pass(?![\w-])))(\s+|=|:)(\"[^\"]*\"|'[^']*'|[^-\s\"'`][^\s`]*)",
                 r"\1\2***", cmd)
    for piece in re.split(r"[\\/.:=,;\s\"'`()\[\]{}&|<>@#?+_-]+", cmd):
        if len(piece) >= 32 or (len(piece) >= 20 and re.search(r"\d", piece) and re.search(r"[A-Za-z]", piece)):
            return None
    for word in cmd.split():
        if len(word) >= 32 and not re.search(r"[\\/.:]", word) and all(
                re.search(p, word) for p in (r"[a-z]", r"[A-Z]", r"\d")):
            return None
    return cmd


def split_command(cmd: str, powershell: bool = False) -> list[str]:
    """A shell line cut into simple commands. Quoted text, heredocs and comments never start one."""
    cmd = cmd.replace("\r\n", "\n")
    cmd = re.sub(r"<<-?[ \t]*(['\"]?)(\w+)\1[^\n]*\n.*?^[ \t]*\2[ \t]*$", " ", cmd, flags=re.S | re.M)
    cmd = re.sub(r"@(['\"])\n.*?\n\1@", " ", cmd, flags=re.S)
    cmd = cmd.replace("`\n" if powershell else "\\\n", " ")
    cmd = re.sub(r"\d?>&\d|&?\d?>>?[ \t]*(?:\"[^\"]*\"|'[^']*'|[^\s;&|]+)(?=\s|$|[;&|])",
                 lambda m: m.group(0) if cmd[:m.start()].count('"') % 2 else " ", cmd)
    out, cur, quote, i = [], [], "", 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            if ch == "\\" and quote == '"' and not powershell:
                cur.append(cmd[i:i + 2])
                i += 2
                continue
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (not cur or cur[-1][-1:].isspace()):
            while i < len(cmd) and cmd[i] != "\n":
                i += 1
            continue
        elif ch in ";&|\n":
            out.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    out.append("".join(cur))
    return [s.strip() for s in out if s.strip()]


def unquote(word: str) -> str:
    return word[1:-1] if len(word) > 1 and word[0] == word[-1] and word[0] in "\"'" else word


def program_name(word: str) -> str:
    name = re.split(r"[\\/]", unquote(word))[-1].lower()
    return re.sub(r"\.(exe|cmd|bat)$", "", name)


def test_named(name: str) -> bool:
    """True if a script or target name says it tests something ('latest' and 'contest' do not)."""
    name = re.sub(r"([a-z])([A-Z])", r"\1-\2", name).lower()
    return any(p in TEST_WORDS or p.startswith(("test", "smoke", "verify")) for p in re.split(r"[:_.\-]+", name))


def check_script(name: str) -> bool:
    """A package.json script that tests or checks."""
    return name == "t" or test_named(name) or bool(
        re.match(r"(lint|typecheck|type-check|tsc|build|check)([:_.\-]|$)", name))


def is_check(words: list[str]) -> bool:
    """True if a simple command (as words) runs tests or checks. Only the program run is looked at,
    so a test tool named in a commit message, an echo or a search pattern does not count."""
    if words and re.match(r"[A-Za-z_]\w*=\$?\(", words[0]):  # a list or a captured output, not a run
        return False
    while words and (ENV_RE.match(words[0]) or words[0] in ("then", "do", "else", "if", "{", "(", "!", ".")):
        words = words[1:]
    if not words:
        return False
    exe, args = program_name(words[0]).lstrip("("), [unquote(w) for w in words[1:]]
    if any(a in ("--version", "--help") for a in args):
        return False
    plain_args = [a for a in args if not a.startswith("-")]

    def rest(skip: int = 0) -> bool:
        tail = words[1 + skip:]
        while tail and tail[0].startswith("-"):
            tail = tail[1:]
        return is_check(tail)

    if exe in ("env", "time", "nice", "sudo", "nohup", "xvfb-run", "winpty", "cross-env", "npx", "bunx"):
        return rest()
    if exe == "timeout":
        return rest(1)
    if exe in ("poetry", "uv", "pipenv", "pdm", "rye", "hatch", "bundle"):
        return bool(args) and args[0] in ("run", "exec") and rest(1)
    if re.fullmatch(r"python[\d.]*|py|\$\{?\w*(python|py)\}?", exe):
        for i, a in enumerate(args):
            if a == "-m":
                return i + 1 < len(args) and (args[i + 1] == "unittest" or is_check(words[i + 2:]))
            if a == "-c" or a == "-":
                return False
            if not a.startswith("-"):
                return a.endswith(".py") and (test_named(re.split(r"[\\/]", a)[-1][:-3]) or "--smoke" in args)
        return False
    if exe in ("npm", "pnpm", "yarn", "bun"):
        tail = list(args)
        while tail and tail[0].startswith("-"):
            tail = tail[2 if tail[0] in ("--prefix", "-C", "--filter", "-w", "--workspace", "--cwd") else 1:]
        if not tail:
            return False
        if tail[0] in ("exec", "dlx"):
            return is_check([w for w in tail[1:] if w != "--"])
        if tail[0] in ("run", "run-script"):
            return len(tail) > 1 and check_script(tail[1])
        if tail[0] in ("install", "i", "add", "remove", "uninstall", "ci", "init", "create", "why", "info", "view"):
            return False
        if exe != "npm" and program_name(tail[0]) in TEST_TOOLS | {"playwright", "cypress", "tsc", "vue-tsc"}:
            return is_check(tail)
        return tail[0] in ("test", "t", "tst") or (exe != "npm" and check_script(tail[0]))
    if exe in TEST_TOOLS:
        return True
    if exe in ("tsc", "vue-tsc"):
        return "--noEmit" in args
    if exe == "playwright":
        return bool(plain_args) and plain_args[0] == "test"
    if exe == "cypress":
        return bool(plain_args) and plain_args[0] == "run"
    if exe == "go":
        return bool(args) and args[0] == "test"
    if exe == "cargo":
        return bool(plain_args) and [a for a in plain_args if not a.startswith("+")][:1] in (["test"], ["clippy"], ["nextest"])
    if exe == "dotnet":
        return bool(args) and args[0] == "test"
    if exe in ("mvn", "mvnw", "gradle", "gradlew"):
        return any(a.split(":")[-1] in ("test", "verify", "check", "integration-test") for a in plain_args)
    if exe in ("make", "just", "task"):
        return any(a == "check" or test_named(a) for a in plain_args if "=" not in a)
    if exe in INTERPRETERS:
        if "-c" in args or "-e" in args or "-Command" in args:
            return False
        if exe == "node" and "--test" in args:
            return True
        script = next((a for a in plain_args if a.lower().endswith(SCRIPT_EXTS)), "")
        return bool(script) and (test_named(re.split(r"[\\/]", script)[-1].rsplit(".", 1)[0]) or "--smoke" in args)
    path = unquote(words[0])
    if "*" in path:
        return False
    if re.search(r"[\\/]", path) or path.lower().endswith(SCRIPT_EXTS):
        stem = re.split(r"[\\/]", path)[-1]
        return test_named(stem.rsplit(".", 1)[0] if stem.lower().endswith(SCRIPT_EXTS) else stem)
    return False


def check_commands(command: str, powershell: bool = False) -> list[str]:
    """The test and check commands inside one shell call, each with the folder change before it."""
    out, cd = [], ""
    for segment in split_command(command, powershell):
        segment = re.sub(r"^(?:\$[\w:]+\s*=\s*|if\s+|then\s+|do\s+|else\s+|[({!]\s*)+", "", segment).rstrip(" )}{")
        segment = re.sub(r"\s+\d?>+$", "", segment)
        words = WORD_RE.findall(segment)
        if not words:
            continue
        if words[0].lower() in CD_WORDS:
            # a variable or a temporary worktree will not be there next time: the command is kept without it
            cd = "" if re.search(r"\$|[\\/]worktrees[\\/]", " ".join(words)) else " ".join(words)
            continue
        if SCRATCH_RE.search(segment) or SCRATCH_RE.search(cd) or not is_check(words):
            continue
        if any("$" in w for w in words[1:]):  # built from shell variables: cannot be run as written
            continue
        clean = redact_command((cd + " && " if cd else "") + " ".join(words))
        if clean and "\n" not in clean:
            out.append(clean if len(clean) <= COMMAND_LIMIT else clean[:COMMAND_LIMIT - 4] + " ...")
    return out


def outcome_of(text: str, is_error: bool) -> str:
    """What a tool result shows. 'passed' and 'failed' only when the output says so."""
    text = text[-20000:]
    if re.search(r"\b[1-9]\d* (?:failed|failing)\b|^# fail [1-9]|^FAILED \(|test result: FAILED|^--- FAIL:|^FAIL\s", text, re.M):
        return "failed"
    if is_error:
        return "ended with an error"
    if "running in background" in text[:200]:
        return "running in background"
    if re.search(r"\b[1-9]\d* (?:passed|passing)\b|^# pass [1-9]|test result: ok\b|^Ran \d+ tests?[\s\S]{0,200}^OK\b|^ok\s+\S+\s+[\d.]+s",
                 text, re.M):
        return "passed"
    return "finished"


def session_tag(cli_id: str) -> str:
    return hashlib.sha1(cli_id.encode("utf-8")).hexdigest()[:8]


def scan_transcript(lines, tag: str, found: dict, seen: set, progress: Progress | None = None) -> None:
    """Add the test runs of one transcript (an iterable of byte lines) to found, a line at a time."""
    pending: dict[str, list] = {}  # tool_use id -> the entries waiting for its result
    for n, line in enumerate(lines):
        if progress and not n % 200:
            progress.check()
        call = b'"tool_use"' in line and (b'"Bash"' in line or b'"PowerShell"' in line) and HINT_RE.search(line)
        result = bool(pending) and b'"tool_result"' in line and any(
            i.decode("utf-8", "replace") in pending for i in RESULT_ID_RE.findall(line))
        if not (call or result):
            continue
        try:
            data = json.loads(line)
            content = data["message"]["content"]
            blocks = [b for b in content if isinstance(b, dict)]
        except (ValueError, KeyError, TypeError):
            continue
        when = str(data.get("timestamp") or "")
        when = when[:16].replace("T", " ") if re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d", when) else ""
        folder = data.get("cwd") if isinstance(data.get("cwd"), str) and data["cwd"].isprintable() else ""
        folder = re.sub(r"[\\/]\.claude[\\/]worktrees[\\/].*$", "", folder)  # record the repository itself
        for b in blocks:
            if b.get("type") == "tool_use" and b.get("name") in ("Bash", "PowerShell") and data.get("type") == "assistant":
                call_id, args = str(b.get("id")), b.get("input")
                command = args.get("command") if isinstance(args, dict) else None
                if call_id in seen or not isinstance(command, str):
                    continue
                for cmd in check_commands(command, b["name"] == "PowerShell"):
                    seen.add(call_id)
                    entry = found.setdefault((cmd, folder), {"cmd": cmd, "folder": folder, "seen": {}, "last": "",
                                                             "result": "no result recorded"})
                    entry["seen"][tag] = entry["seen"].get(tag, 0) + 1
                    newest = when >= entry["last"]
                    if newest:
                        entry["last"], entry["result"] = when, "no result recorded"
                    pending.setdefault(call_id, []).append((entry, when))
            elif b.get("type") == "tool_result" and str(b.get("tool_use_id")) in pending:
                body = b.get("content")
                if isinstance(body, list):
                    body = "\n".join(str(x.get("text", "")) for x in body if isinstance(x, dict))
                body = str(body or "")
                refused = bool(b.get("is_error")) and re.match(
                    r"\s*(The user doesn't want|Permission to use|\[Request interrupted)", body)
                for entry, ran in pending.pop(str(b["tool_use_id"])):
                    if refused:  # never ran
                        entry["seen"][tag] -= 1
                        if not entry["seen"][tag]:
                            del entry["seen"][tag]
                    elif ran == entry["last"]:
                        entry["result"] = outcome_of(body, bool(b.get("is_error")))


def transcript_runs(transcripts: list[Path], progress: Progress | None = None, seen: set | None = None,
                    found: dict | None = None) -> list[dict]:
    """The test runs in these transcripts and their sub-agent logs."""
    seen, found = set() if seen is None else seen, {} if found is None else found
    for t in transcripts:
        root = t.with_suffix("")
        for f in [t] + (sorted(root.rglob("*.jsonl")) if root.is_dir() else []):
            try:
                with open(f, "rb") as fh:
                    scan_transcript(fh, session_tag(t.stem), found, seen, progress)
            except OSError:
                continue
    return [e for e in found.values() if e["seen"]]


# words that pick which tests run or how they are printed, not which suite it is
PICK_FLAGS = {"-k", "-t", "-g", "-run", "--grep", "--testNamePattern", "--test-name-pattern", "--testPathPattern",
              "--testPathPatterns", "--deselect", "--reporter", "--test-reporter", "--tb", "--maxfail"}
QUIET_FLAGS = {"-q", "-v", "-vv", "-x", "-s", "--verbose", "--quiet", "--silent", "--bail", "--runInBand", "--forceExit"}
TEST_FILE_RE = re.compile(r"^(test[_-]).*?(\.\w+)$|^.*?([._](?:test|spec)\.\w+)$")


def general_command(cmd: str) -> tuple[str, tuple]:
    """(the command without the file and test selection, what tells its runner apart from others)."""
    cd, sep, body = cmd.partition(" && ")
    if not sep or cd.split(" ")[0].lower() not in CD_WORDS:
        cd, body = "", cmd
    words = WORD_RE.findall(body)
    if body.endswith(" ..."):  # cut for length: the last word is only part of one
        words = words[:-2]
    while len(words) > 1 and (ENV_RE.match(words[0]) or words[0] in ("env", "time", "timeout") or words[0].isdigit()):
        words = words[1:]
    if not words:
        return cmd, (cmd,)
    exe = program_name(words[0])
    # for an interpreter the first file is the program that runs, not a selection
    script_next = "--test" not in words and (exe in INTERPRETERS or bool(re.fullmatch(r"python[\d.]*|py", exe)))
    out, i, picking = [words[0]], 1, False
    while i < len(words):
        word = unquote(words[i])
        flag = word.split("=", 1)[0]
        i += 1
        if word == "-m" and script_next:
            script_next = False
        elif flag in PICK_FLAGS or (flag == "-m" and "pytest" in map(program_name, out)) \
                or (flag == "--filter" and exe == "dotnet") or (flag == "-p" and "discover" in out):
            i += "=" not in word
            continue
        elif word in QUIET_FLAGS or (word in ("-I", "-B", "-u") and exe.startswith("py")):
            continue
        elif not word.startswith("-"):
            name = re.split(r"[\\/]", word)[-1]
            if picking:  # test classes or names given to a test file
                continue
            if script_next and name.lower().endswith(SCRIPT_EXTS):
                script_next = False
                m = TEST_FILE_RE.match(name)
                if m:
                    pattern = f"{m.group(1)}*{m.group(2)}" if m.group(1) else f"*{m.group(3)}"
                    out.append(word[:len(word) - len(name)] + pattern)
                    picking = True
                    continue
            elif "::" in word or "*" in word or name.lower().endswith(SCRIPT_EXTS + (".tsx", ".jsx", ".go", ".rb")) \
                    or ("unittest" in out and re.fullmatch(r"test_\w+|\w+(\.\w+)+", word)):
                continue
        out.append(words[i - 1])
    while out[-1] == "--":
        out.pop()
    general = (cd + " && " if cd else "") + " ".join(out)
    plain_words = [w for w in out[1:] if not w.startswith("-") and not w.isdigit()]
    program = program_name(out[0])
    if re.fullmatch(r"python[\d.]*|py", program):
        program = "python"
    return general, (cd, program, *plain_words[:2])


def without_missing_folder(entry: dict) -> dict:
    """Drop a leading folder change into a copy of the project that has since been removed."""
    cd, sep, body = entry["cmd"].partition(" && ")
    words = WORD_RE.findall(cd)
    if not sep or len(words) != 2 or words[0].lower() not in CD_WORDS or not os.path.isabs(entry["folder"]):
        return entry
    target = unquote(words[1])
    if target.startswith(("/", "~", "-")) or not os.path.isdir(entry["folder"]) \
            or os.path.isdir(os.path.join(entry["folder"], target)):
        return entry
    return {**entry, "cmd": body}


def merge_commands(*groups: list[dict]) -> list[dict]:
    """One entry per suite and folder: runs of single files or filtered tests are counted under the
    general command, with a few examples. Each group is one view of history: runs add up inside a
    group, and across groups the most seen for each session wins (the same history can come round
    twice). Every runner gets a place before any runner gets a second one."""
    def latest(e: dict) -> tuple:
        return e["last"], e["result"] != "no result recorded"

    def fold(into: dict, e: dict, count) -> None:
        into["variants"].update(e["variants"])
        for tag, n in e["seen"].items():
            into["seen"][tag] = count(n, into["seen"].get(tag, 0))
        if latest(e) > latest(into):
            into["last"], into["result"] = e["last"], e["result"]

    out: dict[tuple, dict] = {}
    for group in groups:
        own: dict[tuple, dict] = {}
        for entry in group:
            general, runner = general_command(entry["cmd"])
            e = {**entry, "seen": dict(entry["seen"]), "cmd": general, "runner": (runner, entry["folder"]),
                 "variants": dict.fromkeys([entry["cmd"], *entry.get("examples", ())])}
            key = (general, entry["folder"])
            if key in own:
                fold(own[key], e, lambda x, y: x + y)
            else:
                own[key] = e
        for key, e in own.items():
            if key in out:
                fold(out[key], e, max)
            else:
                out[key] = e

    def score(e: dict) -> float:  # frequency and recency; does not depend on what else is in the list
        try:
            day = dt.date.fromisoformat(e["last"][:10]).toordinal()
        except ValueError:
            day = 0
        return day + 10 * math.log2(1 + sum(e["seen"].values()))

    def order(e: dict) -> tuple:
        return -score(e), e["cmd"], e["folder"]
    first, extra, runners = [], [], set()
    for e in sorted(out.values(), key=order):
        (extra if e["runner"] in runners else first).append(e)
        runners.add(e["runner"])
    kept = []
    for e in sorted((first + extra)[:RECORD_LIMIT], key=order):
        general, variants = e["cmd"], list(e.pop("variants"))
        del e["runner"]
        if len(variants) == 1:  # only ever run one way: show exactly that
            e["cmd"], e["examples"] = variants[0], []
        else:
            e["examples"] = [v for v in variants if v != general][:3]
        kept.append(e)
    return kept


def project_tests(folder: Path | None) -> tuple[list[str], list[str]]:
    """(suites, CI workflows) seen in a project folder, looking a few levels down."""
    suites: list[str] = []
    ci: list[str] = []
    if folder is None or not folder.is_absolute() or too_broad(folder) or not folder.is_dir():
        return suites, ci
    folder = long_path(folder)
    stack, visited = [(folder, "", 0, "")], 0
    counts: dict[str, int] = {}
    while stack and visited < PROJECT_DIR_LIMIT:
        here, rel, depth, suite = stack.pop()
        visited += 1
        try:
            entries = sorted(os.scandir(here), key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            name, path = e.name, f"{rel}{e.name}"
            try:
                if e.is_symlink():
                    continue
                if e.is_dir():
                    low = name.lower()
                    if low == ".github":
                        stack.append((Path(e.path) / "workflows", path + "/workflows/", PROJECT_DEPTH, ""))
                    elif low not in PROJECT_PRUNE and depth < PROJECT_DEPTH and (not name.startswith(".")):
                        inside = suite or (path if low in ("tests", "test", "__tests__", "spec", "e2e") else "")
                        stack.append((Path(e.path), path + "/", depth + 1, inside))
                    continue
                if suite and name.lower().endswith(SCRIPT_EXTS + (".tsx", ".jsx", ".go", ".rs", ".rb", ".java", ".cs", ".php")) \
                        and name != "__init__.py":
                    counts[suite] = counts.get(suite, 0) + 1
                if name == "package.json" and e.stat().st_size < CHUNK:
                    scripts = json.loads(Path(e.path).read_text(encoding="utf-8-sig", errors="replace")).get("scripts")
                    for key, value in (scripts.items() if isinstance(scripts, dict) else ()):
                        if check_script(key) and isinstance(value, str):
                            clean = redact_command(" ".join(value.split()))
                            if clean:
                                suites.append(f"{path}: script `{key}` = `{clean[:120]}`")
                elif re.match(r"(pytest\.ini|tox\.ini|noxfile\.py|conftest\.py|\.rspec|phpunit\.xml(\.dist)?|\.mocharc(\.\w+)?"
                              r"|(vitest|jest|playwright|cypress)\.config\.\w+)$", name):
                    suites.append(f"config file {path}")
                elif name == "pyproject.toml":
                    with open(e.path, "rb") as fh:
                        if b"[tool.pytest" in fh.read(1 << 16):
                            suites.append(f"pytest settings in {path}")
                elif rel.endswith(".github/workflows/") and name.endswith((".yml", ".yaml")) or (
                        not rel and name in (".gitlab-ci.yml", "azure-pipelines.yml")):
                    text = Path(e.path).read_text(encoding="utf-8", errors="replace")[:1 << 18]
                    runs = []
                    for line in text.splitlines():
                        cmd = re.sub(r"^\s*(?:-\s+)?(?:run:|script:)?\s*(?:-\s+)?", "", line).strip()
                        runs += check_commands(cmd) if cmd and not cmd.startswith(("name:", "#")) else []
                    if runs:
                        ci.append(f"{path} runs " + ", ".join(f"`{c}`" for c in list(dict.fromkeys(runs))[:6]))
            except (OSError, ValueError, AttributeError):
                continue
    suites += [f"test folder {d}/ ({n} file(s))" for d, n in counts.items()]
    return sorted(suites)[:40], sorted(ci)[:10]


def render_block(record: dict, date: str) -> str:
    lines = [BEGIN_MARK, "# Testing record", "",
             f"Generated by Claude Handoff from session history on {date}.",
             "These were in routine use. Run the relevant ones before calling work done, extend them with each",
             "feature, and confirm a command still exists before relying on it."]
    for head, items in (("Suites found in the project folder", record["suites"]), ("CI", record["ci"])):
        if items:
            lines += ["", f"## {head}"] + [f"- {x}" for x in items]
    if record["commands"]:
        lines += ["", "## Commands used"]
        for e in record["commands"]:
            seen = " ".join(f"{t}x{n}" for t, n in sorted(e["seen"].items()))
            lines += [f"- `{e['cmd']}`", f"  in `{e['folder']}`; runs: {sum(e['seen'].values())}; "
                      f"last: {e['last'] or 'unknown'}; {e['result']}; seen: {seen}"]
            lines += [f"  e.g. `{x}`" for x in e.get("examples", ())]
    return "\n".join(lines + [END_MARK])


def parse_note(text: str) -> tuple[dict, str, str]:
    """(what the generated block holds, the text before it, the text after it)."""
    record = {"commands": [], "suites": [], "ci": []}
    start = end = -1
    begins = [m.start() for m in re.finditer(rf"^{BEGIN_MARK}[ \t]*$", text, re.M)]
    for m in re.finditer(rf"^{END_MARK}[ \t]*$", text, re.M):
        if any(b < m.start() for b in begins):
            start, end = max(b for b in begins if b < m.start()), m.start()
            break
    if start < 0:
        return record, text, ""
    section, cmd = "", None
    for line in text[start:end].splitlines():
        if line.startswith("## "):
            section = {"## Suites found in the project folder": "suites", "## CI": "ci",
                       "## Commands used": "commands"}.get(line, "")
        elif section in ("suites", "ci") and line.startswith("- "):
            record[section].append(line[2:])
        elif section == "commands":
            m = re.match(r"  e\.g\. `(.*)`$", line)
            if m:
                if record["commands"]:
                    record["commands"][-1]["examples"].append(m.group(1))
                continue
            m = re.match(r"- `(.*)`$", line)
            if m:
                cmd = m.group(1)
                continue
            m = re.match(r"  in `(.*)`; runs: \d+; last: ([\d :-]+|unknown); ([a-z ]+); "
                         r"seen: ([0-9a-f]{8}x\d+(?: [0-9a-f]{8}x\d+)*)$", line)
            if m and cmd:
                record["commands"].append({"cmd": cmd, "folder": m.group(1), "examples": [],
                                           "last": "" if m.group(2) == "unknown" else m.group(2), "result": m.group(3),
                                           "seen": {t: int(n) for t, n in (x.split("x") for x in m.group(4).split())}})
                cmd = None
    return record, text[:start], text[end + len(END_MARK):]


def clean_record(data) -> dict:
    """A record read from a zip: only well-formed, single-line, secret-free values are kept."""
    def line(v, limit: int = 400) -> bool:
        return isinstance(v, str) and 0 < len(v) <= limit and v.isprintable() and "<!--" not in v
    data = data if isinstance(data, dict) else {}
    out = {"commands": [], "suites": [], "ci": []}
    for key in ("suites", "ci"):
        out[key] = [v for v in (data.get(key) or []) if line(v, 900) and redact_command(v) == v][:40]
    for e in data.get("commands") or []:
        try:
            cmd = redact_command(e["cmd"]) if line(e["cmd"], COMMAND_LIMIT) else None
            seen = {t: int(n) for t, n in e["seen"].items() if re.fullmatch(r"[0-9a-f]{8}", t) and int(n) > 0}
            if cmd and seen and (e["folder"] == "" or line(e["folder"])):
                examples = [redact_command(x) for x in (e.get("examples") or [])[:3] if line(x, COMMAND_LIMIT)]
                out["commands"].append({"cmd": cmd, "folder": e["folder"], "seen": seen,
                                        "examples": [x for x in examples if x], "result": e["result"]
                                        if e["result"] in RESULTS else "finished", "last": e["last"]
                                        if re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", str(e["last"])) else ""})
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return out


def remap_text(text: str, pm: PathMap) -> str:
    """Rewrite folders from the other PC wherever they appear inside a command."""
    if pm.identity:
        return text
    pairs = []
    for old, new, nocase in pm.rules:
        pairs.append((old, new, nocase))
        if "\\" in old:
            pairs.append((old.replace("\\", "/"), new.replace("\\", "/"), nocase))
    done: list[str] = []

    def hold(new: str) -> str:  # held aside so that a later rule cannot rewrite it again
        done.append(new)
        return f"\x00{len(done) - 1}\x00"
    for old, new, nocase in pairs:
        text = re.sub(re.escape(old) + r"(?=$|[\\/\s\"';&|`)])", lambda _m: hold(new), text,
                      flags=re.I if nocase else 0)
    return re.sub("\x00(\\d+)\x00", lambda m: done[int(m.group(1))], text)


def remap_record(record: dict, pm: PathMap) -> dict:
    return {**record, "commands": [{**e, "cmd": remap_text(e["cmd"], pm), "folder": pm.map(e["folder"]),
                                    "examples": [remap_text(x, pm) for x in e.get("examples", ())]}
                                   for e in record["commands"]]}


def memory_home(projects: Path, config_dir: Path, folder: str) -> tuple[Path, bool]:
    """Where Claude keeps memory for a folder on this PC, and whether the settings chose it."""
    override = settings_memory_dir(Path(plain(config_dir)), folder)
    if override:
        return long_path(override), True
    root = git_root(Path(folder)) if os.path.isabs(folder) else None
    return projects / encode_project_dir(str(root) if root else folder) / "memory", False


def project_folder(cwd: str) -> Path | None:
    """The folder whose tests belong with a working folder: its repository, if it has one."""
    if not cwd or not os.path.isabs(cwd):
        return None
    return git_root(Path(cwd)) or Path(cwd)


def folder_name(folder) -> str:
    return (path_parts(str(folder)) or ["(unknown folder)"])[-1]


def write_record(journal: Journal, mem_dir: Path, records: list[dict], folder: Path | None,
                 notes: list[str], log) -> bool:
    """Merge records into the project's testing note and point MEMORY.md at it. True if there is one.

    notes are testing notes brought from another PC. Lines outside the generated block are kept,
    and nothing is written when only the date would change."""
    path = mem_dir / RECORD_NAME
    old = path.read_bytes().decode("utf-8", "surrogateescape").replace("\r\n", "\n") if path.is_file() else ""
    have, before, after = parse_note(old)
    incoming = [parse_note(n) for n in notes]
    records = [clean_record(r) for r, _, _ in incoming] + records
    local_suites, local_ci = project_tests(folder)
    record = {"commands": merge_commands(have["commands"], *[r["commands"] for r in records])}
    for key, local in (("suites", local_suites), ("ci", local_ci)):
        record[key] = local or list(dict.fromkeys(x for r in records for x in r[key])) or have[key]
    name = folder_name(folder or mem_dir.parent)
    if not any(record.values()):
        log(f"  testing record for {name}: no tests or checks found, nothing written")
        return path.is_file()
    if not old:
        before = ("---\nname: testing-handoff\ndescription: Test suites and check commands this project relies on, "
                  "and how they last went\nmetadata:\n  type: project\n---\n\n")
        after = "\n"
    elif before == old:  # no generated block yet
        before, after = old.rstrip("\n") + "\n\n", "\n"
    block = render_block(record, dt.date.today().isoformat())
    text = before + block + after
    known = {x.strip() for x in text.splitlines()}
    for _, pre, post in incoming:  # what a person or Claude added on the other PC
        pre = re.sub(r"\A---\n.*?\n---\n", "", pre, flags=re.S)
        extra = [x for x in (pre + "\n" + post).splitlines() if x.strip() and x.strip() not in known]
        if extra:
            text = text.rstrip("\n") + "\n\n" + "\n".join(extra) + "\n"
            known.update(x.strip() for x in extra)

    def undated(t: str) -> str:
        return re.sub(r"(from session history on )\d{4}-\d\d-\d\d", r"\1", t)
    verb = "would be " if journal.dry_run else ""
    if undated(text) != undated(old):
        if path.is_file() and b"\r\n" in path.read_bytes():
            text = text.replace("\n", "\r\n")
        journal.write(path, text.encode("utf-8", "surrogateescape"), "testing record")
        log(f"  testing record for {name}: {len(record['commands'])} command(s), {len(record['suites'])} suite line(s) "
            f"{verb}saved to memory")
    else:
        log(f"  testing record for {name}: already up to date")
    index = mem_dir / "MEMORY.md"
    listed = index.read_bytes() if index.is_file() else b""
    if f"({RECORD_NAME})".encode() not in listed:
        line = RECORD_LINE.encode("utf-8")
        journal.write(index, merge_memory_index(listed, line) if listed else line + b"\n", "testing record")
    return True


def session_record(sessions: list[Session], progress: Progress | None = None) -> dict:
    """The testing record of conversations that share a project."""
    commands = transcript_runs([t for s in sessions for t in s.all_transcripts], progress)
    commands = [without_missing_folder(e) for e in commands]
    folder = project_folder(sessions[0].cwd)
    suites, ci = project_tests(folder)
    return {"commands": merge_commands(commands), "suites": suites, "ci": ci}


def save_testing(sessions: list[Session], journal: Journal, log, progress: Progress | None = None) -> bool:
    """After a copy on this PC: keep the testing record in the shared project memory.
    A failure here is logged and never fails the copy."""
    groups: dict[Path, list[Session]] = {}
    found = False
    for s in sessions:
        if s.transcript is None:
            continue
        try:
            projects = s.transcript.parent.parent
            mem_dir, _ = memory_home(projects, Path(plain(projects)).parent, s.cwd or str(s.transcript.parent))
            groups.setdefault(mem_dir, []).append(s)
        except (ValueError, OSError) as exc:
            log(f"  testing record for {s.title}: not made ({exc})")
    for mem_dir, group in groups.items():
        name = folder_name(project_folder(group[0].cwd) or group[0].cwd)
        if progress:
            progress.item = f"Looking for the tests run in {name}"
        try:
            record = session_record(group, progress)
            found |= write_record(journal, mem_dir, [record], project_folder(group[0].cwd), [], log)
        except Cancelled:
            raise
        except Exception as exc:  # never at the cost of the move itself
            log(f"  testing record for {name}: not made ({exc})")
            log_exception("testing record", exc)
    return found


# -------------------------------------------------------------------- export

WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def safe_rel(rel: str) -> bool:
    """True if a relative path from a zip is safe to create on any OS."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel or len(rel) > 400:
        return False
    for part in rel.split("/"):
        if part in ("", ".", "..") or part.endswith((" ", ".")) or re.search(r'[<>:"|?*\x00-\x1f]', part):
            return False
        if part.split(".")[0].upper() in WINDOWS_RESERVED:
            return False
    return True


def last_ts(raw: bytes) -> str:
    found = TS_RE.findall(raw[-(1 << 20):]) or TS_RE.findall(raw)
    return max(found).decode() if found else ""


def file_last_ts(path: Path, limit: int | None = None) -> str:
    """The latest message time in a transcript (looking only at its first limit bytes, if given)."""
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            size = size if limit is None else min(size, limit)
            fh.seek(max(0, size - CHUNK))
            found = TS_RE.findall(fh.read(min(CHUNK, size)))
            if not found and size > CHUNK:  # the last line alone is over a megabyte: scan it all, a piece at a time
                fh.seek(0)
                left, carry = size, b""
                while left > 0:
                    block = fh.read(min(CHUNK, left))
                    if not block:
                        break
                    left -= len(block)
                    found += TS_RE.findall(carry + block)
                    carry = block[-64:]
        return max(found).decode() if found else ""
    except OSError:
        return ""


def stable_size(path: Path, whole_lines_only: bool = False) -> int:
    """How many bytes of a file to export. Claude may be adding to a transcript at this very
    moment, so nothing written after this call is read, and with whole_lines_only the cut is
    made after the last complete line."""
    size = path.stat().st_size
    if not whole_lines_only:
        return size
    with open(path, "rb") as fh:
        end = size
        while end > 0:
            start = max(0, end - CHUNK)
            fh.seek(start)
            pos = fh.read(end - start).rfind(b"\n")
            if pos >= 0:
                return start + pos + 1
            end = start
    return 0


def transcript_cwd(path: Path, raw: bytes, record_cwd: str) -> str:
    """The working folder a transcript is filed under."""
    def matches(cwd: str) -> bool:
        try:
            return encode_project_dir(cwd) == path.parent.name
        except ValueError:
            return False
    if matches(record_cwd):
        return record_cwd
    for m in set(CWD_RE.findall(raw[: 4 << 20])):
        try:
            cwd = json.loads(m)
        except ValueError:
            continue
        if matches(cwd):
            return cwd
    return record_cwd


def sidecar_files(transcript: Path) -> list[Path]:
    root = transcript.with_suffix("")
    return sorted(f for f in root.rglob("*") if f.is_file()) if root.is_dir() else []


def estimate_size(sessions: list[Session], include_extras: bool, cache: dict | None = None) -> int:
    """Bytes an export will read. Pass a dict as cache to avoid re-walking big folders."""
    cache = {} if cache is None else cache
    total = 0
    for s in {s.session_id: s for s in sessions}.values():
        for t in s.all_transcripts:
            try:
                total += t.stat().st_size + s.path.stat().st_size
                if include_extras:
                    if t not in cache:
                        cache[t] = sum(f.stat().st_size for f in sidecar_files(t))
                    total += cache[t]
            except OSError:
                pass
    return total


def export_bundle(sessions: list[Session], dest, *, include_extras: bool = True,
                  include_memory: bool = True, log=print, progress: Progress | None = None,
                  config_dir: Path | None = None) -> dict:
    """Write the chosen conversations to a zip that another PC can import."""
    progress = progress or Progress()
    chosen: dict[str, Session] = {}
    for s in sessions:
        if s.transcript is None:
            log(f"SKIP  {s.title} - its transcript file was not found.")
        elif not SESSION_ID_RE.match(s.session_id):
            log(f"SKIP  {s.title} - unexpected session id.")
        elif s.session_id not in chosen or s.stamp > chosen[s.session_id].stamp:
            chosen[s.session_id] = s
    if not chosen:
        raise ValueError("None of the chosen conversations can be exported.")
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".part")
    files: dict[str, dict] = {}
    out_sessions, memory, memory_seen = [], [], set()
    progress.begin("Measuring what to export")
    ordered = sorted(chosen.values(), key=lambda s: s.activity, reverse=True)
    total = estimate_size(ordered, include_extras)
    config_dir = Path(config_dir) if config_dir else default_projects_dir().parent
    context, groups, left_out, outside, plugins = [], [], {}, [], []
    if include_memory:
        progress.item = "Looking for instructions, skills and memory"
        cwds: list[str] = []
        for s in ordered:
            heads = [s.cwd]
            for t in s.all_transcripts:
                with contextlib.suppress(OSError), open(t, "rb") as fh:
                    heads.append(transcript_cwd(t, fh.read(CHUNK), s.cwd))
            cwds += [c for c in dict.fromkeys(heads) if c and c not in cwds]
        groups = gather_context(cwds, config_dir, left_out)
        outside, plugins = external_imports(groups, config_dir), installed_plugins(config_dir)
        for g in groups:
            for _, f in g["files"]:
                with contextlib.suppress(OSError):
                    total += f.stat().st_size
    progress.begin(f"Writing {dest.name}", total)
    skipped: list[str] = []
    try:
        with open(tmp, "wb") as disk, zipfile.ZipFile(disk, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            def add(name: str, source, limit: int | None = None) -> None:
                """Stream bytes or a file into the zip, recording size and checksum."""
                if isinstance(source, (bytes, bytearray)):
                    expected = len(source)
                elif limit is not None:
                    expected = limit
                else:
                    try:
                        expected = limit = stable_size(source)
                    except OSError as exc:
                        raise SourceUnreadable(str(exc)) from None
                digest, size = hashlib.sha256(), 0
                chunks = iter_chunks(source, limit)
                first = next(chunks, b"")  # fail on an unreadable file before the zip entry is opened
                with zf.open(name, "w", force_zip64=expected >= (1 << 30)) as out:
                    while first:
                        out.write(first)
                        digest.update(first)
                        size += len(first)
                        progress.advance(len(first))
                        first = next(chunks, b"")
                files[name] = {"sha256": digest.hexdigest(), "size": size}

            def add_learned(name: str, f: Path, what: str) -> bool:
                """add_optional, also noting when the file last changed."""
                if not safe_rel(name):  # with its prefix too long: the whole zip would be refused
                    log(f"  left out {what} (its path is too long to move)")
                    return False
                try:
                    mtime = f.stat().st_mtime
                except OSError as exc:
                    log(f"  left out {what} (could not be read: {exc})")
                    return False
                if not add_optional(name, f, what):
                    return False
                files[name]["mtime"] = mtime
                return True

            def add_memory(cwd: str, mem_dir: Path, for_cwd: str | None = None, notes_only: bool = False) -> None:
                if cwd in memory_seen or not mem_dir.is_dir():
                    return
                memory_seen.add(cwd)
                prefix, rels = f"memory/{len(memory)}", []
                for rel, f in walk_files(long_path(mem_dir), long_path(mem_dir), left_out):
                    if (not notes_only or rel.endswith(".md")) and add_learned(f"{prefix}/{rel}", f, f"memory note {rel}"):
                        rels.append(rel)
                if rels:
                    memory.append({"cwd": cwd, "prefix": prefix, "files": rels,
                                   **({"for": for_cwd} if for_cwd else {})})

            def add_optional(name: str, f: Path, what: str) -> bool:
                try:
                    add(name, f)
                    return True
                except (SourceUnreadable, FileNotFoundError) as exc:
                    files.pop(name, None)
                    log(f"  left out {what} (could not be read: {exc})")
                    return False

            def export_one(s: Session) -> dict:
                base = f"sessions/{s.session_id}"
                add(f"{base}/record.json", encode(s.data))
                transcripts = []
                for i, t in enumerate(s.all_transcripts):
                    try:
                        limit = stable_size(t, whole_lines_only=True)  # never ship a half-written last line
                        with open(t, "rb") as fh:
                            head = fh.read(min(limit, 4 << 20))
                    except OSError as exc:
                        raise SourceUnreadable(str(exc)) from None
                    cwd = transcript_cwd(t, head, s.cwd)
                    add(f"{base}/{t.stem}.jsonl", t, limit)
                    side = []
                    if include_extras:
                        root = t.with_suffix("")
                        for f in sidecar_files(t):
                            rel = f.relative_to(root).as_posix()
                            if not safe_rel(rel):
                                log(f"  left out {rel} (file name cannot be used on every OS)")
                            elif add_optional(f"{base}/{t.stem}/{rel}", f, rel):
                                side.append(rel)
                    transcripts.append({"cliId": t.stem, "cwd": cwd, "primary": i == 0, "file": f"{base}/{t.stem}.jsonl",
                                        "lastTimestamp": file_last_ts(t, limit), "sidecar": side})
                    if include_memory:
                        override = settings_memory_dir(config_dir, cwd)
                        if override:  # a folder named in settings may hold anything: take the notes only
                            add_memory(cwd, override, notes_only=True)
                        else:
                            add_memory(cwd, t.parent / "memory")
                            for real, mem_dir in related_memory(cwd, t.parent.parent):
                                add_memory(real, mem_dir, cwd)
                return {"sessionId": s.session_id, "title": s.title, "cwd": s.cwd, "activity": s.activity,
                        "stamp": s.stamp, "turns": s.data.get("completedTurns"), "model": s.data.get("model"),
                        "record": f"{base}/record.json", "transcripts": transcripts}

            for n, s in enumerate(ordered, 1):
                progress.item = f"Conversation {n} of {len(ordered)}: {s.title}"
                try:
                    out_sessions.append(export_one(s))
                except SourceUnreadable as exc:  # one unreadable conversation must not sink the rest
                    skipped.append(s.title)
                    log(f"FAILED    {s.title} - its transcript could not be read ({exc})")
                    continue
                log(f"EXPORTED  {s.title}")
            if not out_sessions:
                raise ValueError("None of the chosen conversations could be read.")
            testing: list[dict] = []
            if include_memory:
                exported = {s["sessionId"] for s in out_sessions}
                grouped: dict[str, list[Session]] = {}
                for s in ordered:
                    if s.session_id in exported and s.cwd:
                        grouped.setdefault(str(project_folder(s.cwd) or s.cwd), []).append(s)
                for root, group in grouped.items():
                    progress.item = f"Looking for the tests run in {folder_name(root)}"
                    try:
                        record = session_record(group, progress)
                    except Cancelled:
                        raise
                    except Exception as exc:  # never at the cost of the export itself
                        log(f"  testing record for {folder_name(root)}: not made ({exc})")
                        log_exception("testing record", exc)
                        continue
                    if not any(record.values()):
                        log(f"  testing record for {folder_name(root)}: no tests or checks found")
                        continue
                    name = f"testing/{len(testing)}.json"
                    add(name, encode(record))
                    cwds = list(dict.fromkeys(s.cwd for s in group))
                    testing.append({"cwd": root, "cwds": cwds, "name": name})
                    log(f"  testing record for {folder_name(root)}: {len(record['commands'])} command(s), "
                        f"{len(record['suites'])} suite line(s) added to the zip")
            projects_seen = 0
            for g in groups:
                if g["scope"] == "user":
                    prefix = "context/user"
                else:
                    prefix, projects_seen = f"context/project/{projects_seen}", projects_seen + 1
                progress.item = "Instructions, skills and memory"
                rels = [rel for rel, f in g["files"] if add_learned(f"{prefix}/{rel}", f, rel)]
                if rels:
                    context.append({**g, "prefix": prefix, "files": rels})
            if include_memory:
                log(f"Included what Claude learned: {sum(len(m['files']) for m in memory)} project memory note(s), "
                    f"{sum(len(c['files']) for c in context)} instruction, skill and other file(s).")
            if left_out:
                log(f"Left out on purpose ({sum(left_out.values())}): "
                    + "; ".join(f"{n} {why}" for why, n in sorted(left_out.items())))
            for path in outside:
                log(f"  NOT included, move by hand (imported with @ from outside the project): {path}")
            progress.begin("Finishing: writing the index and making sure everything is on the drive")
            progress.item = "This can take a while on a USB stick. Do not remove the drive yet."
            manifest = {"format": BUNDLE_FORMAT, "version": BUNDLE_VERSION, "claudely": __version__,
                        "created": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                        "platform": sys.platform, "home": str(Path.home()),
                        "sessions": out_sessions, "memory": memory, "context": context,
                        "externalImports": outside, "plugins": plugins, "files": files}
            if include_memory:
                manifest["testing"] = testing
            zf.writestr(MANIFEST_NAME, json.dumps(manifest, indent=1))
            zf.close()
            disk.flush()
            os.fsync(disk.fileno())  # the data is on the drive itself, not just queued by Windows
        try:
            Bundle(tmp).close()  # the finished file must open as a valid export before it gets its name
        except ValueError as exc:
            raise OSError(f"The zip did not read back correctly after writing ({exc}). The drive may be faulty.") from None
        retry(os.replace, tmp, dest)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()
    size = dest.stat().st_size
    log(f"Saved {len(out_sessions)} conversation(s) to {dest} ({fmt_size(size)}).")
    return {"sessions": len(out_sessions), "size": size, "path": dest, "skipped": skipped}


# -------------------------------------------------------------------- import

class Bundle:
    """A Claude Handoff export zip, checked before anything is read from it."""

    def __init__(self, path):
        self.path = Path(path)
        try:
            self.zf = zipfile.ZipFile(self.path)
            manifest = json.loads(self.zf.read(MANIFEST_NAME))
        except (zipfile.BadZipFile, OSError) as exc:
            raise ValueError(f"{self.path.name} is not a readable zip file ({exc}).") from None
        except (KeyError, ValueError):
            raise ValueError(f"{self.path.name} is not a Claude Handoff export.") from None
        if not isinstance(manifest, dict) or manifest.get("format") != BUNDLE_FORMAT:
            raise ValueError(f"{self.path.name} is not a Claude Handoff export.")
        if int(manifest.get("version", 0)) > BUNDLE_VERSION:
            raise ValueError("This export was made by a newer Claude Handoff. Update Claude Handoff on this PC first.")
        self.manifest = manifest
        self.files: dict = manifest.get("files") or {}
        self.sessions: list[dict] = manifest.get("sessions") or []
        self.memory: list[dict] = manifest.get("memory") or []
        self.context: list[dict] = manifest.get("context") or []
        self.testing: list[dict] | None = manifest.get("testing")  # None: a zip from before 2.6

        def names(key: str) -> list[str]:
            value = manifest.get(key)
            return [v for v in value if isinstance(v, str) and v.isprintable()] if isinstance(value, list) else []
        self.plugins = [v for v in names("plugins") if PLUGIN_RE.match(v)]
        self.external_imports = names("externalImports")
        try:
            self._validate()
        except (KeyError, TypeError, AttributeError):
            self.zf.close()
            raise ValueError(f"{self.path.name} has a damaged or altered manifest.") from None
        except ValueError:
            self.zf.close()
            raise

    def _validate(self) -> None:
        infos = {i.filename: i for i in self.zf.infolist()}
        if sum(i.file_size for i in infos.values()) > MAX_BUNDLE_BYTES:
            raise ValueError("The zip is larger than Claude Handoff will unpack.")

        def need(name: str) -> None:
            if not safe_rel(name) or name not in self.files:
                raise ValueError(f"The zip lists a file it should not: {name!r}")
            if name not in infos or infos[name].file_size != self.files[name]["size"]:
                raise ValueError(f"The zip is missing or has altered {name!r}")

        for s in self.sessions:
            if not SESSION_ID_RE.match(s["sessionId"]):
                raise ValueError("The zip contains an invalid session id.")
            need(s["record"])
            if sum(1 for t in s["transcripts"] if t.get("primary")) != 1:
                raise ValueError(f"'{s.get('title')}' has no main transcript in the zip.")
            for t in s["transcripts"]:
                if not UUID_RE.match(t["cliId"]) or not isinstance(t["cwd"], str):
                    raise ValueError("The zip contains an invalid transcript entry.")
                need(t["file"])
                for rel in t["sidecar"]:
                    need(f"sessions/{s['sessionId']}/{t['cliId']}/{rel}")
        for m in self.memory:
            if not isinstance(m["cwd"], str) or not isinstance(m.get("for", ""), str):
                raise ValueError("The zip contains an invalid memory entry.")
            for rel in m["files"]:
                need(f"{m['prefix']}/{rel}")
        for r in self.testing or []:
            if not (re.match(r"^testing/\d+\.json$", r["name"]) and isinstance(r["cwd"], str)
                    and all(isinstance(c, str) for c in r["cwds"]) and r["cwds"]):
                raise ValueError("The zip contains an invalid testing record entry.")
            need(r["name"])
        for c in self.context:
            scope = c["scope"]
            if not re.match(r"^context/user$" if scope == "user" else r"^context/project/\d+$", c["prefix"]):
                raise ValueError("The zip contains an invalid context entry.")
            if scope == "project" and (not isinstance(c["cwd"], str) or (
                    "for" in c and relation(c["cwd"], c["for"]) not in ("parent", "sibling"))):
                raise ValueError("The zip contains an invalid context entry.")
            for rel in c["files"]:
                if not context_kind(scope, rel):
                    raise ValueError(f"The zip lists a file it should not: {rel!r}")
                need(f"{c['prefix']}/{rel}")

    progress: Progress | None = None  # set while an import is running

    def stream(self, name: str, counted: bool = True):
        """Yield a file from the zip a megabyte at a time. The checksum is verified at the
        end, so a damaged file raises before whoever is reading it sees it as complete."""
        digest = hashlib.sha256()
        try:
            with self.zf.open(name) as fh:
                while True:
                    chunk = fh.read(CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    if counted and self.progress:
                        self.progress.advance(len(chunk))
                    yield chunk
        except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
            raise ValueError(f"{name} in the zip is damaged ({exc}).") from None
        if digest.hexdigest() != self.files[name]["sha256"]:
            raise ValueError(f"{name} in the zip is damaged (checksum mismatch).")

    def read(self, name: str) -> bytes:
        """A whole file from the zip, for the small ones (sidebar records, memory notes)."""
        return b"".join(self.stream(name))

    def source(self, name: str, transform=None):
        """A re-readable source for Journal.put. transform, if given, edits the content a
        block of whole lines at a time. Progress counts the first read only."""
        reads = []

        def chunks():
            reads.append(1)
            raw = self.stream(name, counted=len(reads) == 1)
            return raw if transform is None else (transform(block) for block in whole_lines(raw))
        return chunks

    def skip(self, name: str) -> None:
        """Count a file that did not need to be read as done."""
        if self.progress:
            self.progress.advance(self.files[name]["size"])

    def size_of(self, session_ids=None, include_memory: bool = True) -> int:
        """Bytes an import of these conversations will work through."""
        total = 0
        for s in self.sessions:
            if session_ids is None or s["sessionId"] in session_ids:
                total += self.files[s["record"]]["size"]
                for t in s["transcripts"]:
                    total += self.files[t["file"]]["size"]
                    total += sum(self.files[f"sessions/{s['sessionId']}/{t['cliId']}/{rel}"]["size"] for rel in t["sidecar"])
        if include_memory:
            total += sum(self.files[f"{m['prefix']}/{rel}"]["size"]
                         for m in self.memory + self.context for rel in m["files"])
            total += sum(self.files[r["name"]]["size"] for r in self.testing or [])
        return total

    def folders(self, session_ids=None) -> list[str]:
        """Distinct working folders used by the given conversations."""
        out: list[str] = []
        for s in self.sessions:
            if session_ids is None or s["sessionId"] in session_ids:
                for cwd in [s["cwd"]] + [t["cwd"] for t in s["transcripts"]]:
                    if cwd and cwd not in out:
                        out.append(cwd)
        return out

    def local_status(self, s: dict, local: dict[str, Path]) -> str:
        t = next(t for t in s["transcripts"] if t.get("primary"))
        existing = local.get(t["cliId"])
        if existing is None:
            return "New on this PC"
        mine, theirs = file_last_ts(existing), t.get("lastTimestamp") or ""
        return "Same as this PC" if mine == theirs else ("Zip is newer" if theirs > mine else "This PC is NEWER")

    def close(self) -> None:
        self.zf.close()


def replace_ids(v, ids: dict[str, str]):
    if isinstance(v, str):
        for old, new in ids.items():
            if old in v:
                v = v.replace(old, new)
        return v
    if isinstance(v, list):
        return [replace_ids(x, ids) for x in v]
    if isinstance(v, dict):
        return {k: replace_ids(x, ids) for k, x in v.items()}
    return v


def keep_original_time(path: Path, iso: str | None) -> None:
    """Date an imported transcript by its last message, so lists still sort by real activity."""
    try:
        when = dt.datetime.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp()
        os.utime(path, (when, when))
    except (ValueError, OSError):
        pass


def merge_memory_index(existing: bytes, incoming: bytes) -> bytes:
    """Add the index lines the local MEMORY.md does not already have."""
    have = {line.strip() for line in existing.splitlines()}
    extra = [line for line in incoming.splitlines() if line.strip() and line.strip() not in have]
    if not extra:
        return existing
    return existing.rstrip(b"\r\n") + b"\n" + b"\n".join(extra) + b"\n"


def import_bundle(bundle: Bundle, session_ids, targets: list[Account], folder_map: dict[str, str], *,
                  projects_dirs: list[Path], policy: str = "newest", include_memory: bool = True,
                  use_target_connectors: bool = True, dry_run: bool = False, log=print,
                  progress: Progress | None = None) -> int:
    """Bring conversations from a zip onto this PC. Returns how many were imported."""
    if policy not in POLICIES:
        raise ValueError(f"Unknown conflict policy {policy!r}.")
    if len(targets) != 1:
        raise ValueError("Choose exactly one account to import into; a move goes to one account at a time.")
    progress = progress or Progress()
    projects = long_path(projects_dirs[0])
    local = index_transcripts(projects_dirs)
    pm = PathMap(folder_map)
    would = "WOULD " if dry_run else ""
    done, used_cwds, handoff, tested, imported = 0, set(), False, False, []
    wanted = [s for s in bundle.sessions if session_ids is None or s["sessionId"] in session_ids]
    total = bundle.size_of({s["sessionId"] for s in wanted}, include_memory)
    if not dry_run:
        _, free = volume_info(projects)
        if 0 <= free < total + (64 << 20):
            raise ValueError(f"Not enough free space on {plain(projects.anchor)} for this import: it can need up to "
                             f"{fmt_size(total)} and {fmt_size(free)} is free. Free up space, or import fewer "
                             "conversations at a time.")
    journal = Journal(f"import of {bundle.path.name}", dry_run)
    progress.begin(("Checking " if dry_run else "Importing ") + bundle.path.name, total)
    bundle.progress = progress
    try:
        for n, sess in enumerate(wanted, 1):
            title = sess.get("title") or "(untitled)"
            progress.item = f"Conversation {n} of {len(wanted)}: {title}"
            try:
                notes = _import_one(bundle, sess, targets, pm, projects, local, journal, policy,
                                    use_target_connectors)
            except (ValueError, OSError) as exc:
                log(f"FAILED    {title} - {exc}")
                continue
            used_cwds.update([sess["cwd"]] + [t["cwd"] for t in sess["transcripts"]])
            done += 1
            imported.append(sess)
            log(f"{would}IMPORT{'' if dry_run else 'ED'}  {title}" + "".join(f"\n            - {n}" for n in notes))
        if include_memory:
            progress.item = "Memory, instructions and skills"
            handoff, tested = _import_learned(bundle, imported, used_cwds, pm, projects,
                                              long_path(Path(projects_dirs[0]).parent), journal, log)
    except Cancelled:
        log(f"Stopped after {done} conversation(s). Use Undo last change to remove what was imported so far.")
        raise
    finally:
        bundle.progress = None
        journal.commit(log)
    log(f"{'Would import' if dry_run else 'Imported'} {done} conversation(s) into {short_name(targets[0], load_names())}.")
    if (handoff or tested) and not dry_run:
        log(f'Start the new session with: "{START_PROMPT}"')
    return done


def _import_one(bundle: Bundle, sess: dict, targets: list[Account], pm: PathMap, projects: Path,
                local: dict[str, Path], journal: Journal, policy: str, use_target_connectors: bool) -> list[str]:
    title = sess.get("title") or "(untitled)"
    notes: list[str] = []
    record = pm.remap_obj(json.loads(bundle.read(sess["record"])))
    sid, ids = sess["sessionId"], {}
    if policy == "copy":
        ids = {t["cliId"]: str(uuid.uuid4()) for t in sess["transcripts"]}
        sid = "local_" + str(uuid.uuid4())
        record = replace_ids(record, ids)
        record["sessionId"] = sid
        record["title"] = (record.get("title") or "Untitled") + " (imported copy)"
        for k in LINEAGE_KEYS:
            record.pop(k, None)
        notes.append("imported as a separate copy with new ids")

    for cwd in bundle.folders({sess["sessionId"]}):
        new = Path(pm.map(cwd))
        encode_project_dir(str(new))  # fail early if the path cannot be indexed
        if journal.mkdir(new):
            notes.append(f"{'would create' if journal.dry_run else 'created'} empty folder {new} - put the project files there")

    swaps = [(old.encode(), new.encode()) for old, new in ids.items()]

    def transform(name: str):
        """The edit to apply to a file of this name as it is copied out of the zip, if any."""
        remap = name.endswith(".jsonl") and not pm.identity
        swap = bool(swaps) and name.endswith((".jsonl", ".json"))
        if not (remap or swap):
            return None

        def edit(raw: bytes) -> bytes:
            if remap:
                raw = pm.remap_transcript(raw)
            if swap:
                for old, new in swaps:
                    raw = raw.replace(old, new)
            return raw
        return edit

    for t in sess["transcripts"]:
        cli = ids.get(t["cliId"], t["cliId"])
        proj = projects / encode_project_dir(pm.map(t["cwd"]))
        existing = None if ids else local.get(cli)
        write, kept_why = True, ""
        if existing is not None:
            if policy == "skip":
                write = False
            elif policy == "newest":
                mine, theirs = file_last_ts(existing), t.get("lastTimestamp") or ""
                if not mine and not theirs:  # no timestamps to compare: the longer transcript is the later one
                    write = bundle.files[t["file"]]["size"] > existing.stat().st_size
                else:
                    write = theirs > mine
                kept_why = " (already up to date)" if theirs == mine else " (it is newer)"
        if write:
            status = journal.put(proj / f"{cli}.jsonl", bundle.source(t["file"], transform(".jsonl")), title)
            if status != "same" and not journal.dry_run:
                keep_original_time(proj / f"{cli}.jsonl", t.get("lastTimestamp"))
            if t.get("primary"):
                notes.append({"add": "transcript added", "replace": "transcript replaced (old one backed up)",
                              "same": "transcript already identical"}[status])
        else:
            proj = existing.parent
            bundle.skip(t["file"])
            if t.get("primary"):
                notes.append("kept this PC's transcript" + kept_why)
        added = 0
        for rel in t["sidecar"]:
            dest, name = proj / cli / rel, f"sessions/{sess['sessionId']}/{t['cliId']}/{rel}"
            if write or not dest.exists():
                added += journal.put(dest, bundle.source(name, transform(rel)), title) != "same"
            else:
                bundle.skip(name)
        if added:
            notes.append(f"{added} sub-agent / tool-output file(s) {'to write' if journal.dry_run else 'written'}")

    stamp = record_stamp(record)
    for acct in targets:
        existing = None if ids else acct.find(sid)
        who = short_name(acct, load_names())
        if existing and policy == "skip":
            notes.append(f"{who}: already in the sidebar, left as is")
            continue
        if existing and policy == "newest" and existing.stamp >= stamp:
            notes.append(f"{who}: sidebar entry here is " + ("newer" if existing.stamp > stamp else "already up to date")
                         + ", left as is")
            continue
        data, extra = prepare_record(record, sid, acct, use_target_connectors)
        status = journal.write(acct.path / f"{sid}.json", encode(data), title)
        notes.append(f"{who}: sidebar entry " + {"add": "added", "replace": "replaced", "same": "already identical"}[status]
                     + "".join(f"; {n}" for n in extra if not n.startswith("using the target")))
    return notes


def _import_learned(bundle: Bundle, imported: list, used_cwds: set, pm: PathMap, projects: Path,
                    config_dir: Path, journal: Journal, log) -> tuple[bool, bool]:
    """Project memory, then instructions, skills and the rest, then the testing record.
    Returns (a HANDOFF.md came across, there is a testing record)."""
    handoff = False
    testing: dict[Path, dict] = {}  # memory folder -> what goes into its testing note

    def record_for(mem_dir: Path, folder: str) -> dict:
        return testing.setdefault(mem_dir, {"records": [], "notes": [], "folder": folder})
    def used(entry: dict) -> bool:
        return entry["cwd"] in used_cwds or entry.get("for") in used_cwds

    for m in bundle.memory:
        if not used(m):
            continue
        new = mapped_folder(pm, m["cwd"], m.get("for"))
        name = (path_parts(new or m["cwd"]) or ["?"])[-1]
        try:
            mem_dir, chosen = memory_home(projects, config_dir, new) if new else (None, False)
        except ValueError:
            mem_dir = None
        if mem_dir is None:
            log(f"  memory for {name}: not imported, its folder on this PC could not be worked out")
            continue
        items = []
        for rel in m["files"]:
            parts = rel.split("/")
            if any(left_out_reason(p, i < len(parts) - 1) for i, p in enumerate(parts)) or (chosen and not rel.endswith(".md")):
                log(f"  memory for {name}: left out {rel} (not a file that is imported)")
                continue
            if rel == RECORD_NAME:  # merged by command below, not replaced as a whole
                note = bundle.read(f"{m['prefix']}/{rel}").decode("utf-8", "replace").replace("\r\n", "\n")
                if BEGIN_MARK in note:
                    record_for(mem_dir, new)["notes"].append(remap_text(note, pm))
                    continue
            items.append((f"{m['prefix']}/{rel}", mem_dir / rel, "memory", mem_dir))
        _place(bundle, items, f"memory for {name}", "project memory", journal, log)

    for c in bundle.context:
        if c["scope"] == "user":
            base, what = config_dir, "your own instructions and skills"
        else:
            if not used(c):
                continue
            new = mapped_folder(pm, c["cwd"], c.get("for"))
            if not new or not os.path.isabs(new):
                log(f"  instructions from {c['cwd']}: not imported, the folder on this PC could not be worked out")
                continue
            base, what = long_path(new), f"instructions and skills of {(path_parts(new) or ['?'])[-1]}"
        items = []
        for rel in c["files"]:
            dest, parts = base / rel, rel.split("/")
            index = dest.parent
            for i, part in enumerate(parts[:-2]):
                if part.startswith("agent-memory"):
                    index = base.joinpath(*parts[:i + 2])  # each agent has its own MEMORY.md
                    break
            kind = context_kind(c["scope"], rel)
            if c["scope"] == "project" and rel == "HANDOFF.md":
                kind, handoff = "handoff", True  # a snapshot of where things stand: the newer one wins
            items.append((f"{c['prefix']}/{rel}", dest, kind, index))
        _place(bundle, items, what, "instructions and skills", journal, log)

    here = set(installed_plugins(Path(plain(config_dir))))
    missing = [n for n in bundle.plugins if n not in here]
    if missing:
        log(f"  Plugins used on the other PC and not installed here (install them in Claude): {', '.join(missing)}")
    for path in bundle.external_imports:
        log(f"  Move by hand if this PC lacks it (imported with @ from outside the project): {path}")

    def moved(cwd: str, first: str) -> tuple[Path, str] | None:
        new = mapped_folder(pm, cwd, first)
        if not new or not os.path.isabs(new):
            return None
        return memory_home(projects, config_dir, new)[0], new

    try:
        entries = bundle.testing
        if entries is None:  # a zip from before 2.6: make the record from its transcripts
            entries = _testing_from_zip(bundle, imported)
        for r in entries:
            if not set(r["cwds"]) & used_cwds:
                continue
            first = next(c for c in r["cwds"] if c in used_cwds)
            where = moved(r["cwd"], first) or moved(first, first)
            if not where:
                continue
            data = r.get("record") or json.loads(bundle.read(r["name"]))
            paths = PathMap({**{old: new for old, new, _ in pm.rules}, r["cwd"]: where[1]})
            record_for(*where)["records"].append(remap_record(clean_record(data), paths))
    except Cancelled:
        raise
    except Exception as exc:  # never at the cost of the import itself
        log(f"  testing record: not read from the zip ({exc})")
        log_exception("testing record", exc)
    tested = False
    for mem_dir, item in testing.items():
        try:
            folder = project_folder(item["folder"])
            tested |= write_record(journal, mem_dir, item["records"], folder, item["notes"], log)
        except Cancelled:
            raise
        except Exception as exc:
            log(f"  testing record for {folder_name(item['folder'])}: not made ({exc})")
            log_exception("testing record", exc)
    if not testing:
        log("  testing record: none for these conversations")
    return handoff, tested


def _testing_from_zip(bundle: Bundle, imported: list) -> list[dict]:
    """Testing records worked out from the transcripts inside a zip that carries none."""
    def lines(name: str):
        for block in whole_lines(bundle.stream(name, counted=False)):
            yield from block.split(b"\n")

    groups: dict[str, list] = {}
    for sess in imported:
        groups.setdefault(sess["cwd"], []).append(sess)
    out = []
    for cwd, sessions in groups.items():
        found: dict = {}
        seen: set = set()
        for sess in sessions:
            for t in sess["transcripts"]:
                names = [t["file"]] + [f"sessions/{sess['sessionId']}/{t['cliId']}/{rel}"
                                       for rel in t["sidecar"] if rel.endswith(".jsonl")]
                for name in names:
                    scan_transcript(lines(name), session_tag(t["cliId"]), found, seen, bundle.progress)
        commands = merge_commands([e for e in found.values() if e["seen"]])
        if commands:
            out.append({"cwd": cwd, "cwds": [cwd], "record": {"commands": commands, "suites": [], "ci": []}})
    return out


def side_copy(dest: Path, digest: str) -> tuple[Path, bool]:
    """A free name beside dest for the incoming version, or the copy that already holds it."""
    n = 1
    while True:
        side = dest.with_name(f"{dest.stem}{SIDE_MARK}{'' if n == 1 else f'-{n}'}{dest.suffix}")
        if not side.exists():
            return side, False
        if file_sha(side) == digest:
            return side, True
        n += 1


def _place(bundle: Bundle, items: list, what: str, title: str, journal: Journal, log) -> None:
    """Put learned files in place without losing either side.

    Missing files are added. For memory and HANDOFF.md that differ the newer one wins (the old one
    is backed up); without a date to go by, and for other instructions, the incoming version is saved beside the
    local one. Where every file in a folder is picked up by name, the local one is just kept."""
    count = dict.fromkeys(("added", "updated", "beside", "kept"), 0)
    indexes: dict[Path, list] = {}  # MEMORY.md -> [incoming contents, pointer lines]
    kept: list[str] = []

    def put(dest: Path, data: bytes, mtime) -> str:
        status = journal.write(dest, data, title)
        if status != "same" and mtime and not journal.dry_run:
            with contextlib.suppress(OSError, OverflowError, ValueError):
                os.utime(dest, (mtime, mtime))
        return status

    for name, dest, kind, index_dir in items:
        try:
            data = bundle.read(name)
            mtime = bundle.files[name].get("mtime")
            mtime = mtime if isinstance(mtime, (int, float)) and 0 < mtime < 4e9 else None
            if kind == "memory" and dest.name == "MEMORY.md":
                indexes.setdefault(dest, [[], []])[0].append((data, mtime))
            elif not dest.exists():
                count["added"] += put(dest, data, mtime) == "add"
            elif file_sha(dest) == sha256(data):
                continue
            elif kind == "loaded":
                kept.append(dest.name)
            elif kind in ("memory", "handoff") and mtime:
                if mtime > dest.stat().st_mtime:
                    count["updated"] += put(dest, data, mtime) == "replace"
                else:
                    count["kept"] += 1
            else:
                side, there = side_copy(dest, sha256(data))
                if not there:
                    put(side, data, mtime)
                    count["beside"] += 1
                if kind == "memory" and side.suffix == ".md":
                    rel = side.relative_to(index_dir).as_posix()
                    indexes.setdefault(index_dir / "MEMORY.md", [[], []])[1].append(
                        f"- [{dest.stem} (from another PC)]({rel}): differs from {dest.name}; compare and merge")
        except (ValueError, OSError) as exc:
            log(f"  {what}: {dest.name} not imported - {exc}")

    for dest, (incoming, pointers) in indexes.items():
        try:
            old = dest.read_bytes() if dest.exists() else None
            text = old
            for data, _ in incoming:
                text = data if text is None else merge_memory_index(text, data)
            for line in pointers:
                line = line.encode("utf-8")
                text = line + b"\n" if not text else merge_memory_index(text, line)
            if text != old:
                as_is = old is None and not pointers and len(incoming) == 1
                status = put(dest, text, incoming[0][1] if as_is else None)
                count["added" if status == "add" else "updated"] += status != "same"
        except (ValueError, OSError) as exc:
            log(f"  {what}: MEMORY.md not merged - {exc}")

    if any(count.values()) or kept:
        verb = "would be " if journal.dry_run else ""
        log(f"  {what}: {count['added']} {verb}added, {count['updated']} {verb}updated, {count['beside']} {verb}saved "
            f"beside yours as *{SIDE_MARK}, {count['kept'] + len(kept)} of yours kept as they are")
    if kept:
        log(f"    kept your version of: {', '.join(kept[:8])}{' ...' if len(kept) > 8 else ''}")


# ------------------------------------------------------------------- helpers

def fmt_time(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M") if ms else ""


def fmt_size(n: float) -> str:
    if n < 0:
        return "MISSING"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def log_to_file(msg: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "claude-handoff.log", "a", encoding="utf-8") as fh:
            fh.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- diagnostics
# If Claude Handoff ever stops unexpectedly, these leave enough behind to say why.

RUNNING = STATE_DIR / "running.json"
_keep_open: list = []  # file handles that must stay open for the life of the program
_job: dict = {}


def adopt_old_settings() -> None:
    """Once, move the settings folder kept under the tool's first name to the new name, so
    nicknames, the log and undo records carry over. If it cannot be moved it stays in use."""
    global STATE_DIR, RUNNING
    if STATE_DIR != OLD_STATE_DIR:
        return
    try:
        os.rename(OLD_STATE_DIR, NEW_STATE_DIR)
    except OSError:
        return
    STATE_DIR, RUNNING = NEW_STATE_DIR, NEW_STATE_DIR / "running.json"
    for old, new in (("claudely.log", "claude-handoff.log"), ("claudely.log.1", "claude-handoff.log.1")):
        with contextlib.suppress(OSError):
            os.rename(STATE_DIR / old, STATE_DIR / new)
    log_to_file(f"Settings moved from {OLD_STATE_DIR} to {NEW_STATE_DIR} (the tool was renamed from Claudely).")


def system_summary() -> str:
    used, free, installed = memory_status()
    kind = "exe" if getattr(sys, "frozen", False) else f"Python {platform.python_version()}"
    mem = f", memory {fmt_size(free)} free of {fmt_size(installed)}" if installed else ""
    return f"Claude Handoff {__version__} ({kind}) on {platform.platform()}{mem}"


def log_exception(where: str, exc: BaseException) -> None:
    log_to_file(f"ERROR in {where}: " + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip())


def setup_diagnostics() -> None:
    """Record errors that nothing else catches, and hard crashes, in the log folder."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        log = STATE_DIR / "claude-handoff.log"
        if log.exists() and log.stat().st_size > (2 << 20):  # keep the log from growing for ever
            os.replace(log, log.with_name("claude-handoff.log.1"))
        crash = open(STATE_DIR / "crash.log", "a", encoding="utf-8")
        _keep_open.append(crash)
        faulthandler.enable(file=crash, all_threads=True)
    except Exception:
        pass
    previous = sys.excepthook

    def on_error(kind, exc, tb) -> None:
        if not issubclass(kind, KeyboardInterrupt):
            log_exception("the program", exc)
        previous(kind, exc, tb)

    sys.excepthook = on_error
    threading.excepthook = lambda a: log_exception(f"thread {a.thread.name if a.thread else '?'}", a.exc_value)
    log_to_file(system_summary())


def acquire_lock() -> bool:
    """False if another Claude Handoff is already running for this user. Two at once could
    write the same files and would share one undo record."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        fh = open(STATE_DIR / "claude-handoff.lock", "a+")
    except OSError:
        return True  # cannot tell; do not block the user over it
    try:
        if sys.platform == "win32":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return False
    _keep_open.append(fh)
    return True


def job_started(what: str, leftovers: list | None = None) -> None:
    """Leave a note on disk that a job is running. It is removed when the job ends, however
    it ends; if the note is still there at the next start, the program died part way."""
    _job.clear()
    _job.update({"what": what, "started": f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}", "version": __version__,
                 "leftovers": [str(p) for p in leftovers or []], "last": "", "seen": ""})
    log_to_file(f"START  {what}")
    job_heartbeat("starting")


def job_heartbeat(state: str) -> None:
    if not _job:
        return
    used, free, _ = memory_status()
    _job["last"] = state + (f" | using {fmt_size(used)} of memory, {fmt_size(free)} free" if used else "")
    _job["seen"] = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}"
    try:
        RUNNING.write_text(json.dumps(_job, indent=1), encoding="utf-8")
    except OSError:
        pass


def job_ended(outcome: str = "finished") -> None:
    if _job:
        log_to_file(f"END    {_job['what']} - {outcome}")
    _job.clear()
    with contextlib.suppress(OSError):
        RUNNING.unlink()


@contextlib.contextmanager
def job(what: str, leftovers: list | None = None):
    """A long job run from the command line: stay awake, and leave the same notes as the GUI."""
    job_started(what, leftovers)
    keep_awake(True)
    try:
        yield
    except BaseException as exc:
        job_ended(f"stopped: {exc.__class__.__name__}: {exc}")
        raise
    else:
        job_ended()
    finally:
        keep_awake(False)


def after_a_crash(projects_dirs: list[Path]) -> str:
    """If the last run died in the middle of a job, tidy up after it and describe what happened."""
    if not RUNNING.exists():
        return ""
    try:
        note = json.loads(RUNNING.read_text(encoding="utf-8"))
        note = note if isinstance(note, dict) else {}
    except (OSError, ValueError):
        note = {}  # the note itself was cut short; still worth saying that something went wrong
    with contextlib.suppress(OSError):
        RUNNING.unlink()
    lines = [f"Claude Handoff stopped unexpectedly last time, during: {note.get('what')}",
             f"Started {note.get('started')}, last seen working {note.get('seen')}.",
             f"Last known state: {note.get('last')}"]
    for left in note.get("leftovers") or []:
        try:
            if Path(left).name.endswith(".part") and Path(left).is_file():
                Path(left).unlink()
                lines.append(f"Removed the unfinished file {left}")
        except OSError:
            pass
    stray = 0
    for root in projects_dirs:
        try:
            for f in long_path(root).rglob("*" + TMP_SUFFIX):
                with contextlib.suppress(OSError):
                    f.unlink()
                    stray += 1
        except OSError:
            pass
    if stray:
        lines.append(f"Removed {stray} unfinished temporary file(s).")
    for found in recover_journals():
        lines.append(f"Undo last change can remove what was written by the {found}.")
    log_to_file("PREVIOUS RUN ENDED UNEXPECTEDLY\n    " + "\n    ".join(lines))
    return "\n".join(lines)


def resolve_account(accounts: list[Account], names: dict[str, str], ref: str) -> Account:
    ref_l = ref.strip().lower()
    hits = [a for a in accounts
            if (names.get(a.key) or "").lower() == ref_l
            or a.account_id.lower().startswith(ref_l) or a.org_id.lower().startswith(ref_l)
            or (ref_l == "current" and a.signed_in)]
    if len(hits) != 1:
        raise SystemExit(f"'{ref}' matches {len(hits)} accounts; use a nickname, 'current', or the start of an "
                         "account id (or org id when an account has several).")
    return hits[0]


def resolve_accounts(accounts: list[Account], names: dict[str, str], ref: str) -> list[Account]:
    if ref.strip().lower() == "all":
        return [a for a in accounts if not a.leftover]
    picked = [resolve_account(accounts, names, r) for r in ref.split(",") if r.strip()]
    for a in picked:
        if a.leftover:
            print(f"WARNING: {short_name(a, names)} ({a.key}) {LEFTOVER_WARNING}", file=sys.stderr)
    return picked


def pick_sessions(pool: list[Session], what: str) -> list[Session]:
    pool = sorted(pool, key=lambda s: s.activity, reverse=True)
    if what == "latest":
        return [s for s in pool if s.transcript][:1]
    if what == "all":
        return pool
    wanted = {w.strip() for w in what.split(",")}
    return [s for s in pool if s.session_id in wanted or s.cli_id in wanted]


# ----------------------------------------------------------------------- CLI

def print_bundle(bundle: Bundle, projects_dirs: list[Path]) -> None:
    m, local = bundle.manifest, index_transcripts(projects_dirs)
    print(f"{bundle.path.name}: {len(bundle.sessions)} conversation(s), exported {m.get('created')} "
          f"on {m.get('platform')} (version {m.get('claudely')})")
    for s in bundle.sessions:
        print(f"  {fmt_time(s.get('activity') or 0)}  {s.get('title')}  [{bundle.local_status(s, local)}]  {s['sessionId']}")
    print("What Claude learned:" + ("" if bundle.memory or bundle.context else " none in this zip"))
    for mem in bundle.memory:
        print(f"  project memory for {mem['cwd']}: {len(mem['files'])} note(s)")
    words = {"instructions": "instruction file(s)", "loaded": "rule, skill, command, agent or workflow file(s)",
             "memory": "agent memory file(s)", "plan": "plan(s)"}
    for c in bundle.context:
        kinds: dict[str, int] = {}
        for rel in c["files"]:
            kind = context_kind(c["scope"], rel)
            kinds[kind] = kinds.get(kind, 0) + 1
        print(f"  {'your user-level files' if c['scope'] == 'user' else c['cwd']}: "
              + ", ".join(f"{n} {words[k]}" for k, n in kinds.items()))
    if bundle.plugins:
        print("Plugins installed on that PC (names only): " + ", ".join(bundle.plugins))
    for path in bundle.external_imports:
        print(f"Not in the zip, move by hand: {path}")
    if bundle.testing is None:
        print("Testing record: not in this zip (made before 2.6); it is worked out from the transcripts at import")
    elif not bundle.testing:
        print("Testing record: none in this zip")
    for r in bundle.testing or []:
        record = clean_record(json.loads(bundle.read(r["name"])))
        print(f"Testing record for {r['cwd']}: {len(record['commands'])} command(s), "
              f"{len(record['suites'])} suite line(s), {len(record['ci'])} CI workflow(s)")
    print("Folders (original -> suggested on this PC):")
    for cwd in bundle.folders():
        new = suggest_folder(cwd, m.get("home"))
        print(f"  {cwd}\n    -> {new}  ({'exists' if Path(new).is_dir() else 'will be created'})")


def run_cli(args) -> int:
    projects_dirs = find_projects_dirs(args.projects_dir)
    writes = (args.undo or args.export or args.import_zip or args.copy) and not args.dry_run
    if writes and not acquire_lock():
        raise SystemExit("Claude Handoff is already running. Close its window (or wait for the other command) and try again.")
    if args.undo:
        with job("undo"):
            undo_last()
        return 0
    if args.inspect:
        print_bundle(Bundle(args.inspect), projects_dirs)
        return 0
    accounts, names = scan(find_data_roots(args.data_root), projects_dirs), load_names()

    if args.testing_report:
        picked = [s for s in pick_sessions([s for a in accounts for s in a.sessions], args.testing_report) if s.transcript]
        if not picked:
            raise SystemExit("No matching conversation with a transcript.")
        record = session_record(picked[:1])
        print(render_block(record, dt.date.today().isoformat()) if any(record.values()) else
              "No tests or checks found for this conversation.")
        return 0

    if args.export:
        sources = resolve_accounts(accounts, names, args.source or "all")
        picked = pick_sessions([s for a in sources for s in a.sessions], args.sessions or "all")
        if not picked:
            raise SystemExit("No matching conversation to export.")
        with job(f"export to {args.export}", [args.export + ".part"]):
            export_bundle(picked, args.export, include_extras=not args.no_extras, include_memory=not args.no_memory,
                          config_dir=projects_dirs[0].parent)
        return 0

    if args.import_zip:
        if not args.target:
            raise SystemExit("--import needs --to (one account).")
        if "," in args.target or args.target.strip().lower() == "all":
            raise SystemExit("--import goes to one account at a time: give a single nickname, 'current' or account id "
                             "to --to, and run it again for another account.")
        bundle = Bundle(args.import_zip)
        targets = resolve_accounts(accounts, names, args.target)
        ids = None if (args.sessions or "all") == "all" else {w.strip() for w in args.sessions.split(",")}
        folder_map = {cwd: suggest_folder(cwd, bundle.manifest.get("home")) for cwd in bundle.folders(ids)}
        for pair in args.map or []:
            old, sep, new = pair.partition("=")
            if not sep or old not in folder_map:
                raise SystemExit(f"--map {pair!r}: use OLD=NEW where OLD is one of: " + "; ".join(folder_map))
            folder_map[old] = new
        with job(f"{'preview of ' if args.dry_run else ''}import of {args.import_zip}"):
            import_bundle(bundle, ids, targets, folder_map, projects_dirs=projects_dirs, policy=args.on_conflict,
                          include_memory=not args.no_memory, use_target_connectors=not args.keep_connectors,
                          dry_run=args.dry_run)
        return 0

    if args.copy:
        if not (args.source and args.target):
            raise SystemExit("--copy needs --from and --to.")
        src, dst = resolve_account(accounts, names, args.source), resolve_account(accounts, names, args.target)
        if src.path == dst.path:
            raise SystemExit("--from and --to are the same account.")
        if args.copy == "all":
            picked = [s for s in src.sessions if status_in(dst, s) in ("Not in target", "Target is older")]
        else:
            picked = pick_sessions(src.sessions, args.copy)
        if not picked:
            raise SystemExit("No matching session to copy.")
        copy_sessions(picked, src, dst, use_target_connectors=not args.keep_connectors, dry_run=args.dry_run,
                      include_memory=not args.no_memory)
        return 0

    for a in accounts:
        print(f"\n{label(a, names)}\n  id {a.key}\n  {a.path}")
        for s in a.sessions:
            print(f"    {fmt_time(s.activity)}  {fmt_size(s.transcript_size):>9}  {s.title}  [{Path(s.cwd).name}]  {s.session_id}")
        for bad in a.unreadable:
            print(f"    UNREADABLE  {bad}")
    return 0


# ----------------------------------------------------------------------- GUI

def run_gui(args, smoke: bool = False) -> int:
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk

    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    if not smoke and not acquire_lock():
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo("Claude Handoff", "Claude Handoff is already running.\n\nLook for its window on the taskbar. "
                            "If a job is in progress there, wait for it to finish.")
        root.destroy()
        return 1
    crash_note = after_a_crash(find_projects_dirs(args.projects_dir))

    COLS = (("title", "Conversation", 340), ("project", "Project folder", 190), ("activity", "Last activity", 130),
            ("turns", "Turns", 55), ("size", "Transcript", 90), ("status", "In target account", 140))

    def make_tree(parent, cols, line, height=None, selectmode="extended"):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings", selectmode=selectmode,
                            **({"height": height} if height else {}))
        for cid, text, width in cols:
            tree.heading(cid, text=text)
            tree.column(cid, width=int(width * line / 16), anchor="w", stretch=(cid == cols[0][0]))
        bar = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=bar.set)
        tree.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        return frame, tree

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title(f"Claude Handoff {__version__} - move Claude Code desktop conversations between accounts and PCs")
            self.names = load_names()
            self.accounts: list[Account] = []
            self.projects_dirs: list[Path] = []
            self.rows: dict[str, Session] = {}
            self.sort_col, self.sort_desc = "activity", True
            self.line = line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
            ttk.Style(self).configure("Treeview", rowheight=int(line * 1.7))
            self.geometry(f"{line * 66}x{line * 42}")
            self.minsize(line * 52, line * 30)
            pad = {"padx": 8, "pady": 4}

            top = ttk.Frame(self)
            top.pack(fill="x", **pad)
            top.columnconfigure(1, weight=1)
            self.src_var, self.dst_var = tk.StringVar(), tk.StringVar()
            ttk.Label(top, text="Copy from:").grid(row=0, column=0, sticky="w")
            self.src_box = ttk.Combobox(top, textvariable=self.src_var, state="readonly")
            self.src_box.grid(row=0, column=1, sticky="ew", padx=6, pady=2)
            ttk.Label(top, text="Copy to:").grid(row=1, column=0, sticky="w")
            self.dst_box = ttk.Combobox(top, textvariable=self.dst_var, state="readonly")
            self.dst_box.grid(row=1, column=1, sticky="ew", padx=6, pady=2)
            ttk.Button(top, text="Name this account...", command=lambda: self.rename(self.src_box)).grid(row=0, column=2, sticky="ew")
            ttk.Button(top, text="Name this account...", command=lambda: self.rename(self.dst_box)).grid(row=1, column=2, sticky="ew")
            ttk.Button(top, text="Swap", command=self.swap).grid(row=0, column=3, padx=(6, 0), sticky="ew")
            ttk.Button(top, text="Rescan", command=self.rescan).grid(row=1, column=3, padx=(6, 0), sticky="ew")
            for box in (self.src_box, self.dst_box):
                box.bind("<<ComboboxSelected>>", lambda _e: self.fill())
            ttk.Label(top, text="Search:").grid(row=2, column=0, sticky="w")
            self.search = tk.StringVar()
            ttk.Entry(top, textvariable=self.search).grid(row=2, column=1, sticky="ew", padx=6, pady=2)
            self.search.trace_add("write", lambda *_: self.fill())
            self.count = tk.StringVar()
            ttk.Label(top, textvariable=self.count, foreground="#555555").grid(row=2, column=2, columnspan=2, sticky="w")

            mid, self.tree = make_tree(self, COLS, line)
            mid.pack(fill="both", expand=True, **pad)
            for cid, _text, _w in COLS:
                self.tree.heading(cid, command=lambda c=cid: self.sort_by(c))
            self.tree.tag_configure("missing", foreground="#999999")
            self.tree.tag_configure("todo", foreground="#0b5cad")
            self.tree.bind("<<TreeviewSelect>>", lambda _e: self.show_detail())

            self.detail = tk.StringVar()
            detail = ttk.Label(self, textvariable=self.detail, foreground="#555555", justify="left")
            detail.pack(fill="x", padx=10)
            detail.bind("<Configure>", lambda e: detail.configure(wraplength=max(200, e.width - 4)))

            row0 = ttk.Frame(self)
            row0.pack(fill="x", **pad)
            ttk.Label(row0, text="Before a move:").pack(side="left")
            ttk.Button(row0, text="Copy 'before you switch' prompt",
                       command=self.copy_prompt).pack(side="left", padx=(6, 0))
            ttk.Label(row0, text="Paste it into the conversation so Claude saves what it learned.",
                      foreground="#555555").pack(side="left", padx=6)

            row1 = ttk.Frame(self)
            row1.pack(fill="x", **pad)
            ttk.Label(row1, text="This PC:").pack(side="left")
            ttk.Button(row1, text="Select latest", command=self.select_latest).pack(side="left", padx=(6, 0))
            ttk.Button(row1, text="Select everything the target lacks", command=self.select_needed).pack(side="left", padx=6)
            self.connectors = tk.BooleanVar(value=True)
            ttk.Checkbutton(row1, text="Use the target account's connectors", variable=self.connectors).pack(side="left", padx=6)
            self.copy_btn = ttk.Button(row1, text="Copy selected to target  >>", command=self.copy)
            self.copy_btn.pack(side="right")

            row2 = ttk.Frame(self)
            row2.pack(fill="x", **pad)
            ttk.Label(row2, text="Another PC:").pack(side="left")
            ttk.Button(row2, text="Export to zip...", command=self.export).pack(side="left", padx=(6, 0))
            ttk.Button(row2, text="Import from zip...", command=self.import_zip).pack(side="left", padx=6)
            ttk.Button(row2, text="Undo last change", command=self.undo).pack(side="right")
            ttk.Button(row2, text="Open backups", command=self.open_backups).pack(side="right", padx=6)
            ttk.Button(row2, text="Open log folder", command=self.open_logs).pack(side="right")

            self.log_box = tk.Text(self, height=8, wrap="word", state="disabled", relief="solid", borderwidth=1)
            self.log_box.pack(fill="x", padx=8, pady=(2, 8))
            self.task_running = False
            self.progress_window = None
            self.size_cache: dict = {}
            self.protocol("WM_DELETE_WINDOW", self.on_close)
            self.rescan(first=True)

        def copy_prompt(self) -> None:
            self.clipboard_clear()
            self.clipboard_append(HANDOFF_PROMPT)
            self.update_idletasks()
            self.log("Prompt copied. Paste it into the conversation you are leaving and let Claude finish, then move.")

        # -- long operations
        def on_close(self) -> None:
            if self.task_running:
                messagebox.showinfo("Claude Handoff", "An operation is still running.\n\nCancel it in the progress window, "
                                    "or wait for it to finish, before closing Claude Handoff.", parent=self)
                return
            self.destroy()

        def report_callback_exception(self, kind, exc, tb) -> None:
            """An error in the window's own code: record it and say so, instead of failing silently."""
            log_exception("the window", exc)
            if not smoke and not getattr(self, "_reporting", False):
                self._reporting = True
                try:
                    messagebox.showerror("Claude Handoff", f"Something went wrong:\n\n{explain_error(exc)}\n\n"
                                         f"The details are in {STATE_DIR / 'claude-handoff.log'}", parent=self)
                finally:
                    self._reporting = False

        def run_task(self, parent, title: str, work, on_done, can_cancel: bool = True, leftovers=None) -> None:
            """Run work(progress, log) on a background thread behind a progress window,
            then call on_done(outcome) here on the GUI thread. The window stays responsive."""
            progress, messages, outcome = Progress(), queue.Queue(), {}

            def target() -> None:
                keep_awake(True)
                try:
                    outcome["value"] = work(progress, messages.put)
                except Cancelled:
                    outcome["cancelled"] = True
                except BaseException as exc:  # reported to the user by on_done
                    outcome["error"] = exc
                    log_exception(title, exc)
                finally:
                    keep_awake(False)

            self.task_running = True
            job_started(title, leftovers)
            self.progress_window = window = ProgressWindow(self, parent, title, progress, can_cancel)
            worker = threading.Thread(target=target, name="worker", daemon=True)
            worker.start()
            beat = [time.monotonic()]

            def finish() -> None:
                self.task_running = False
                self.progress_window = None
                job_ended("cancelled" if outcome.get("cancelled") else
                          f"failed: {outcome['error']!r}" if "error" in outcome else "finished")
                try:
                    window.finish()
                except tk.TclError as exc:
                    log_exception("closing the progress window", exc)
                on_done(outcome)

            def poll() -> None:
                # Whatever goes wrong in here, keep polling: if this loop died the window
                # would wait for ever on a job that had already ended.
                try:
                    while True:
                        try:
                            self.log(messages.get_nowait())
                        except queue.Empty:
                            break
                    if worker.is_alive():
                        window.refresh()
                        if time.monotonic() - beat[0] >= 3:
                            beat[0] = time.monotonic()
                            unit = progress.unit
                            amount = (f"{fmt_size(progress.done)} of {fmt_size(progress.total)}" if unit == "bytes"
                                      else f"{progress.done} of {progress.total} {unit}")
                            job_heartbeat(f"{progress.phase} | {progress.item} | {amount}")
                except Exception as exc:
                    log_exception("the progress display", exc)
                if worker.is_alive():
                    self.after(100, poll)
                else:
                    finish()
            poll()

        # -- data
        def log(self, msg: str) -> None:
            log_to_file(msg)
            self.log_box.configure(state="normal")
            self.log_box.insert("end", msg + "\n")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
            self.update_idletasks()

        def rescan(self, first: bool = False) -> None:
            keep = (self.current(self.src_box), self.current(self.dst_box))
            roots, self.projects_dirs = find_data_roots(args.data_root), find_projects_dirs(args.projects_dir)
            self.accounts = scan(roots, self.projects_dirs)
            if first:
                for r in roots:
                    self.log(f"Desktop app data:  {r / SESSIONS_DIRNAME}")
                self.log(f"Transcripts:       {self.projects_dirs[0]}")
                if not self.accounts:
                    self.log("No Claude desktop accounts found. Sign in to the desktop app and start one Code session first.")
                elif len(self.accounts) == 1:
                    self.log("One account found. To copy between accounts, sign in to the other one in the desktop "
                             "app, start one Code session there, then press Rescan. Export and Import work already.")
                for a in self.accounts:
                    for bad in a.unreadable:
                        self.log(f"Could not read {bad} in {short_name(a, self.names)}; it is ignored.")
            labels = [label(a, self.names) for a in self.accounts]
            self.src_box["values"] = self.dst_box["values"] = labels
            src = self.index_of(keep[0], default=self.default_source())
            dst = self.index_of(keep[1], default=next((i for i in range(len(self.accounts)) if i != src), src))
            if self.accounts:
                self.src_box.current(src)
                self.dst_box.current(dst)
            self.fill()

        def default_source(self) -> int:
            # Prefer the signed-in account, falling back to whichever has conversations.
            order = sorted(range(len(self.accounts)),
                           key=lambda i: (not (self.accounts[i].signed_in and self.accounts[i].sessions),
                                          -len(self.accounts[i].sessions)))
            return order[0] if order else 0

        def current(self, box) -> Account | None:
            i = box.current()
            return self.accounts[i] if 0 <= i < len(self.accounts) else None

        def index_of(self, acct: Account | None, default: int) -> int:
            if acct:
                for i, a in enumerate(self.accounts):
                    if a.key == acct.key and a.root == acct.root:
                        return i
            return default

        def fill(self) -> None:
            src, dst = self.current(self.src_box), self.current(self.dst_box)
            self.tree.delete(*self.tree.get_children())
            self.rows.clear()
            same = src is None or dst is None or src.path == dst.path
            self.copy_btn.configure(state="disabled" if same else "normal")
            if src is None:
                self.count.set("")
                self.show_detail()
                return
            live = open_session_ids()
            needle = self.search.get().strip().lower()
            keyf = {"title": lambda s: s.title.lower(), "project": lambda s: Path(s.cwd).name.lower(),
                    "activity": lambda s: s.activity, "turns": lambda s: int(s.data.get("completedTurns") or 0),
                    "size": lambda s: s.transcript_size,
                    "status": lambda s: "" if same else status_in(dst, s)}[self.sort_col]
            for s in sorted(src.sessions, key=keyf, reverse=self.sort_desc):
                if needle and needle not in s.title.lower() and needle not in s.cwd.lower():
                    continue
                status = "-" if same else status_in(dst, s)
                tag = "missing" if s.transcript is None else ("todo" if status in ("Not in target", "Target is older") else "")
                title = s.title + ("   (open in Claude now)" if s.session_id in live else "")
                iid = self.tree.insert("", "end", tags=(tag,), values=(
                    title, Path(s.cwd).name, fmt_time(s.activity), s.data.get("completedTurns") or "",
                    fmt_size(s.transcript_size), status))
                self.rows[iid] = s
            self.count.set(f"{len(self.rows)} of {len(src.sessions)} shown")
            self.show_detail()

        def sort_by(self, col: str) -> None:
            self.sort_desc = not self.sort_desc if col == self.sort_col else col in ("activity", "turns", "size")
            self.sort_col = col
            self.fill()

        def selected(self) -> list[Session]:
            return [self.rows[iid] for iid in self.tree.selection() if iid in self.rows]

        def show_detail(self) -> None:
            sel = self.selected()
            if len(sel) != 1:
                self.detail.set(f"{len(sel)} conversations selected." if sel else "Select a conversation to see where it lives on disk.")
                return
            s = sel[0]
            where = plain(s.transcript) if s.transcript else "NOT FOUND - cannot be resumed"
            self.detail.set(f"Folder: {s.cwd}\nTranscript: {where}\nSidebar record: {s.path}")

        # -- actions
        def rename(self, box) -> None:
            acct = self.current(box)
            if acct is None:
                return
            hint = acct.sessions[0].title if acct.sessions else "no conversations yet"
            name = simpledialog.askstring("Name this account", f"Account id {acct.account_id}\nMost recent conversation: {hint}\n\n"
                                          "Give it a name you will recognise (for example Work or Personal):",
                                          initialvalue=self.names.get(acct.key, ""), parent=self)
            if name is None:
                return
            if name.strip():
                self.names[acct.key] = name.strip()
            else:
                self.names.pop(acct.key, None)
            save_names(self.names)
            self.rescan()

        def swap(self) -> None:
            i, j = self.src_box.current(), self.dst_box.current()
            if i >= 0 and j >= 0:
                self.src_box.current(j)
                self.dst_box.current(i)
                self.fill()

        def select_latest(self) -> None:
            usable = [iid for iid, s in self.rows.items() if s.transcript is not None]
            if usable:
                best = max(usable, key=lambda iid: self.rows[iid].activity)
                self.tree.selection_set(best)
                self.tree.see(best)

        def select_needed(self) -> None:
            dst = self.current(self.dst_box)
            if dst:
                self.tree.selection_set([iid for iid, s in self.rows.items()
                                         if s.transcript is not None and status_in(dst, s) in ("Not in target", "Target is older")])

        def copy(self) -> None:
            src, dst = self.current(self.src_box), self.current(self.dst_box)
            picked = self.selected()
            if not picked:
                messagebox.showinfo("Claude Handoff", "Select one or more conversations first.", parent=self)
                return
            replacing = [s for s in picked if dst.find(s.session_id)]
            newer = [s for s in replacing if status_in(dst, s) == "Target is NEWER"]
            msg = (f"Copy {len(picked)} conversation(s)\n\nfrom:  {short_name(src, self.names)}\n"
                   f"to:      {short_name(dst, self.names)}\n")
            if replacing:
                msg += f"\n{len(replacing)} already exist in the target and will be replaced (the old versions are backed up)."
            if newer:
                msg += f"\n\nWARNING: {len(newer)} of them are NEWER in the target account than in the source."
            if dst.leftover:
                msg += f"\n\nWARNING: {short_name(dst, self.names)} {LEFTOVER_WARNING}"
            if dst.signed_in:
                msg += ("\n\nClaude is signed in to the target account right now. Quit Claude completely before copying "
                        "(tray icon > Quit), otherwise it will not show the new sessions and may overwrite them.")
            if not messagebox.askokcancel("Confirm copy", msg, parent=self, icon="warning" if (newer or dst.signed_in or dst.leftover) else "question"):
                return
            connectors = self.connectors.get()

            def work(progress: Progress, log):
                progress.begin("Copying conversations")
                return copy_sessions(picked, src, dst, use_target_connectors=connectors, log=log, progress=progress)

            def done(outcome: dict) -> None:
                self.rescan()
                if "error" in outcome:
                    messagebox.showerror("Copy failed", explain_error(outcome["error"]), parent=self)
                    self.log(f"ERROR: {outcome['error']}")
                elif outcome.get("cancelled"):
                    self.log("Copy stopped. Undo last change removes what was copied before that.")
                elif outcome.get("value"):
                    self.log("Next: in Claude, sign out and sign in with the target account (or restart Claude if it is "
                             "already on that account). The conversations appear in the Code tab sidebar.")

            self.run_task(self, "Copying conversations", work, done)

        def export(self) -> None:
            src = self.current(self.src_box)
            if src is None:
                messagebox.showinfo("Claude Handoff", "No account found to export from.", parent=self)
                return
            ExportDialog(self, self.selected(), src)

        def import_zip(self, path: str | None = None):
            if not self.accounts:
                messagebox.showinfo("Claude Handoff", "No Claude desktop account found on this PC.\n\nSign in to the Claude "
                                    "desktop app, start one Code session, then press Rescan and try again.", parent=self)
                return None
            path = path or filedialog.askopenfilename(parent=self, title="Choose a Claude Handoff export",
                                                      filetypes=[("Claude Handoff export", "*.zip"), ("All files", "*.*")])
            if not path:
                return None
            try:
                bundle = Bundle(path)
            except ValueError as exc:
                messagebox.showerror("Cannot open export", str(exc), parent=self)
                return None
            return ImportDialog(self, bundle)

        def undo(self) -> None:
            found = pending_undo()
            if not found:
                messagebox.showinfo("Claude Handoff", "There is nothing to undo.", parent=self)
                return
            info = found[1]
            if messagebox.askokcancel("Undo last change", f"Undo the {info.get('what') or 'copy'} made at {info['created']}?\n\n"
                                      "Files Claude has changed since then are left alone.", parent=self):
                def done(outcome: dict) -> None:
                    if "error" in outcome:
                        messagebox.showerror("Undo failed", explain_error(outcome["error"]), parent=self)
                        self.log(f"ERROR: {outcome['error']}")
                    self.rescan()
                self.run_task(self, "Undoing the last change",
                              lambda progress, log: undo_last(log=log, progress=progress), done, can_cancel=False)

        def open_logs(self) -> None:
            self.open_backups(STATE_DIR)

        def open_backups(self, folder: Path | None = None) -> None:
            folder = folder or STATE_DIR / "backups"
            folder.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(folder)  # noqa: S606 - opens the folder in Explorer
            else:
                self.log(f"Backups are in {folder}")

    class Dialog(tk.Toplevel):
        def __init__(self, app: App, title: str):
            super().__init__(app)
            self.app = app
            self.title(title)
            self.transient(app)
            self.bind("<Escape>", lambda _e: self.destroy())

        def place(self) -> None:
            self.update_idletasks()
            x = self.app.winfo_rootx() + max(0, (self.app.winfo_width() - self.winfo_width()) // 2)
            y = self.app.winfo_rooty() + max(0, (self.app.winfo_height() - self.winfo_height()) // 3)
            self.geometry(f"+{x}+{y}")
            if not smoke:
                self.grab_set()

    class ProgressWindow(tk.Toplevel):
        """Percentage bar, amounts, speed and time left for a running operation."""

        def __init__(self, app: App, parent, title: str, progress: Progress, can_cancel: bool = True):
            super().__init__(parent)
            self.app, self.parent, self.progress, self.base_title = app, parent, progress, title
            self.can_cancel, self.spinning = can_cancel, False
            self.title(title)
            self.transient(parent)
            self.resizable(False, False)
            self.protocol("WM_DELETE_WINDOW", self.cancel)
            body = ttk.Frame(self, padding=16)
            body.pack(fill="both", expand=True)
            self.phase, self.item = tk.StringVar(value="Starting..."), tk.StringVar()
            self.percent, self.numbers, self.timing = tk.StringVar(), tk.StringVar(), tk.StringVar()
            ttk.Label(body, textvariable=self.phase, font="TkHeadingFont").pack(anchor="w")
            ttk.Label(body, textvariable=self.item, foreground="#555555", width=78).pack(anchor="w", pady=(2, 10))
            row = ttk.Frame(body)
            row.pack(fill="x")
            self.bar = ttk.Progressbar(row, maximum=1000, mode="determinate")
            self.bar.pack(side="left", fill="x", expand=True, ipady=3)
            ttk.Label(row, textvariable=self.percent, width=5, anchor="e", font="TkHeadingFont").pack(side="left", padx=(8, 0))
            ttk.Label(body, textvariable=self.numbers).pack(anchor="w", pady=(10, 0))
            ttk.Label(body, textvariable=self.timing, foreground="#555555").pack(anchor="w")
            self.button = ttk.Button(body, text="Cancel", command=self.cancel, state="normal" if can_cancel else "disabled")
            self.button.pack(anchor="e", pady=(12, 0))
            self.update_idletasks()
            x = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
            y = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 3)
            self.geometry(f"+{x}+{y}")
            if not smoke:
                self.grab_set()
            self.refresh()

        def refresh(self) -> None:
            p = self.progress
            done, total = p.done, p.total
            elapsed = time.monotonic() - p.started
            self.phase.set(p.phase or "Starting...")
            self.item.set(p.item if len(p.item) <= 78 else p.item[:75] + "...")
            if total <= 0:  # nothing to measure in this phase: show a moving bar
                if not self.spinning:
                    self.bar.configure(mode="indeterminate")
                    self.bar.start(15)
                    self.spinning = True
                self.percent.set("")
                self.numbers.set("")
                self.timing.set(f"{fmt_duration(elapsed)} elapsed")
                self.title(self.base_title)
                return
            if self.spinning:
                self.bar.stop()
                self.bar.configure(mode="determinate")
                self.spinning = False
            done = min(done, total)
            fraction = done / total
            self.bar["value"] = fraction * 1000
            percent = f"{int(fraction * 100)}%"
            self.percent.set(percent)
            self.title(f"{percent} - {self.base_title}")  # visible on the taskbar too
            rate = done / elapsed if elapsed >= 1 else 0
            if p.unit == "bytes":
                self.numbers.set(f"{fmt_size(done)} of {fmt_size(total)}")
                speed = f"{fmt_size(rate)}/s" if rate else ""
            else:
                self.numbers.set(f"{done} of {total} {p.unit}")
                speed = ""
            left = ""
            if rate and elapsed >= 3 and fraction < 1:
                seconds = (total - done) / rate
                if seconds < 60:
                    left = "less than a minute left"
                elif seconds < 3600:
                    left = f"about {round(seconds / 60)} min left"
                else:
                    left = f"about {int(seconds // 3600)} h {round(seconds % 3600 / 60)} min left"
            self.timing.set("   |   ".join(x for x in (f"{fmt_duration(elapsed)} elapsed", speed, left) if x))

        def cancel(self) -> None:
            if not self.can_cancel or str(self.button["state"]) == "disabled":
                return
            if messagebox.askyesno("Stop?", "Stop now?\n\nThe operation would have to be started again from the beginning.",
                                   parent=self, icon="warning", default="no"):
                self.progress.cancel()
                self.button.configure(text="Stopping...", state="disabled")

        def finish(self) -> None:
            if self.spinning:
                self.bar.stop()
            try:
                self.grab_release()
            except tk.TclError:
                pass
            self.destroy()
            if self.parent is not self.app and self.parent.winfo_exists() and not smoke:
                self.parent.grab_set()

    class ExportDialog(Dialog):
        def __init__(self, app: App, selected: list[Session], account: Account):
            super().__init__(app, "Export conversations to a zip")
            everything = [s for a in app.accounts for s in a.sessions]
            self.scopes = {"selected": selected, "account": account.sessions, "all": everything}
            self.scope = tk.StringVar(value="selected" if selected else "account")
            self.extras, self.memory = tk.BooleanVar(value=True), tk.BooleanVar(value=True)
            body = ttk.Frame(self, padding=14)
            body.pack(fill="both", expand=True)
            ttk.Label(body, text="What to export", font="TkHeadingFont").pack(anchor="w")
            unique = len({s.session_id for s in everything})
            for key, text in (("selected", f"The {len(selected)} selected conversation(s)"),
                              ("account", f"Everything in {short_name(account, app.names)} ({len(account.sessions)})"),
                              ("all", f"Everything in every account on this PC ({unique})")):
                ttk.Radiobutton(body, text=text, value=key, variable=self.scope, command=self.refresh,
                                state="normal" if self.scopes[key] else "disabled").pack(anchor="w", padx=10, pady=1)
            ttk.Label(body, text="Include", font="TkHeadingFont").pack(anchor="w", pady=(10, 0))
            ttk.Checkbutton(body, text="Sub-agent logs and saved tool outputs (complete history, can be large)",
                            variable=self.extras, command=self.refresh).pack(anchor="w", padx=10)
            ttk.Checkbutton(body, text="Memory, instructions and skills Claude learned from",
                            variable=self.memory).pack(anchor="w", padx=10)
            self.size = tk.StringVar()
            ttk.Label(body, textvariable=self.size, foreground="#555555").pack(anchor="w", pady=(10, 0))
            ttk.Label(body, foreground="#8a4b00", justify="left", wraplength=app.line * 34, text=(
                "The zip contains the full conversations, including any file contents, command output and secrets "
                "that appeared in them, and any private notes. Project files are NOT included (only Claude's own "
                "instruction, memory and skill files); move the rest with git or by copying the folder. Sign-in "
                "details and settings are never exported.")).pack(anchor="w", pady=(8, 0))
            btns = ttk.Frame(body)
            btns.pack(fill="x", pady=(14, 0))
            ttk.Button(btns, text="Save zip...", command=self.go).pack(side="right")
            ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right", padx=6)
            self.refresh()
            self.place()

        def refresh(self) -> None:
            picked = self.scopes[self.scope.get()]
            usable = {s.session_id for s in picked if s.transcript is not None}
            self.estimate = estimate_size(picked, self.extras.get(), self.app.size_cache)
            self.size.set(f"{len(usable)} conversation(s), about {fmt_size(self.estimate)} before compression.")

        def go(self) -> None:
            picked = self.scopes[self.scope.get()]
            if not picked:
                return
            path = filedialog.asksaveasfilename(parent=self, title="Save export as", defaultextension=".zip",
                                                initialfile=f"claude-handoff-{dt.datetime.now():%Y%m%d-%H%M}.zip",
                                                filetypes=[("Zip file", "*.zip")])
            if not path:
                return
            dest = Path(path)
            fs, free = volume_info(dest)
            worries = []
            if fs.upper() == "FAT32" and self.estimate > 3.5 * 1024 ** 3:
                worries.append(f"{dest.anchor} is formatted FAT32, which cannot hold a single file larger than 4 GB. This "
                               f"export is {fmt_size(self.estimate)} before compression, so the zip may hit that limit and "
                               "fail part way.\n\nTo be safe, reformat the drive as exFAT (this erases it), or export "
                               "fewer conversations at a time.")
            if 0 <= free < self.estimate / 2:
                worries.append(f"{dest.anchor} has only {fmt_size(free)} free and this export is {fmt_size(self.estimate)} "
                               "before compression. It may not fit.")
            if worries and not messagebox.askokcancel("Check the destination", "\n\n".join(worries) + "\n\nContinue anyway?",
                                                      parent=self, icon="warning", default="cancel"):
                return
            app, extras, memory = self.app, self.extras.get(), self.memory.get()
            removable = is_removable(dest)
            self.destroy()

            def work(progress: Progress, log):
                return export_bundle(picked, dest, include_extras=extras, include_memory=memory, log=log, progress=progress,
                                     config_dir=app.projects_dirs[0].parent)

            def done(outcome: dict) -> None:
                if outcome.get("cancelled"):
                    app.log("Export cancelled. No zip was saved.")
                    return
                if "error" in outcome:
                    app.log(f"ERROR: {outcome['error']}")
                    messagebox.showerror("Export failed", explain_error(outcome["error"]) + "\n\nNo zip was saved.", parent=app)
                    return
                result = outcome["value"]
                eject = "\n\nEject the drive from the taskbar (Safely Remove Hardware) before unplugging it." if removable else ""
                missed = ("\n\nNOT exported because they could not be read:\n  " + "\n  ".join(result["skipped"][:8])
                          + ("\n  ..." if len(result["skipped"]) > 8 else "")) if result.get("skipped") else ""
                (messagebox.showwarning if missed else messagebox.showinfo)(
                    "Export complete", f"{result['sessions']} conversation(s) saved to\n{result['path']}\n"
                    f"({fmt_size(result['size'])})\n\nThe file was read back and checked. Copy it to the other PC, open "
                    "Claude Handoff there and choose Import from zip." + missed + eject, parent=app)

            app.run_task(app, f"Exporting to {dest}", work, done, leftovers=[str(dest) + ".part"])

    class ImportDialog(Dialog):
        def __init__(self, app: App, bundle: Bundle):
            super().__init__(app, f"Import from {bundle.path.name}")
            self.bundle, line = bundle, app.line
            self.local = index_transcripts(app.projects_dirs)
            self.folder_map: dict[str, str] = {}
            self.protocol("WM_DELETE_WINDOW", self.close)
            self.bind("<Escape>", lambda _e: self.close())
            body = ttk.Frame(self, padding=12)
            body.pack(fill="both", expand=True)
            m = bundle.manifest
            ttk.Label(body, foreground="#555555", text=(
                f"Exported {str(m.get('created', ''))[:16].replace('T', ' ')} on {m.get('platform')}  |  "
                f"{len(bundle.sessions)} conversation(s)  |  {fmt_size(bundle.path.stat().st_size)}")).pack(anchor="w")

            ttk.Label(body, text="1. Conversations to import", font="TkHeadingFont").pack(anchor="w", pady=(8, 2))
            frame, self.sessions = make_tree(body, (("title", "Conversation", 300), ("project", "Project folder", 170),
                                                    ("activity", "Last activity", 125), ("here", "Compared with this PC", 150)),
                                             line, height=min(8, max(3, len(bundle.sessions))))
            frame.pack(fill="both", expand=True)
            self.session_rows: dict[str, dict] = {}
            for s in bundle.sessions:
                iid = self.sessions.insert("", "end", values=(s.get("title"), re.split(r"[\\/]", s["cwd"])[-1],
                                                              fmt_time(s.get("activity") or 0), bundle.local_status(s, self.local)))
                self.session_rows[iid] = s
            self.sessions.selection_set(list(self.session_rows))
            self.sessions.bind("<<TreeviewSelect>>", lambda _e: self.refresh_folders())

            ttk.Label(body, text="2. Account to add them to  (one account per move)", font="TkHeadingFont").pack(anchor="w", pady=(10, 2))
            self.accounts = tk.Listbox(body, selectmode="browse", exportselection=False, activestyle="none",
                                       height=min(5, max(2, len(app.accounts))))
            for a in app.accounts:
                self.accounts.insert("end", "  " + label(a, app.names))
            self.accounts.pack(fill="x")
            first = app.default_source()
            self.accounts.selection_set(first)

            ttk.Label(body, text="3. Where each project folder is on this PC", font="TkHeadingFont").pack(anchor="w", pady=(10, 2))
            frame, self.folders = make_tree(body, (("old", "Folder on the original PC", 300), ("new", "Folder on this PC", 300),
                                                   ("state", "Status", 150)), line, height=3, selectmode="browse")
            frame.pack(fill="x")
            self.folders.bind("<Double-1>", lambda _e: self.change_folder())
            self.folders.bind("<<TreeviewSelect>>", lambda _e: self.show_folder())
            self.folder_detail = tk.StringVar()
            ttk.Label(body, textvariable=self.folder_detail, foreground="#555555", justify="left",
                      wraplength=line * 50).pack(anchor="w", pady=(2, 0))
            ttk.Button(body, text="Change folder for the selected row...", command=self.change_folder).pack(anchor="w", pady=(4, 0))

            opts = ttk.Frame(body)
            opts.pack(fill="x", pady=(10, 0))
            ttk.Label(opts, text="If a conversation is already on this PC:").pack(side="left")
            self.policy = ttk.Combobox(opts, state="readonly", values=list(POLICIES.values()), width=40)
            self.policy.current(0)
            self.policy.pack(side="left", padx=6)
            learned = bool(bundle.memory or bundle.context)
            self.memory = tk.BooleanVar(value=learned)
            ttk.Checkbutton(body, text="Memory, instructions and skills Claude learned from (newer memory wins; your "
                            "instructions are not overwritten)", variable=self.memory,
                            state="normal" if learned else "disabled").pack(anchor="w", pady=(6, 0))

            btns = ttk.Frame(body)
            btns.pack(fill="x", pady=(12, 0))
            ttk.Button(btns, text="Import", command=self.go).pack(side="right")
            ttk.Button(btns, text="Cancel", command=self.close).pack(side="right", padx=6)
            ttk.Button(btns, text="Preview (change nothing)", command=lambda: self.go(dry_run=True)).pack(side="left")
            self.refresh_folders()
            self.place()

        def close(self) -> None:
            self.bundle.close()
            self.destroy()

        def chosen_ids(self) -> set[str]:
            return {self.session_rows[i]["sessionId"] for i in self.sessions.selection()}

        def refresh_folders(self) -> None:
            self.folders.delete(*self.folders.get_children())
            for cwd in self.bundle.folders(self.chosen_ids()):
                new = self.folder_map.setdefault(cwd, suggest_folder(cwd, self.bundle.manifest.get("home")))
                try:
                    encode_project_dir(new)
                    state = "Found" if Path(new).is_dir() else "Will be created (empty)"
                except ValueError:
                    state = "Path too long - change it"
                self.folders.insert("", "end", iid=cwd, values=(cwd, new, state))
            rows = self.folders.get_children()
            if rows:
                self.folders.selection_set(rows[0])
            self.show_folder()

        def show_folder(self) -> None:
            sel = self.folders.selection()
            self.folder_detail.set(f"Was:  {sel[0]}\nNow:  {self.folder_map[sel[0]]}" if sel else "")

        def change_folder(self) -> None:
            sel = self.folders.selection()
            if not sel:
                return
            start = Path(self.folder_map[sel[0]])
            while not start.is_dir() and start != start.parent:
                start = start.parent
            name = re.split(r"[\\/]", sel[0])[-1]
            picked = filedialog.askdirectory(parent=self, initialdir=str(start), mustexist=False,
                                             title=f"Folder on this PC for {name}")
            if picked:
                self.folder_map[sel[0]] = str(Path(picked))
                self.refresh_folders()

        def go(self, dry_run: bool = False) -> None:
            ids = self.chosen_ids()
            targets = [self.app.accounts[i] for i in self.accounts.curselection()]
            if not ids or not targets:
                messagebox.showinfo("Claude Handoff", "Choose at least one conversation and one account.", parent=self)
                return
            policy = list(POLICIES)[self.policy.current()]
            folder_map = {cwd: self.folder_map[cwd] for cwd in self.bundle.folders(ids)}
            if not dry_run:
                names = short_name(targets[0], self.app.names)
                msg = f"Import {len(ids)} conversation(s) into: {names}\n\nAnything replaced is backed up and can be undone."
                live = [a for a in targets if a.signed_in]
                for a in targets:
                    if a.leftover:
                        msg += f"\n\nWARNING: {short_name(a, self.app.names)} {LEFTOVER_WARNING}"
                if live:
                    msg += ("\n\nClaude is signed in to this account right now. Quit Claude completely first "
                            "(tray icon > Quit), otherwise it will not show the imported conversations and may overwrite them.")
                if not messagebox.askokcancel("Confirm import", msg, parent=self,
                                              icon="warning" if live or any(a.leftover for a in targets) else "question"):
                    return
            app, bundle = self.app, self.bundle
            memory, connectors, projects_dirs = self.memory.get(), app.connectors.get(), app.projects_dirs

            def work(progress: Progress, log):
                return import_bundle(bundle, ids, targets, folder_map, projects_dirs=projects_dirs, policy=policy,
                                     include_memory=memory, use_target_connectors=connectors, dry_run=dry_run,
                                     log=log, progress=progress)

            def done(outcome: dict) -> None:
                if outcome.get("cancelled"):
                    if not dry_run:
                        app.rescan()
                        messagebox.showinfo("Import stopped", "The import was stopped part way.\n\nConversations finished "
                                            "before that are in place. Undo last change removes them again.", parent=self)
                    return
                if "error" in outcome:
                    app.log(f"ERROR: {outcome['error']}")
                    messagebox.showerror("Import failed", explain_error(outcome["error"]), parent=self)
                    return
                n = outcome["value"]
                if dry_run:
                    messagebox.showinfo("Preview", f"{n} conversation(s) would be imported. Nothing was changed.\n\n"
                                        "The details are in the log at the bottom of the main window.", parent=self)
                    return
                self.close()
                app.rescan()
                messagebox.showinfo("Import complete", f"{n} conversation(s) imported.\n\nStart Claude (or sign in to the "
                                    "account you chose) and open the Code tab. Details are in the log.", parent=app)

            app.run_task(self, ("Previewing " if dry_run else "Importing ") + bundle.path.name, work, done)

    app = App()
    if crash_note:
        app.log(crash_note)
    if crash_note and not smoke:
        app.after(400, lambda: messagebox.showwarning(
            "Claude Handoff", crash_note + f"\n\nThis is also recorded in the log folder ({STATE_DIR}). If it happens again, "
            "send the files in that folder to whoever gave you Claude Handoff.", parent=app))
    if smoke:
        def shot(win, suffix: str) -> None:
            win.update()
            if args.screenshot:
                from PIL import ImageGrab
                win.attributes("-topmost", True)
                win.lift()
                win.after(500, app.quit)
                app.mainloop()
                x, y = win.winfo_rootx(), win.winfo_rooty()
                ImageGrab.grab(bbox=(x, y, x + win.winfo_width(), y + win.winfo_height()),
                               all_screens=True).save(f"{args.screenshot}-{suffix}.png")
                win.attributes("-topmost", False)
        app.update()
        app.select_latest()
        shot(app, "main")
        print("smoke main:", len(app.accounts), "accounts,", len(app.rows), "rows")
        if app.current(app.src_box):
            dlg = ExportDialog(app, app.selected(), app.current(app.src_box))
            shot(dlg, "export")
            print("smoke export:", dlg.size.get())
            dlg.destroy()
        if args.smoke_zip:
            dlg = app.import_zip(args.smoke_zip)
            shot(dlg, "import")
            print("smoke import:", len(dlg.session_rows), "sessions,", len(dlg.folders.get_children()), "folders")
            dlg.close()
        if args.smoke_export:  # a real export through the background worker and progress window
            src, dest, outcome, grabbed = app.current(app.src_box), Path(args.smoke_export), {}, False
            app.run_task(app, f"Exporting to {dest.name}",
                         lambda progress, log: export_bundle(src.sessions, dest, log=log, progress=progress),
                         outcome.update)
            responsive = 0
            while app.task_running:
                app.update()
                responsive += 1
                win = app.progress_window
                if win and not grabbed and win.progress.total and win.progress.done > win.progress.total * 0.4:
                    grabbed = True
                    print("smoke progress:", win.percent.get(), "|", win.numbers.get(), "|", win.timing.get(), "|", win.item.get()[:50])
                    shot(win, "progress")
                if args.smoke_cancel and win and win.progress.done > win.progress.total * 0.2 > 0:
                    win.progress.cancel()
                time.sleep(0.01)
            app.update()
            print("smoke task:", {k: (v if k != "value" else {x: str(y) for x, y in v.items()}) for k, v in outcome.items()},
                  "| GUI loop turns while working:", responsive, "| zip exists:", dest.exists(),
                  "| part left:", dest.with_name(dest.name + ".part").exists())
        app.destroy()
        return 0
    app.mainloop()
    return 0


def attach_console() -> None:
    """The packaged exe is a windowed program with no console of its own. When it is
    run with options from a terminal, borrow that terminal so the output is visible."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        import ctypes
        from ctypes import wintypes

        class Entry(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD),
                        ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                        ("parent", wintypes.DWORD), ("priority", ctypes.c_long), ("flags", wintypes.DWORD),
                        ("exe", ctypes.c_char * 260)]

        k = ctypes.windll.kernel32
        k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k.Process32First.argtypes = k.Process32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        snap, entry, parents = k.CreateToolhelp32Snapshot(2, 0), Entry(), {}
        entry.dwSize = ctypes.sizeof(Entry)
        more = k.Process32First(snap, ctypes.byref(entry))
        while more:
            parents[entry.pid] = entry.parent
            more = k.Process32Next(snap, ctypes.byref(entry))
        k.CloseHandle(snap)
        # The single-file exe starts itself a second time, so the terminal is a grandparent.
        pid, attached = os.getpid(), False
        for _ in range(4):
            pid = parents.get(pid)
            if not pid:
                break
            if k.AttachConsole(pid):
                attached = True
                break
        out = open("CONOUT$" if attached else os.devnull, "w", encoding="utf-8", errors="replace", buffering=1)
        if attached:
            out.write("\n")
    except Exception:
        out = open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stdout or out
    sys.stderr = sys.stderr or out


def main() -> int:
    if len(sys.argv) > 1:
        attach_console()
    p = argparse.ArgumentParser(
        description="Move Claude desktop (Code tab) conversations between accounts and PCs. With no options the GUI opens.",
        epilog="ACCOUNT is a nickname, 'current' (the signed-in account), or the start of an account id.")
    p.add_argument("--version", action="version", version=f"Claude Handoff {__version__}")
    p.add_argument("--list", action="store_true", help="print every account and conversation found, then exit")
    p.add_argument("--copy", metavar="WHAT", help="copy between accounts on this PC: 'latest', 'all' (everything the "
                   "target lacks or has older), or session ids separated by commas; needs --from and --to")
    p.add_argument("--export", metavar="ZIP", help="write conversations to a zip for another PC (see --from, --sessions)")
    p.add_argument("--import", dest="import_zip", metavar="ZIP", help="import a zip made by --export; needs --to")
    p.add_argument("--inspect", metavar="ZIP", help="show what a zip contains and how it compares with this PC")
    p.add_argument("--from", dest="source", metavar="ACCOUNT", help="source account (for --export also 'all', the default)")
    p.add_argument("--to", dest="target", metavar="ACCOUNT", help="target account (one per move)")
    p.add_argument("--sessions", metavar="WHAT", help="for --export / --import: 'all' (default), 'latest' (export only), or session ids separated by commas")
    p.add_argument("--map", action="append", metavar="OLD=NEW", help="for --import: folder on the original PC = folder on this PC (repeatable)")
    p.add_argument("--on-conflict", choices=list(POLICIES), default="newest", help="for --import: what to do with conversations already on this PC")
    p.add_argument("--no-extras", action="store_true", help="for --export: leave out sub-agent logs and saved tool outputs")
    p.add_argument("--no-memory", action="store_true", help="for --export / --import: leave out memory, instructions and skills; for --copy: no testing record")
    p.add_argument("--testing-report", metavar="ID", help="print the testing record of a conversation; writes nothing")
    p.add_argument("--keep-connectors", action="store_true", help="keep the original account's connector list in copied records")
    p.add_argument("--dry-run", action="store_true", help="show what --copy or --import would do without writing anything")
    p.add_argument("--undo", action="store_true", help="reverse the most recent copy or import")
    p.add_argument("--data-root", action="append", metavar="DIR", help="desktop app data folder (overrides auto-detection)")
    p.add_argument("--projects-dir", action="append", metavar="DIR", help="Claude Code projects folder (overrides auto-detection)")
    p.add_argument("--smoke", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--smoke-zip", help=argparse.SUPPRESS)
    p.add_argument("--smoke-export", help=argparse.SUPPRESS)
    p.add_argument("--smoke-cancel", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--screenshot", help=argparse.SUPPRESS)
    args = p.parse_args()
    adopt_old_settings()
    setup_diagnostics()
    if args.list or args.copy or args.undo or args.export or args.import_zip or args.inspect or args.testing_report:
        try:
            return run_cli(args)
        except ValueError as exc:
            raise SystemExit(f"Error: {exc}") from None
    return run_gui(args, smoke=args.smoke)


if __name__ == "__main__":
    sys.exit(main())
