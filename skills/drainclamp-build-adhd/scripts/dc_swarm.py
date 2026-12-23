#!/usr/bin/env python3
"""Swarm mode, run by the coordinator: each project lead is its own Claude Code session.

    dc_swarm.py start --root R --name N --note F --coordinator C
    dc_swarm.py list | note F... | forget --name N

Claude and Windows Terminal get argument lists, never a shell. The record of
leads is `~/.drainclamp/swarm.json`. Nothing here writes a trust setting, and
nothing removes a session.
"""

from __future__ import annotations

import argparse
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

def git_baseline(root: Path | str) -> dict:
    """Uncommitted files (with hashes) in every worktree, and commits on no remote.

    Kept to the project's own folder. What can't be read is named in `errors`,
    so a later check never mistakes it for "nothing there".
    """
    root = Path(root).resolve()
    out: dict = {"git": False, "has_remote": False, "worktrees": {}, "unpushed": [], "errors": []}
    top = _dcio.repo_root(root)
    if _dcio._git(top, "rev-parse", "--show-toplevel")[0] != 0:
        return out
    out["git"] = True
    prefix = _dcio.git_prefix(root)
    rc, text, err = _dcio._git(top, "remote")
    out["has_remote"] = rc == 0 and bool(text.strip())
    rc, text, err = _dcio._git(top, "worktree", "list", "--porcelain")
    if rc != 0:
        out["errors"].append(f"git worktree list: {_dcio.collapse(err, 200)}")
    for block in text.replace("\r\n", "\n").split("\n\n") if rc == 0 else []:
        lines = block.strip().splitlines()
        if not lines or not lines[0].startswith("worktree ") or "bare" in lines:
            continue
        tree = Path(lines[0][len("worktree "):])
        if not (tree / prefix).is_dir():
            continue
        try:
            found = _dcio.dirty_files(tree / prefix)
        except DcError as exc:
            out["errors"].append(str(exc))
            continue
        out["worktrees"][tree.as_posix()] = {
            rel: [code, _dcio._file_hash(tree / rel)] for rel, code in found.items()}
    scope = ["--", prefix.rstrip("/")] if prefix else []
    rc, text, err = _dcio._git(top, "log", "--branches", "--not", "--remotes", "--format=%H", *scope)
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


def reserve(root: Path, name: str, coordinator: str) -> str:
    """Hold the project in the record before a launch, so two starts can't both run."""
    token = uuid.uuid4().hex

    def apply(data: dict) -> None:
        key = dc_registry._key(root)
        held = data["leads"].get(key)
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
            say = ["no id in the output; found the session in the listing"]
            if len(ours) > 1:
                others = ", ".join(r["id"] for r in ours[1:])
                say.append(f"more than one new session named {name}; also: {others}. "
                           "Tell the coordinator to look.")
            return Launch("started", ours[0]["id"], ours[0], tuple(say))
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
    """Launch a lead whose checks passed, record it, then presence, tab and summary.

    Returns once the lead is recorded or nothing was started. Raises
    NothingStarted, or any other error when a session may be running.
    """
    result = launch(claude, root, name, model, lead_prompt(name, note, coordinator), with_mcp)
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
        print(f"state unknown: {name} may or may not be running; the session list can't be read.")
        print(f"Look with: claude agents. Then `forget --name \"{name}\"` if it isn't there.")
        return _dcio.EXIT_CHECK_FAILED
    try:
        save_lead(root, entry)  # before the tab: a lead is never running unrecorded
    except (DcError, OSError) as exc:
        raise DcError(f"lead {result.sid} is running but could not be recorded: {exc}") from exc
    for line in result.say:
        print(line)
    try:
        busy = dc_registry.claim_presence(root, "claude", name)
        if busy:
            print(busy)
    except (DcError, OSError) as exc:
        print(f"presence not recorded: {_dcio.collapse(str(exc), 200)}")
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
    token = reserve(root, name, coordinator)
    keep = False  # set while something may be running unrecorded
    try:
        check_free(root, name)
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
    for entry in leads.values():
        sid = entry.get("id")
        row = next((r for r in rows or [] if sid and r.get("id") == sid), None)
        if entry.get("status"):
            live = entry["status"]
        elif rows is None:
            live = "live state unknown"
        elif row is None or not row.get("pid"):
            live = "not running" + (f", {row['state']}" if row and row.get("state") else "")
        else:
            live = f"{row.get('status', '-')}, {row.get('state', '-')}"
        print(f"{entry.get('name')} | {Path(str(entry.get('root', ''))).name} | {sid or 'no id'} | "
              f"{live} | started {entry.get('started', '-')}")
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
    """Whether the recorded session has a process. With no id: any of its name in its folder."""
    sid, session = entry.get("id"), entry.get("sessionId")
    for row in rows:
        if not row.get("pid"):
            continue
        if sid:
            if row.get("id") == sid or (session and row.get("sessionId") == session):
                return True
        elif row.get("name") == entry.get("name") and same_folder(row.get("cwd"), entry.get("root")):
            return True
    return False


def cmd_forget(args) -> int:
    name = check_name(args.name)
    key, entry = find_lead(load_record(), name)
    if entry is None:
        print(f"SWARM: no lead named {name} on record.")
        return _dcio.EXIT_CHECK_FAILED
    claude = find_claude()
    if not claude:
        raise DcError("claude not found, so it can't be checked that the lead isn't running; kept",
                      _dcio.EXIT_CHECK_FAILED)
    if is_running(entry, listing(claude)):
        print(f"SWARM: {entry['name']} is running; kept. forget never stops a session.")
        return _dcio.EXIT_CHECK_FAILED

    def apply(data: dict) -> None:
        if data["leads"].get(key) != entry:
            raise DcError("the record changed while checking; run forget again", _dcio.EXIT_CHECK_FAILED)
        del data["leads"][key]

    mutate(apply)
    root = Path(str(entry.get("root", "")))
    if entry.get("root") and root.is_dir():
        try:
            dc_registry.release_presence(root, entry["name"])
        except (DcError, OSError) as exc:
            print(f"presence not released: {_dcio.collapse(str(exc), 200)}")
    print(f"SWARM: forgot {entry['name']}.")
    return _dcio.EXIT_OK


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
