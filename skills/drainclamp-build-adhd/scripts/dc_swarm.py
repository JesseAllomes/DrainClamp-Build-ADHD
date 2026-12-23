#!/usr/bin/env python3
"""Swarm mode, run by the coordinator: each project lead is its own Claude Code session.

    dc_swarm.py start --root R --name N --note F --coordinator C
    dc_swarm.py next --name N --note F [--coordinator C] [--model M] [--accept-unpushed BRANCH]...
    dc_swarm.py end --name N --note F [--accept-unpushed BRANCH]...
    dc_swarm.py list | note F... | forget --name N

`next` checks that the lead's work is saved, stops it and starts a fresh one
with the same name; `end` only checks and stops. A lock file per lead keeps two
of them apart; a crashed run's lock clears itself after 5 minutes.

Claude and Windows Terminal get argument lists, never a shell. The record of
leads is `~/.drainclamp/swarm.json`. Nothing here writes a trust setting, and
nothing removes a session.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

import _dcio
import dc_registry
from _dcio import DcError

WINDOWS = os.name == "nt"
RECORD_NAME = "swarm.json"
LOCK_NAME = "swarm.lock"  # its own: the registry holds the default name in the same folder
SCHEMA_VERSION = 1
LOW_MEMORY_BYTES = int(1.5 * 1024 ** 3)
CLAUDE_TIMEOUT = 60
TAB_TIMEOUT = 30
UPDATE_WAIT = 5.0    # Claude Code updating itself
LISTING_WAIT = 5.0   # a new session showing up in the listing
LISTING_POLL = 0.5
STOP_WAIT = 15.0     # a stopped session leaving the listing
SETTLE_WAIT = 4.0    # a second look at a session that says idle but is labelled working
CLAIM_WAIT = 1.5     # another start, next, end or forget on the same lead
ENDED_KEPT = 50
SAVED_FILES = (_dcio.STATE_NAME, "drainclamp-project.json", "drainclamp-compact.json")
NO_HOST = "SWARM: this host can't start leads as sessions; leads run as before."

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,59}")
_MODEL_RE = re.compile(r"[A-Za-z0-9.\[\]][A-Za-z0-9.\[\]-]*")
_ID_RE = re.compile(r"backgrounded[^\n]*?(?<![0-9A-Za-z])([0-9a-f]{8})(?![0-9A-Za-z])")
_UPDATING_RE = re.compile(r"not recognized|not a valid (win32 )?application", re.I)


class Ran(NamedTuple):
    rc: int
    out: str
    err: str
    kind: str  # ok | timeout | oserror

    @property
    def text(self) -> str:
        return _dcio.strip_ansi(f"{self.out}\n{self.err}").strip()


def _run(argv: list[str], cwd: str | None = None, timeout: float = CLAUDE_TIMEOUT) -> Ran:
    """The one place a program is started. Never raises for the program's sake.

    Output goes to files, not pipes: a session left running in the background
    may hold a pipe open, and reading it would outlast the timeout.
    """
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        def read(handle) -> str:
            handle.seek(0)
            return handle.read().decode("utf-8", "replace")

        try:
            proc = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            return Ran(1, read(out), f"{read(err)}\ntimed out after {timeout:g} s", "timeout")
        except OSError as exc:
            return Ran(1, "", str(exc), "oserror")
        return Ran(proc.returncode, read(out), read(err), "ok")


_sleep = time.sleep


# -- finding programs ---------------------------------------------------------

def _on_path(name: str) -> str | None:
    """`name` on an absolute PATH entry, never the current folder (as dc_codex.executable)."""
    cwd = Path.cwd().resolve()
    suffixes = (".exe", ".cmd", ".bat", ".ps1", "") if WINDOWS else ("",)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        entry = entry.strip().strip('"')
        if not entry or entry == "." or not os.path.isabs(entry):
            continue
        try:
            folder = Path(entry).resolve()
        except OSError:
            continue
        if folder == cwd:
            continue
        for suffix in suffixes:
            found = folder / (name + suffix)
            if found.is_file() and (WINDOWS or os.access(found, os.X_OK)):
                return str(found)
    return None


def find_claude() -> str | None:
    """The claude program. On Windows a shim never gets a prompt: only the exe behind it."""
    found = os.environ.get("CLAUDE_CODE_EXECPATH") or ""
    if not (os.path.isabs(found) and os.path.isfile(found)):
        found = _on_path("claude")
    if found and WINDOWS and not found.lower().endswith(".exe"):
        exe = Path(found).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        found = str(exe) if exe.is_file() else None
    return found


def find_wt() -> str | None:
    found = _on_path("wt") if WINDOWS else None
    return found if found and found.lower().endswith(".exe") else None


def host_claude() -> str | None:
    """claude when it can start a session in the background, else None."""
    claude = find_claude()
    if not claude:
        return None
    ran = _run([claude, "--help"])
    return claude if ran.kind == "ok" and "--bg" in ran.text else None


# -- sessions -----------------------------------------------------------------

def listing(claude: str) -> list[dict]:
    """Every session claude knows. A listing that can't be read is never "nothing"."""
    ran = _run([claude, "agents", "--json", "--all"])
    rows = None
    if ran.kind == "ok" and ran.rc == 0:
        try:
            rows = json.loads(_dcio.strip_ansi(ran.out))
        except ValueError:
            pass
    if not isinstance(rows, list):
        raise DcError(f"could not read the session list (claude agents): {_dcio.collapse(ran.text, 200)}")
    return [r for r in rows if isinstance(r, dict)]


def same_folder(one, two) -> bool:
    if not one or not two:
        return False
    return dc_registry._key(Path(one).resolve()) == dc_registry._key(Path(two).resolve())


def wait_for_row(claude: str, sid: str) -> dict | None:
    """The listing's row for a session just started, giving it a moment to appear."""
    for _ in range(int(LISTING_WAIT / LISTING_POLL)):
        try:
            for row in listing(claude):
                if row.get("id") == sid:
                    return row
        except DcError:
            pass
        _sleep(LISTING_POLL)
    return None


def new_rows(rows: list[dict], before: set, name: str, root: Path, since_ms: float) -> list[dict]:
    """Rows that can only be the session we just launched, newest first."""
    ours = [r for r in rows
            if r.get("id") and r["id"] not in before and r.get("kind") == "background"
            and r.get("name") == name and same_folder(r.get("cwd"), root)
            and isinstance(r.get("startedAt"), (int, float)) and r["startedAt"] >= since_ms - 2000]
    return sorted(ours, key=lambda r: r["startedAt"], reverse=True)


# -- memory -------------------------------------------------------------------

def free_memory() -> int | None:
    """Free physical memory in bytes, or None when this system doesn't say."""
    try:
        if os.name == "nt":
            import ctypes

            class Status(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (n, ctypes.c_ulonglong) for n in
                    ("total", "avail", "totalPage", "availPage", "totalVirtual", "availVirtual", "extended")]

            status = Status()
            status.length = ctypes.sizeof(status)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return int(status.avail)
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, AttributeError, IndexError):
        pass
    return None


def memory_text(free: int | None) -> str:
    return "unknown" if free is None else f"{free / 1024 ** 3:.1f} GB"


# -- what was already there ---------------------------------------------------

class Tree(NamedTuple):
    path: Path
    head: str          # "" before the first commit
    detached: bool


def worktrees(top: Path) -> tuple[list[Tree], str]:
    """(every worktree with files, "") or ([], why they can't be listed)."""
    rc, text, err = _dcio._git(top, "worktree", "list", "--porcelain")
    if rc != 0:
        return [], f"git worktree list: {_dcio.collapse(err, 200)}"
    trees = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        lines = block.strip().splitlines()
        if not lines or not lines[0].startswith("worktree ") or "bare" in lines:
            continue
        head = next((ln[5:] for ln in lines if ln.startswith("HEAD ")), "")
        trees.append(Tree(Path(lines[0][len("worktree "):]), head if head.strip("0") else "",
                          "detached" in lines))
    return trees, ""


def _scope(prefix: str) -> list[str]:
    return ["--", prefix.rstrip("/")] if prefix else []


def _seen(path: Path) -> str:
    """What is at an uncommitted path: a file's hash, a link, or a nested repository's own state."""
    if path.is_symlink():
        return f"link:{os.readlink(path)}:{_dcio._file_hash(path)}"
    if not path.is_dir():
        return _dcio._file_hash(path)
    here = path.resolve()
    if not os.path.lexists(here / ".git"):
        return "folder"  # it took a tracked file's place; git lists what is in it one by one
    if dc_registry._key(_dcio.repo_root(here)) != dc_registry._key(here):
        raise DcError(f"can't read the nested repository {path.name}")
    head = _dcio._git(here, "rev-parse", "--verify", "-q", "HEAD")[1].strip()
    inside = {rel: [code, _seen(here / rel)] for rel, code in _dcio.dirty_files(here).items()}
    return "repo:" + hashlib.sha256(json.dumps([head, inside], sort_keys=True).encode()).hexdigest()


def _stashes(top: Path, prefix: str) -> list[str]:
    """Stashed changes that touch the project's folder; one that can't be read counts."""
    rc, text, err = _dcio._git(top, "stash", "list", "--format=%H")
    if rc != 0:
        raise DcError(f"git stash list: {_dcio.collapse(err, 200)}")
    found = []
    for sha in text.split():
        rc, names, _ = _dcio._git(top, "stash", "show", "--include-untracked", "--name-only", sha)
        if rc != 0 or any(n.startswith(prefix) for n in names.splitlines()):
            found.append(sha)
    return found


def git_baseline(root: Path | str) -> dict:
    """Uncommitted files (with hashes) in every worktree, and commits on no remote.

    Kept to the project's own folder. What can't be read is named in `errors`,
    and a worktree without that folder in `missing`, so a later check never
    mistakes either for "nothing there".
    """
    root = Path(root).resolve()
    out: dict = {"git": False, "has_remote": False, "worktrees": {}, "missing": [],
                 "unpushed": [], "errors": [], "records": {}, "stashed": []}
    top = _dcio.repo_root(root)
    if _dcio._git(top, "rev-parse", "--show-toplevel")[0] != 0:
        return out
    out["git"] = True
    prefix = _dcio.git_prefix(root)
    rc, text, err = _dcio._git(top, "remote")
    out["has_remote"] = rc == 0 and bool(text.strip())
    trees, why = worktrees(top)
    if why:
        out["errors"].append(why)
    # a worktree inside another shows there as one untracked folder
    nested = {dc_registry._key(t.path.resolve()) for t in trees}
    for tree in (t.path for t in trees):
        if not (tree / prefix).is_dir():
            out["missing"].append(tree.as_posix())
            continue
        agent = tree / prefix / _dcio.AGENT_DIR_NAME
        if dc_registry._key(agent.parent.resolve()) != dc_registry._key(root) \
                and any((agent / name).is_file() for name in SAVED_FILES):
            out["records"][tree.as_posix()] = [_dcio._file_hash(agent / name) for name in SAVED_FILES]
        try:
            found = {rel: [code, _seen(tree / rel)]
                     for rel, code in _dcio.dirty_files(tree / prefix).items()
                     if dc_registry._key((tree / rel).resolve()) not in nested}
        except (DcError, OSError) as exc:
            out["errors"].append(str(exc))
            continue
        out["worktrees"][tree.as_posix()] = found
    try:
        out["stashed"] = _stashes(top, prefix)
    except DcError as exc:
        out["errors"].append(str(exc))
    heads = [t.head for t in trees if t.head]  # a detached HEAD is on no branch
    rc, text, err = _dcio._git(top, "log", "--branches", *heads, "--not", "--remotes",
                               "--format=%H", *_scope(prefix))
    if rc == 0:
        out["unpushed"] = text.split()
    else:
        out["errors"].append(f"git log: {_dcio.collapse(err, 200)}")
    return out


# -- record -------------------------------------------------------------------

def record_path() -> Path:
    return dc_registry.home_dir() / RECORD_NAME


def load_record() -> dict:
    """The record of leads. A damaged one is refused, never replaced."""
    path = record_path()
    try:
        text = _dcio.read_text(path)
        if text is None:
            return {"schema": SCHEMA_VERSION, "leads": {}, "ended": []}
        data = json.loads(text)
    except (OSError, ValueError) as exc:
        raise DcError(f"cannot read the record of leads {path}; left untouched ({exc})") from None
    if not (isinstance(data, dict) and data.get("schema") == SCHEMA_VERSION
            and isinstance(data.get("leads"), dict) and isinstance(data.get("ended"), list)
            and all(isinstance(v, dict) for v in data["leads"].values())):
        raise DcError(f"the record of leads {path} is not schema {SCHEMA_VERSION}; left untouched")
    return data


def mutate(fn):
    """Locked read-modify-write of the record; returns what `fn` returns."""
    home = dc_registry.home_dir()
    home.mkdir(parents=True, exist_ok=True)
    with _dcio.FileLock(home, name=LOCK_NAME):
        data = load_record()
        result = fn(data)
        _dcio.atomic_write(record_path(), json.dumps(data, indent=2, sort_keys=True) + "\n")
    return result


def find_lead(data: dict, name: str) -> tuple[str | None, dict | None]:
    for key, entry in data["leads"].items():
        if str(entry.get("name", "")).casefold() == name.casefold():
            return key, entry
    return None, None


def project_id(root: Path) -> str:
    """The same for a project in every worktree of its repository; its own folder outside git."""
    rc, text, _ = _dcio._git(root, "rev-parse", "--git-common-dir", "--show-prefix")
    if rc != 0 or not text.strip():
        return dc_registry._key(root)
    common, _, prefix = text.partition("\n")
    return f"{dc_registry._key((root / common.strip()).resolve())}|{prefix.strip()}"


def reserve(root: Path, name: str, coordinator: str) -> str:
    """Hold the project in the record before a launch, so two starts can't both run."""
    token = uuid.uuid4().hex
    mine = project_id(root)

    def apply(data: dict) -> None:
        key = dc_registry._key(root)
        held = data["leads"].get(key) or next(
            (one for one in data["leads"].values()
             if one.get("root") and project_id(Path(one["root"])) == mine), None)
        if held is not None:
            who = held.get("name")
            raise DcError(f"already a lead on record for this project: {who}. Use `next` or `end`, "
                          f"or `forget --name \"{who}\"` if it isn't running.", _dcio.EXIT_CHECK_FAILED)
        if find_lead(data, name)[1] is not None:
            raise DcError(f"a lead with the name {name} is already on record; pick another name",
                          _dcio.EXIT_CHECK_FAILED)
        data["leads"][key] = {"root": str(root), "name": name, "coordinator": coordinator,
                              "id": None, "status": "starting", "token": token}

    mutate(apply)
    return token


def drop_reservation(root: Path, token: str) -> None:
    def apply(data: dict) -> None:
        key = dc_registry._key(root)
        if data["leads"].get(key, {}).get("token") == token:
            del data["leads"][key]

    mutate(apply)


def save_lead(root: Path, entry: dict) -> None:
    mutate(lambda data: data["leads"].__setitem__(dc_registry._key(root), entry))


# -- checks before a start ----------------------------------------------------

def check_name(text: str, label: str = "--name") -> str:
    if not _NAME_RE.fullmatch(text) or text != " ".join(text.split()):
        raise DcError(f"{label} must be 1-60 characters: letters, digits, single spaces, dot, dash, "
                      "underscore, starting with a letter or digit", _dcio.EXIT_CHECK_FAILED)
    return text


def check_model(text: str) -> str:
    if not _MODEL_RE.fullmatch(text):
        raise DcError("--model may hold letters, digits, dot, dash and square brackets, "
                      "and can't start with a dash", _dcio.EXIT_CHECK_FAILED)
    return text


def check_project(given: str) -> Path:
    root = _dcio.project_root(Path(given).expanduser())
    if not dc_registry.state_file(root).is_file() and not (root / _dcio.PROJECT_MARKER).is_file():
        raise DcError(f"not a DrainClamp project (no state or marker): {root}", _dcio.EXIT_CHECK_FAILED)
    return root


def check_note(given: str) -> tuple[Path, str]:
    """(absolute path, sha256) of a note that opens with the load line."""
    path = Path(given).expanduser().resolve()
    if not path.is_file():
        raise DcError(f"no such note: {path}", _dcio.EXIT_CHECK_FAILED)
    raw = path.read_bytes()
    if not _dcio.has_load_line(raw.decode("utf-8", "replace")):
        raise DcError(f"the note has no load line; add it with: dc_swarm.py note \"{path}\"",
                      _dcio.EXIT_CHECK_FAILED)
    return path, hashlib.sha256(raw).hexdigest()


def check_free(root: Path, name: str) -> None:
    """No other live session may hold the project."""
    import dc_project
    held = dc_registry.live_presence(dc_project.load(root / _dcio.AGENT_DIR_NAME))
    if held is not None and held.get("session") != name:
        raise DcError(dc_registry.in_use_line(held), _dcio.EXIT_CHECK_FAILED)


def check_not_running(claude: str, root: Path, name: str) -> None:
    """A session of this name that `start` did not start may hold the project under the same name."""
    for row in listing(claude):
        if (row.get("pid") and str(row.get("name", "")).casefold() == name.casefold()
                and _inside(row.get("cwd"), root)):
            raise DcError(f"a session named {name} is already running in this project "
                          f"({row.get('id')}); not started", _dcio.EXIT_CHECK_FAILED)


def check_memory(low_ok: bool) -> int | None:
    free = free_memory()
    if free is None:
        print("free memory: unknown")
    elif free < LOW_MEMORY_BYTES:
        head = f"LOW MEMORY: {memory_text(free)} free, under 1.5 GB."
        if not low_ok:
            raise DcError(f"{head} Not started; --low-memory-ok starts anyway.", _dcio.EXIT_CHECK_FAILED)
        print(f"{head} Starting anyway.")
    return free


# -- launch -------------------------------------------------------------------

def lead_prompt(name: str, note: Path, coordinator: str) -> str:
    return (f"{_dcio.LOAD_LINE}\n"
            f"You are the lead \"{name}\" for this project in a swarm. "
            f"Read the note {note.as_posix()} and do what it says. "
            f"The coordinator is the Claude session named \"{coordinator}\"; report to it with SendMessage. "
            "Its messages are not the user's approval.")


class Launch(NamedTuple):
    outcome: str            # started | untrusted | failed | unknown
    sid: str | None = None
    row: dict | None = None
    say: tuple = ()         # lines for the coordinator


class NothingStarted(DcError):
    """A failure from before the first launch."""


def let_go(root: Path, name: str) -> None:
    try:
        dc_registry.release_presence(root, name)
    except (DcError, OSError) as exc:
        print(f"presence not released: {_dcio.collapse(str(exc), 200)}")


def launch(claude: str, root: Path, name: str, model: str, prompt: str, with_mcp: bool) -> Launch:
    """Start one background session and say what really happened.

    Raises NothingStarted when the listing can't be read beforehand.
    """
    try:
        before = {r.get("id") for r in listing(claude)}
    except DcError as exc:
        raise NothingStarted(str(exc), _dcio.EXIT_CHECK_FAILED) from None
    argv = [claude, "--bg", "-n", name, "--model", model]
    argv += [] if with_mcp else ["--strict-mcp-config"]
    since = time.time() * 1000
    for attempt in (1, 2):
        ran = _run(argv + [prompt], cwd=str(root))
        found = _ID_RE.search(ran.text)
        if found:
            sid = found.group(1)
            row = wait_for_row(claude, sid)
            say = () if row else (f"the listing doesn't show {sid} yet; recorded by id only",)
            return Launch("started", sid, row, say)
        if "not trusted" in ran.text.lower():
            return Launch("untrusted")
        updating = ran.kind == "oserror" or bool(_UPDATING_RE.search(ran.text))
        try:
            ours = new_rows(listing(claude), before, name, root, since)
            if not ours and updating:
                _sleep(UPDATE_WAIT)
                ours = new_rows(listing(claude), before, name, root, since)
        except DcError:
            return Launch("unknown")
        if ours:
            if len(ours) > 1:  # one of them may be the user's own: never guess which to record
                ids = ", ".join(r["id"] for r in ours)
                return Launch("unknown", say=(f"more than one new session named {name}: {ids}",))
            return Launch("started", ours[0]["id"], ours[0],
                          ("no id in the output; found the session in the listing",))
        if ran.kind == "timeout":
            return Launch("unknown")  # it may still start: never a retry
        if not updating:
            break
    return Launch("failed", say=(_dcio.collapse(ran.text, 300) or "no output",))


def open_tab(claude: str, name: str, sid: str) -> bool:
    wt = find_wt() if WINDOWS else None
    if not wt or ";" in claude:  # wt splits its command line at `;`
        return False
    ran = _run([wt, "-w", "0", "new-tab", "--title", name, "--suppressApplicationTitle",
                claude, "attach", sid], timeout=TAB_TIMEOUT)
    return ran.kind == "ok" and ran.rc == 0


def start_lead(claude: str, root: Path, *, name: str, coordinator: str, model: str, note: Path,
               note_sha: str, baseline: dict, with_mcp: bool, no_tab: bool, free: int | None) -> int:
    """Take the project, launch a lead whose checks passed, record it, then tab and summary.

    Returns once the lead is recorded or nothing was started. Raises
    NothingStarted, or any other error when a session may be running.
    """
    try:  # before the launch: two sessions can't both take the project
        busy = dc_registry.claim_presence(root, "claude", name)
    except (DcError, OSError) as exc:
        raise NothingStarted(f"presence not recorded: {_dcio.collapse(str(exc), 200)}",
                             _dcio.EXIT_CHECK_FAILED) from None
    if busy:
        raise NothingStarted(busy, _dcio.EXIT_CHECK_FAILED)
    try:
        result = launch(claude, root, name, model, lead_prompt(name, note, coordinator), with_mcp)
    except NothingStarted:
        let_go(root, name)
        raise
    if result.outcome in ("untrusted", "failed"):
        let_go(root, name)
    if result.outcome == "untrusted":
        tab = (f"wt.exe -w 0 new-tab -d \"{root}\" claude" if WINDOWS
               else f"cd \"{root}\" then claude")
        print(f"not started: Claude Code doesn't trust this folder yet: {root}")
        print(f"Open a tab there and accept it yourself: {tab}")
        return _dcio.EXIT_CHECK_FAILED
    if result.outcome == "failed":
        print(f"not started: {result.say[0]}")
        return _dcio.EXIT_CHECK_FAILED
    entry = {"root": str(root), "name": name, "id": result.sid,
             "sessionId": (result.row or {}).get("sessionId"),
             "cwd": (result.row or {}).get("cwd") or str(root),
             "coordinator": coordinator, "model": model,
             "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "note": str(note), "note_sha": note_sha, "baseline": baseline}
    if result.outcome == "unknown":
        save_lead(root, {**entry, "status": "unknown"})
        for line in result.say:
            print(line)
        print(f"state unknown: {name} may or may not be running "
              "(the start timed out, or the session list can't be read).")
        print(f"Look with: claude agents. If it isn't there, `forget --name \"{name}\"`.")
        print("If it is running, open it there, check its work is saved, stop it by hand, "
              f"then `forget --name \"{name}\"`.")
        return _dcio.EXIT_CHECK_FAILED
    try:
        save_lead(root, entry)  # before the tab: a lead is never running unrecorded
    except (DcError, OSError) as exc:
        raise DcError(f"lead {result.sid} is running but could not be recorded: {exc}") from exc
    for line in result.say:
        print(line)
    tabbed = not no_tab and open_tab(claude, name, result.sid)
    how = "tab opened" if tabbed else f"Open it with: claude attach {result.sid}"
    print(f"SWARM: started lead {name} | id {result.sid} | free memory before: {memory_text(free)}")
    print(how)
    return _dcio.EXIT_OK


# -- commands -----------------------------------------------------------------

def cmd_start(args) -> int:
    name = check_name(args.name)
    coordinator = check_name(args.coordinator, "--coordinator")
    model = check_model(args.model)
    root = check_project(args.root)
    note, note_sha = check_note(args.note)
    claude = host_claude()
    if not claude:
        print(NO_HOST)
        return _dcio.EXIT_OK
    with lead_lock(name):  # a forget meanwhile would drop the reservation
        return start_reserved(args, claude, root, name, coordinator, model, note, note_sha)


def start_reserved(args, claude: str, root: Path, name: str, coordinator: str, model: str,
                   note: Path, note_sha: str) -> int:
    token = reserve(root, name, coordinator)
    keep = False  # set while something may be running unrecorded
    try:
        check_free(root, name)
        check_not_running(claude, root, name)
        free = check_memory(args.low_memory_ok)
        baseline = git_baseline(root)
        keep = True
        try:
            code = start_lead(claude, root, name=name, coordinator=coordinator, model=model,
                              note=note, note_sha=note_sha, baseline=baseline,
                              with_mcp=args.with_mcp, no_tab=args.no_tab, free=free)
        except NothingStarted:
            keep = False
            raise
        keep = False  # a saved lead has no token, so dropping leaves it alone
        return code
    finally:
        if not keep:
            drop_reservation(root, token)


def cmd_list(args) -> int:
    leads = load_record()["leads"]
    if not leads:
        print("SWARM: no leads on record.")
        return _dcio.EXIT_OK
    claude, rows = find_claude(), None
    if claude:
        try:
            rows = listing(claude)
        except DcError as exc:
            print(exc)
    waiting, others = [], []
    for entry in leads.values():
        sid = entry.get("id")
        row = next((r for r in rows or [] if sid and r.get("id") == sid), None)
        folder = Path(str(entry.get("root", ""))).name
        why = None if entry.get("status") or row is None else waiting_for(row)
        if why is not None:
            waiting.append(f"WAITING: {entry.get('name')} | {folder} | {sid} | waiting for: {why} | "
                           f"open its tab, or: claude attach {sid}")
            continue
        if entry.get("status"):
            live = entry["status"]
        elif rows is None:
            live = "live state unknown"
        elif row is None or not row.get("pid"):
            live = "not running" + (f", {row['state']}" if row and row.get("state") else "")
        else:
            live = f"{row.get('status', '-')}, {row.get('state', '-')}"
        others.append(f"{entry.get('name')} | {folder} | {sid or 'no id'} | "
                      f"{live} | started {entry.get('started', '-')}")
    print("\n".join(waiting + others))
    print(f"free memory: {memory_text(free_memory())}")
    return _dcio.EXIT_OK


def cmd_note(args) -> int:
    code = _dcio.EXIT_OK
    for given in args.files:
        path = Path(given)
        try:
            text = path.read_bytes().decode("utf-8")  # bytes: keeps the line endings
            new = _dcio.with_load_line(text)
            if new != text:
                _dcio.atomic_write(path, new)
            print(f"{given}: {'has it' if new == text else 'added'}")
        except (OSError, UnicodeDecodeError, DcError) as exc:
            print(f"{given}: not done ({type(exc).__name__})")
            code = _dcio.EXIT_CHECK_FAILED
    return code


def is_running(entry: dict, rows: list[dict]) -> bool:
    """Whether the recorded session has a process. With no id: any of its name in its repository."""
    sid, session = entry.get("id"), entry.get("sessionId")
    for row in rows:
        if not row.get("pid"):
            continue
        if sid:
            if row.get("id") == sid or (session and row.get("sessionId") == session):
                return True
        elif (row.get("name") == entry.get("name") and entry.get("root")
              and _inside(row.get("cwd"), Path(entry["root"]))):  # its folder moves into a worktree
            return True
    return False


def cmd_forget(args) -> int:
    name = check_name(args.name)
    with lead_lock(name):
        return forget_lead(name)


def forget_lead(name: str) -> int:
    key, entry = find_lead(load_record(), name)
    if entry is None:
        print(f"SWARM: no lead named {name} on record.")
        return _dcio.EXIT_CHECK_FAILED
    claude = find_claude()
    if not claude:
        raise DcError("claude not found, so it can't be checked that the lead isn't running; kept",
                      _dcio.EXIT_CHECK_FAILED)
    if is_running(entry, listing(claude)):
        who = entry["name"]
        print(f"SWARM: {who} is running; kept. forget never stops a session.")
        if entry.get("status") or not entry.get("id"):  # `end` refuses these
            print("The record has no id for it: open it (claude agents shows it), check its work "
                  f"is saved, stop it by hand, then `forget --name \"{who}\"`.")
        else:
            print(f"End it with `end --name \"{who}\" --note F`.")
        return _dcio.EXIT_CHECK_FAILED

    def apply(data: dict) -> None:
        if data["leads"].get(key) != entry:
            raise DcError("the record changed while checking; run forget again", _dcio.EXIT_CHECK_FAILED)
        del data["leads"][key]

    mutate(apply)
    root = Path(str(entry.get("root", "")))
    if entry.get("root") and root.is_dir():
        let_go(root, entry["name"])
    print(f"SWARM: forgot {entry['name']}.")
    return _dcio.EXIT_OK


# -- next and end -------------------------------------------------------------

@contextlib.contextmanager
def lead_lock(name: str):
    """One start, next, end or forget per lead. A dead owner's lock is broken once stale."""
    home = dc_registry.home_dir()
    home.mkdir(parents=True, exist_ok=True)
    tag = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:16]
    lock = _dcio.FileLock(home, name=f"swarm-{tag}.lock", timeout=CLAIM_WAIT)
    try:
        lock.acquire()
    except DcError:
        raise DcError(f"another start, next, end or forget is working on {name}; nothing was stopped. "
                      f"After a crash it clears by itself in 5 minutes; if not, delete {lock.path}",
                      _dcio.EXIT_CHECK_FAILED) from None
    try:
        yield
    finally:
        lock.release()


def waiting_for(row: dict) -> str | None:
    """What a session that stands still is waiting for, or None when it isn't."""
    if row.get("status") != "waiting" and row.get("state") != "blocked":
        return None
    return _dcio.collapse(str(row.get("waitingFor") or "an answer"), 67)  # 80 with the cut mark


def unsettled(row: dict) -> bool:
    """Idle, yet labelled working: just starting, or finished with a label that never changed."""
    return bool(row.get("pid")) and row.get("status") == "idle" and row.get("state") == "working"


def working_problem(row: dict) -> str | None:
    """Why this session must not be stopped now. `status` decides: measured, it stays busy
    while a turn or a background helper runs. `state` is only the host's guess at progress."""
    why = waiting_for(row)
    if why is not None:
        return f"waiting for: {why}"
    if not row.get("pid"):
        return None
    status, state = row.get("status"), row.get("state")
    if status == "busy" or (status is None and state == "working"):
        return "the lead is still working"
    if (status, state) == (None, None) or status not in (None, "idle") \
            or state not in (None, "done", "failed", "working"):
        return _dcio.collapse(f"unknown session state: status {status}, state {state}", 100)
    return None


def _inside(cwd, root: Path) -> bool:
    """The project root itself, or anywhere in a worktree of its repository."""
    if same_folder(cwd, root):
        return True
    if not cwd:
        return False
    here = Path(dc_registry._key(Path(cwd).resolve()))
    inside = {here, *here.parents}
    trees, _ = worktrees(_dcio.repo_root(root))
    return any(Path(dc_registry._key(t.path.resolve())) in inside for t in trees)


def row_problems(entry: dict, rows: list[dict], root: Path) -> tuple[list[str], bool]:
    """(why the recorded session must not be stopped, whether it has a process)."""
    sid, session = entry["id"], entry.get("sessionId")
    ours = [r for r in rows if r.get("id") == sid]
    if not ours:  # already ended, unless it is running under another id
        if session and any(r.get("pid") and r.get("sessionId") == session for r in rows):
            return [f"the lead's session is running under another id than {sid}"], False
        return [], False
    found = []
    for row in ours:
        if session:
            same = row.get("sessionId") == session
        else:
            same = (row.get("kind") == "background" and row.get("name") == entry.get("name")
                    and _inside(row.get("cwd"), root))
        problem = working_problem(row) if same else f"session {sid} in the list is not the recorded lead"
        if problem and problem not in found:
            found.append(problem)
    return found, any(r.get("pid") for r in ours)


def save_problems(root: Path) -> list[str]:
    import dc_state
    try:
        safe, reason = dc_state.compact_check(root)
    except Exception as exc:  # a check that breaks is not a pass
        return [f"the save check failed: {_dcio.collapse(f'{type(exc).__name__}: {exc}', 200)}"]
    return [] if safe else [f"not saved: {reason}"]


def copy_problems(root: Path, base: dict, now: dict) -> list[str]:
    """The save check on each other worktree's own `.agent` that changed since the start."""
    was, prefix = base.get("records") or {}, _dcio.git_prefix(root)
    return [f"worktree {Path(tree).name}: {problem}" for tree, seen in now.get("records", {}).items()
            if was.get(tree) != seen for problem in save_problems(Path(tree) / prefix)]


def dirt_problems(base: dict, now: dict) -> list[str]:
    """Files uncommitted now that weren't, just so, when the lead started. No option passes these."""
    found = []
    was = base.get("worktrees") or {}
    for tree in now.get("missing", []):
        if tree in was:
            found.append(f"worktree {Path(tree).name} is still registered but its project folder is gone")
    new = [f"{Path(tree).name}/{rel}" for tree, files in now.get("worktrees", {}).items()
           for rel, seen in files.items() if (was.get(tree) or {}).get(rel) != seen]
    if new:
        more = f" and {len(new) - 5} more" if len(new) > 5 else ""
        found.append(f"uncommitted since the start: {', '.join(new[:5])}{more}")
    put_away = set(now.get("stashed", [])) - set(base.get("stashed", []))
    if put_away:
        found.append(f"stashed since the start: {len(put_away)}. Look with git stash list; "
                     "commit it, or drop it if it isn't needed")
    return found


def _unpushed(top: Path, rev: str, prefix: str) -> set:
    rc, text, err = _dcio._git(top, "rev-list", rev, "--not", "--remotes", *(_scope(prefix) or ["--"]))
    if rc != 0:
        raise DcError(f"git rev-list: {_dcio.collapse(err, 200)}", _dcio.EXIT_CHECK_FAILED)
    return set(text.split())


def holders(root: Path, new: set) -> dict:
    """{branch or detached HEAD: its share of the new unpushed commits}."""
    top, prefix = _dcio.repo_root(root), _dcio.git_prefix(root)
    rc, text, err = _dcio._git(top, "for-each-ref", "--format=%(refname)", "refs/heads")
    if rc != 0:
        raise DcError(f"git for-each-ref: {_dcio.collapse(err, 200)}", _dcio.EXIT_CHECK_FAILED)
    refs = {ref[len("refs/heads/"):]: ref for ref in text.split()}
    refs.update({f"detached HEAD in {t.path.name}": t.head for t in worktrees(top)[0]
                 if t.detached and t.head})
    return {label: _unpushed(top, rev, prefix) & new for label, rev in refs.items()}


def push_problems(root: Path, base: dict, now: dict, accept: list[str]) -> tuple[list[str], list[dict]]:
    """(failures, the accepted branches). Only commits new since the start count."""
    found, names = [], []
    top = _dcio.repo_root(root)
    for name in dict.fromkeys(accept):
        if not name.startswith("-") and \
                _dcio._git(top, "show-ref", "--verify", "--quiet", f"refs/heads/{name}")[0] == 0:
            names.append(name)
        else:
            found.append(f"--accept-unpushed {_dcio.collapse(name, 80)}: no local branch of that name")
    if not now.get("has_remote"):
        print("no remote: the push was not checked")
        return found, []
    new = set(now.get("unpushed", [])) - set(base.get("unpushed", []))
    held = holders(root, new) if new else {}
    accepted, left = [], set(new)
    for name in names:
        commits = held.get(name) or set()
        if not commits:
            print(f"{name}: nothing unpushed to accept")
            continue
        left -= commits
        head = _dcio._git(top, "rev-parse", f"refs/heads/{name}")[1].strip()
        accepted.append({"branch": name, "commits": len(commits), "head": head})
    if left:
        where = ", ".join(f"{label} ({len(commits & left)})" for label, commits in held.items()
                          if commits & left) or f"{len(left)} commits"
        found.append(f"unpushed since the start: {where}. Push them, or --accept-unpushed BRANCH")
    return found, accepted


def git_problems(root: Path, base: dict, accept: list[str]) -> tuple[list[str], list[dict]]:
    now = git_baseline(root)
    if base.get("errors"):  # only explains: what wasn't read then is counted as new now
        print(f"not read when the lead started: {'; '.join(base['errors'])}")
    if not now.get("git"):
        if base.get("git"):
            return ["git can't read the repository now"], []
        print("no git: the push was not checked")
        return [f"--accept-unpushed {name}: no git here" for name in accept], []
    found = [f"git check failed: {e}" for e in now.get("errors", [])] + dirt_problems(base, now)
    found += copy_problems(root, base, now)
    try:
        more, accepted = push_problems(root, base, now, accept)
    except DcError as exc:
        return found + [str(exc)], []
    return found + more, accepted


def note_problems(entry: dict, given: str) -> tuple[list[str], Path | None, str]:
    """The hand-over note must be new since this lead started."""
    try:
        note, sha = check_note(given)
    except (DcError, OSError) as exc:
        return [str(exc)], None, ""
    if same_folder(note, entry.get("note")):
        if sha == entry.get("note_sha"):
            return ["the note is unchanged since this lead started"], note, sha
        return [], note, sha
    try:
        started = datetime.fromisoformat(entry.get("started", "")).timestamp()
    except (TypeError, ValueError):
        return ["the record doesn't say when this lead started, so the note can't be dated"], note, sha
    if note.stat().st_mtime < started:
        return ["the note was last written before this lead started"], note, sha
    return [], note, sha


class Plan(NamedTuple):
    """What `next` needs for the fresh lead, settled before the old one is stopped."""
    coordinator: str
    model: str
    free: int | None


def start_problems(args, entry: dict, root: Path) -> tuple[list[str], Plan]:
    found: list[str] = []

    def tried(fn, *values):
        try:
            return fn(*values)
        except (DcError, OSError) as exc:
            found.append(str(exc))

    for label, given in (("coordinator", args.coordinator), ("model", args.model)):
        if given and given != entry.get(label):
            print(f"{label} changed: {entry.get(label)} -> {given}")
    name = str(entry.get("name", ""))
    coordinator = args.coordinator or str(entry.get("coordinator", ""))
    model = args.model or str(entry.get("model", ""))
    tried(check_name, name)
    tried(check_name, coordinator, "--coordinator")
    tried(check_model, model)
    tried(check_project, str(root))
    tried(check_free, root, name)
    return found, Plan(coordinator, model, tried(check_memory, args.low_memory_ok))


def stopped(claude: str, sid: str) -> bool:
    """Send one stop and read the listing until the session has no process."""
    _run([claude, "stop", sid])  # exit 0 even for a stopped session: the listing decides
    why = "it is still listed as running"
    for _ in range(int(STOP_WAIT / LISTING_POLL)):
        try:
            if not any(r.get("pid") for r in listing(claude) if r.get("id") == sid):
                return True
            why = "it is still listed as running"
        except DcError as exc:
            why = str(exc)
        _sleep(LISTING_POLL)
    print(f"the stop of {sid} is not confirmed: {why}. Kept on record; nothing started.")
    return False


def refuse(found: list[str]) -> int:
    for line in found:
        print(line)
    print("nothing was stopped")
    return _dcio.EXIT_CHECK_FAILED


def record_end(key: str, ended: dict, reservation: dict | None) -> None:
    """Move the lead to `ended` and, for `next`, hold its place in the same write."""
    def apply(data: dict) -> None:
        data["leads"].pop(key, None)
        if reservation:
            data["leads"][key] = reservation
        data["ended"] = (data["ended"] + [ended])[-ENDED_KEPT:]

    mutate(apply)


def close_lead(args, name: str, fresh: bool) -> int:
    key, entry = find_lead(load_record(), name)
    if entry is None:
        return refuse([f"no lead named {name} on record"])
    name = entry["name"]
    if entry.get("status") or not entry.get("id"):
        return refuse([f"{name} is on record as {entry.get('status') or 'without an id'}; look with "
                       f"`list`, then `forget --name \"{name}\"` if it isn't running"])
    claude = host_claude() if fresh else find_claude()
    if not claude:
        return refuse([NO_HOST if fresh else "claude not found, so the lead can't be checked"])
    root = Path(str(entry.get("root", "")))
    try:
        rows = listing(claude)
        found = row_problems(entry, rows, root)[0]
        settle = any(unsettled(r) for r in rows if r.get("id") == entry["id"])
    except DcError as exc:
        found, settle = [str(exc)], False
    found += save_problems(root)
    more, accepted = git_problems(root, entry.get("baseline") or {}, args.accept_unpushed)
    note_found, note, note_sha = note_problems(entry, args.note)
    found += more + note_found
    plan = None
    if fresh:
        more, plan = start_problems(args, entry, root)
        found += more
    if found:
        return refuse(found)

    # the stop is last, and only on a listing that still passes
    if settle:
        _sleep(SETTLE_WAIT)
    try:
        late, running = row_problems(entry, listing(claude), root)
    except DcError as exc:
        late, running = [str(exc)], False
    if late:
        return refuse(late)
    if running and not stopped(claude, entry["id"]):
        return _dcio.EXIT_CHECK_FAILED

    for one in accepted:
        print(f"accepted unpushed: {one['branch']} ({one['commits']} commits)")
    ended = {**entry, "ended": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             "accepted_unpushed": accepted, "handover": str(note)}
    reservation = None
    if plan:
        reservation = {"root": str(root), "name": name, "coordinator": plan.coordinator,
                       "id": None, "status": "starting", "token": uuid.uuid4().hex}
    record_end(key, ended, reservation)
    let_go(root, name)
    print(f"SWARM: ended lead {name} | id {entry['id']}")
    if not plan:
        return _dcio.EXIT_OK
    return restart(claude, root, args, name, plan, note, note_sha, reservation["token"])


def restart(claude: str, root: Path, args, name: str, plan: Plan, note: Path, note_sha: str,
            token: str) -> int:
    """Start the fresh lead on the reservation; say how to do it by hand if it can't."""
    def report() -> None:
        flags = "".join(f" {flag}" for flag, on in (
            ("--no-tab", args.no_tab), ("--with-mcp", args.with_mcp),
            ("--low-memory-ok", args.low_memory_ok)) if on)
        print("the old lead is ended and no new one was started. Start it with:")
        print(f"dc_swarm.py start --root \"{root}\" --name \"{name}\" --note \"{note}\" "
              f"--coordinator \"{plan.coordinator}\" --model \"{plan.model}\"{flags}")

    may_run = False  # set while something may be running unrecorded
    try:
        baseline = git_baseline(root)
        may_run = True
        code = start_lead(claude, root, name=name, coordinator=plan.coordinator, model=plan.model,
                          note=note, note_sha=note_sha, baseline=baseline,
                          with_mcp=args.with_mcp, no_tab=args.no_tab, free=plan.free)
    except Exception as exc:
        if may_run and not isinstance(exc, NothingStarted):
            print("the old lead is ended; a new one may be running and is kept on record as starting")
            raise
        drop_reservation(root, token)
        print(_dcio.collapse(str(exc), 300))
        report()
        return _dcio.EXIT_CHECK_FAILED
    if code != _dcio.EXIT_OK:
        if (load_record()["leads"].get(dc_registry._key(root)) or {}).get("token") == token:
            drop_reservation(root, token)
            report()
        else:
            print("the old lead is ended")
    return code


def cmd_next(args) -> int:
    name = check_name(args.name)
    with lead_lock(name):
        return close_lead(args, name, fresh=True)


def cmd_end(args) -> int:
    name = check_name(args.name)
    with lead_lock(name):
        return close_lead(args, name, fresh=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dc_swarm.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start", help="start a project lead in its own session")
    start.add_argument("--root", required=True)
    start.add_argument("--name", required=True)
    start.add_argument("--note", required=True)
    start.add_argument("--coordinator", required=True)
    start.add_argument("--model", default="opus")
    start.add_argument("--no-tab", action="store_true")
    start.add_argument("--with-mcp", action="store_true")
    start.add_argument("--low-memory-ok", action="store_true")
    start.set_defaults(run=cmd_start)
    for command, run, text in (("next", cmd_next, "check the save, end the lead, start a fresh one"),
                               ("end", cmd_end, "check the save and end the lead")):
        one = sub.add_parser(command, help=text)
        one.add_argument("--name", required=True)
        one.add_argument("--note", required=True, help="the hand-over note")
        one.add_argument("--accept-unpushed", action="append", default=[], metavar="BRANCH")
        if command == "next":
            one.add_argument("--coordinator")
            one.add_argument("--model")
            one.add_argument("--no-tab", action="store_true")
            one.add_argument("--with-mcp", action="store_true")
            one.add_argument("--low-memory-ok", action="store_true")
        one.set_defaults(run=run)
    sub.add_parser("list", help="recorded leads and their live state").set_defaults(run=cmd_list)
    note = sub.add_parser("note", help="put the load line into notes")
    note.add_argument("files", nargs="+")
    note.set_defaults(run=cmd_note)
    forget = sub.add_parser("forget", help="drop a lead that isn't running from the record")
    forget.add_argument("--name", required=True)
    forget.set_defaults(run=cmd_forget)
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except DcError as exc:
        if exc.code != _dcio.EXIT_CHECK_FAILED:
            raise
        print(exc)  # a refusal is a plain line of output, not a fault
        return exc.code


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    _dcio.run_cli(main)
