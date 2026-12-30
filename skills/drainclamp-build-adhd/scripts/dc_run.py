#!/usr/bin/env python3
"""dc_run.py - run one full check: queued, time-limited and measured.

  run [--timeout S] [--max-wait S] [--record ID --digest D [--final]] -- <argv...>
      Exit 0 pass, 2 failed (the command's code is printed), 4 refused argument,
      5 time limit, 6 NOT RUN. The last line is
      `DCRUN: exit N, waited Xs, ran Ys, processes P`.
      Lint, type checks, pytest on 1 or 2 test files and a selftest `--only` of
      1 or 2 suites are quick and take no place, unless they last took over 120 s.
      --record saves pass or fail for that DC:VERIFY entry, if the digest, the
      argv and the folder are the entry's own.
  wait [-t S] FILE[=TEXT]...
      One process that looks every 15 s until every file holds its text
      (default `DCRUN: exit`). Exit 0 all found, 5 time up.

Settings live in `run.json` in DC_QUEUE_DIR, else the DrainClamp home folder:
{"places": 1, "floor_gb": 2.5, "classic": false}.

A new run with the same Claude session, folder and command stops the older one,
which reports NOT RUN.

A run ends everything it started (on Linux and macOS, not a child that starts a
session of its own): when the command ends, past the time limit, when it is replaced,
and when the runner, the process that started it or the Claude session (CLAUDE_PID)
is gone. What the command left behind may print for 2 s more.
Processes are counted on Windows only.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

import _dcio
import dc_registry
import dc_swarm
from _dcio import DcError

QUEUE_ENV = "DC_QUEUE_DIR"
DEFAULTS = {"places": 1, "floor_gb": 2.5, "classic": False}
DEFAULT_TIMEOUT = 1200.0
DEFAULT_MAX_WAIT = 1800.0
POLL_SECONDS = 0.2
REPORT_SECONDS = 60.0
GATE_SECONDS = 30.0
LOOK_SECONDS = 15.0
DEFAULT_WAIT = 1700.0
LINGER_SECONDS = 2.0  # how long what a command left behind may still print
LAST_LINE = "DCRUN: exit"
REPLACED = "NOT RUN: replaced by a newer run of the same command"
ORPHANED = "NOT RUN: stopped because the process that started it, or its session, is gone"
PARTIAL = "cleanup is partial: this run can't have its own job or watchdog, so something may be left running"
NONE_STARTED = 0 if os.name == "nt" else None  # the count of a run that started nothing
SUSPENDED = 0x4
SLOT_ENV = "DC_SLOT"
LOCK_AT = 1 << 30  # the locked byte is past the text, so the text stays readable
TICKET = re.compile(r"\d+-\d+")
_held: set[str] = set()  # this process's tickets not yet dropped

PASS, FAIL, TIMEOUT, NOT_RUN = "PASS", "FAIL", "TIMEOUT", "NOT-RUN"
EXIT_FOR = {PASS: _dcio.EXIT_OK, FAIL: _dcio.EXIT_CHECK_FAILED,
            TIMEOUT: _dcio.EXIT_TIMEOUT, NOT_RUN: _dcio.EXIT_NO_CHECKS}
CMD_META = set('&|<>^%!"\r\n')  # cmd.exe reads these even in an argument list

SLOW_SECONDS = 120.0  # a command that last took longer is full
DURATIONS = "durations.json"  # only the slow commands, beside the queue
PYTHON = re.compile(r"python(\d+(\.\d+)?)?|py")
PYTHON_FLAGS = {"-B", "-E", "-I", "-O", "-u"}
PYTEST_FLAGS = re.compile(r"-[qvxsl]+|--(quiet|verbose|exitfirst|no-header|strict-markers)|--(tb|maxfail|color)=.*")
CHANGES_OR_STAYS = {"-w", "--watch", "-b", "--build", "--unsafe-fixes"}  # a lint with one is full


class Result(NamedTuple):
    status: str              # PASS, FAIL, TIMEOUT or NOT-RUN
    code: int | None         # the command's own exit code; None if it never ended by itself
    waited: float            # seconds in the queue
    ran: float               # seconds running
    processes: int | None    # processes started; None where not counted
    output: str              # stdout and stderr together, or why it didn't run


def base_dir() -> Path:
    """Where `run.json` and `queue/` are."""
    override = os.environ.get(QUEUE_ENV)
    return Path(override).expanduser().resolve() if override else dc_registry.home_dir()


def _valid(key: str, value) -> bool:
    if key == "classic":
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if key == "places":
        return isinstance(value, int) and value >= 1
    return isinstance(value, (int, float)) and 0 <= value < float("inf")


def settings() -> dict:
    """`places`, `floor_gb` and `classic`. A broken file gives the defaults and says so."""
    found = dict(DEFAULTS)
    path = base_dir() / "run.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        return found
    except (OSError, ValueError, RecursionError):
        _say("run.json can't be read, using the defaults")
        return found
    for key, default in DEFAULTS.items():
        if key not in data:
            continue
        if _valid(key, data[key]):
            found[key] = data[key]
        else:
            _say(f"run.json {key} is not usable, using the default {json.dumps(default)}")
    return found


def _say(text: str) -> None:
    print(f"DCRUN: {text}", flush=True)


def _resolve(argv: list[str], cwd: str, env: dict) -> list[str] | None:
    """argv with the program as a full path (`.cmd` shims included), or None if there is none."""
    _dcio.check_argv(argv)
    name = argv[0]
    if os.path.dirname(name):
        # not shutil.which: before Python 3.12 it adds no suffix to a name with a folder
        folder, base = os.path.split(os.path.normpath(os.path.join(cwd, name)))
        found = _dcio.which(base, [folder])
    else:  # a relative PATH entry counts from the command's folder, as in dc_reuse
        found = _dcio.which(name, os.pathsep.join(os.path.join(cwd, p.strip('"'))
                                                  for p in env.get("PATH", os.defpath).split(os.pathsep) if p))
    if not found:
        return None
    found = os.path.abspath(found)
    if os.name == "nt" and found.lower().endswith((".cmd", ".bat")):
        if "%" in found:  # cmd.exe expands it even inside quotes
            raise DcError(f"{name!r} is a batch file, and its path holds '%', which cmd.exe "
                          "would expand", _dcio.EXIT_UNSAFE_COMMAND)
        if any(CMD_META & set(part) for part in argv[1:]):
            raise DcError(f"{name!r} is a batch file, and an argument holds a character "
                          "cmd.exe would read as its own", _dcio.EXIT_UNSAFE_COMMAND)
    return [found, *argv[1:]]


def _command(argv: list[str]) -> list[str] | str:
    """What Popen gets. A batch file is run by cmd.exe, and Windows quotes its path only for a
    space, so `&` or `(` in a folder name would split it: call cmd.exe with the path quoted."""
    if os.name != "nt" or not argv[0].lower().endswith((".cmd", ".bat")):
        return argv
    shell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe")
    line = " ".join([f'"{argv[0]}"', *([subprocess.list2cmdline(argv[1:])] if argv[1:] else [])])
    return f'"{shell}" /d /e:on /v:off /s /c "{line}"'  # /s drops only the outer quotes


# -- quick or full ------------------------------------------------------------

def _program(argv: list[str]) -> str:
    """argv[0] without its folder and Windows suffix, lowercased."""
    name = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return re.sub(r"\.(exe|cmd|bat|ps1)$", "", name)


def _quick_lint(tool: str, args: list[str]) -> bool:
    if any(a in CHANGES_OR_STAYS or a.startswith("--fix") for a in args):
        return False
    if tool == "ruff":
        return args[:1] == ["check"] or (args[:1] == ["format"] and "--check" in args)
    if tool == "black":
        return "--check" in args
    if tool == "tsc":
        return "--noEmit" in args
    if tool == "gofmt":
        return "-l" in args
    return tool in ("eslint", "flake8", "mypy", "pylint", "pyright")


def _quick_pytest(args: list[str], cwd: str) -> bool:
    """1 or 2 existing test files and only options that are known; anything else is full."""
    files, words = 0, iter(args)
    for word in words:
        if word in ("-k", "-m"):
            if next(words, None) is None:
                return False
        elif word == "-p":
            if not next(words, "").startswith("no:"):
                return False
        elif not PYTEST_FLAGS.fullmatch(word):
            path = Path(cwd, word)
            if (word.startswith("-") or path.suffix != ".py" or path.name == "__init__.py"
                    or not path.is_file()):
                return False
            files += 1
    return 1 <= files <= 2


def _quick_selftest(script: str, args: list[str], cwd: str) -> bool:
    """`--only` matching 1 or 2 of the suites beside that script."""
    only, words = None, iter(args)
    for word in words:
        if word == "--only":
            only = next(words, None)
        elif word.startswith("--only="):
            only = word[len("--only="):]
        elif word == "--jobs":
            next(words, None)
        elif not word.startswith("--jobs="):
            return False
    if not only:
        return False
    parents = Path(cwd, script).resolve().parents
    if len(parents) < 4:
        return False
    return 1 <= sum(only in s.stem for s in (parents[3] / "tests").glob("t_*.py")) <= 2


def _duration_key(argv: list[str], cwd: str | Path) -> str:
    """A hash, so that no command line or folder is kept."""
    where = os.path.normcase(os.path.abspath(cwd))
    return hashlib.sha256(json.dumps([_program(argv), argv[1:], where]).encode("utf-8")).hexdigest()[:16]


def _durations() -> dict:
    """Seconds of the slow commands. A file that can't be read says nothing."""
    try:
        data = json.loads((base_dir() / DURATIONS).read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, (int, float))}
    except (OSError, ValueError, RecursionError, AttributeError):
        return {}


def _note_time(argv: list[str], cwd: str, result: Result) -> None:
    """Keep a slow run; forget it when it passes fast. Never changes the run's result."""
    slow = result.ran > SLOW_SECONDS
    if result.status == NOT_RUN or not (slow or result.status == PASS):
        return
    key = _duration_key(argv, cwd)
    if not slow and key not in _durations():
        return
    with contextlib.suppress(OSError, ValueError, DcError):
        if settings()["classic"]:
            return
        base_dir().mkdir(parents=True, exist_ok=True)
        with _gate(base_dir()):
            found = _durations()
            if slow:
                found[key] = round(result.ran, 1)
            else:
                found.pop(key, None)
            _dcio.atomic_write(base_dir() / DURATIONS, json.dumps(found) + "\n")


def is_quick(argv: list[str], cwd: str | Path) -> bool:
    """May this run skip the queue? Only what is read for certain, else full."""
    cwd = os.path.abspath(cwd)
    tool, args = _program(argv), list(argv[1:])
    if PYTHON.fullmatch(tool):
        while args and args[0] in PYTHON_FLAGS:
            args = args[1:]
        if args[:1] == ["-m"] and len(args) > 1:
            tool, args = args[1], args[2:]
        elif args and Path(args[0]).name == "dc_selftest.py":
            tool, args = "selftest", args
        else:
            return False
    elif tool == "npx" and args[:1] in (["eslint"], ["tsc"]):
        tool, args = args[0], args[1:]
    if tool == "pytest":
        quick = _quick_pytest(args, cwd)
    elif tool == "selftest" and args and Path(args[0]).name == "dc_selftest.py":
        quick = _quick_selftest(args[0], args[1:], cwd)
    else:
        quick = _quick_lint(tool, args)
    return quick and _duration_key(argv, cwd) not in _durations()


# -- the queue ----------------------------------------------------------------

def _lock(fd: int) -> bool:
    """Lock one byte of an open file without waiting. The system frees it when the holder dies."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, LOCK_AT, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, LOCK_AT, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _remove(path: Path) -> None:
    with contextlib.suppress(OSError):  # Windows: someone is reading it; the next look removes it
        path.unlink()


@contextlib.contextmanager
def _gate(folder: Path):
    """The short lock that every create, look and removal in the queue happens under."""
    fd = os.open(folder / ".gate", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        end = time.monotonic() + GATE_SECONDS
        while not _lock(fd):
            if time.monotonic() > end:
                raise OSError(f"the queue stayed locked for {GATE_SECONDS:g} s")
            time.sleep(0.02)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _locked(path: Path) -> bool:
    """Is this ticket's holder alive? Call under the gate."""
    if str(path) in _held:
        return True
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return True  # can't tell, so it keeps its place
    try:
        if not _lock(fd):
            return True
        _unlock(fd)
        return False
    finally:
        os.close(fd)


def _info(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _stop_file(ticket: Path) -> Path:
    return ticket.with_name(ticket.name + ".stop")


def _tickets(folder: Path) -> list[Path]:
    """The live tickets, oldest first; dead ones are removed. Call under the gate."""
    live = []
    for path in sorted(folder.iterdir()):
        if not TICKET.fullmatch(path.name):
            continue
        if _locked(path):
            live.append(path)
        else:
            _remove(path)
            _remove(_stop_file(path))
    return live


def _slot_is_live(value: str | None, folder: Path) -> bool:
    """A run inside a queued run has its turn already, while that ticket is still locked."""
    if not value or not folder.is_dir():
        return False
    path = Path(value)
    if not TICKET.fullmatch(path.name) or path.parent != folder:
        return False
    with _gate(folder):
        return _locked(path)


@contextlib.contextmanager
def _ticket(folder: Path, info: dict):
    """A place in the line, held while the block runs.

    A live ticket of the same session, folder and command is the older run of this one: it is
    told to stop. Only this script makes tickets, and no process is ever looked up by its id.
    """
    with _gate(folder):
        live = _tickets(folder)
        if info["session"]:
            for old in live:
                other = _info(old)
                if all(other.get(key) == info[key] for key in ("session", "folder", "argv")):
                    _stop_file(old).write_bytes(b"")
        newest = max((int(p.name.split("-")[0]) for p in live), default=0)
        path = folder / f"{max(time.time_ns(), newest + 1):020d}-{os.getpid()}"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, json.dumps(info).encode("utf-8"))
        if not _lock(fd):
            os.close(fd)
            raise OSError("a new ticket can't be locked")
        _held.add(str(path))
    try:
        yield path
    finally:
        try:
            with _gate(folder):
                _drop(fd, path)
        except OSError:
            _drop(fd, path)


def _drop(fd: int, path: Path) -> None:
    if str(path) in _held:
        _held.discard(str(path))
        _unlock(fd)
        os.close(fd)
        _remove(path)
        _remove(_stop_file(path))


def _wait_turn(folder: Path, mine: Path, config: dict, max_wait: float,
               host: _Host) -> tuple[float, str | None]:
    """(seconds waited, None) at its turn, or (seconds, why not) after `max_wait`."""
    started = time.monotonic()
    floor = config["floor_gb"]
    said_at = None
    unknown_said = False
    while True:
        with _gate(folder):
            ahead = [p for p in _tickets(folder) if p.name < mine.name]
            holders = [_info(p).get("project", "another run") for p in ahead[:config["places"]]]
        short = ""
        if floor > 0:
            free = dc_swarm.free_memory()
            if free is None and not unknown_said:
                unknown_said = True
                _say("free memory unknown, so the memory floor is not checked")
            elif free is not None and free < floor * 1024 ** 3:
                short = f"free {dc_swarm.memory_text(free)} < floor {floor:g} GB"
        waited = time.monotonic() - started
        if _stop_file(mine).exists():
            return waited, REPLACED
        if host.gone():
            return waited, ORPHANED
        if len(ahead) < config["places"] and not short:
            return waited, None
        why = [short] if short else []
        if holders:
            why.append("held by " + ", ".join(holders))
        if waited >= max_wait:
            return waited, f"NOT RUN: waited {waited / 60:.0f} min, {', '.join(why)}"
        if said_at is None or time.monotonic() - said_at >= REPORT_SECONDS:
            said_at = time.monotonic()
            _say(f"waiting, place {len(ahead) + 1} in the queue, {', '.join(why)}")
        time.sleep(min(POLL_SECONDS, max_wait - waited))


def _capped(raw: bytes) -> str:
    """Over the cap, keep the start and the end: a runner puts its failures last."""
    cap = _dcio.MAX_CAPTURE_BYTES
    text = lambda part: _dcio.normalise_output(part.decode("utf-8", errors="replace"))
    if len(raw) <= cap:
        return text(raw)
    return f"{text(raw[:cap // 2])}\n[TRUNCATED at {cap} bytes]\n{text(raw[-(cap // 2):])}"


# -- what a run starts, and who it runs for --------------------------------------

def _kernel():
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, pointer = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
    for name, result, args in (
            ("CreateJobObjectW", handle, [pointer, wintypes.LPCWSTR]),
            ("SetInformationJobObject", wintypes.BOOL, [handle, ctypes.c_int, pointer, dword]),
            ("QueryInformationJobObject", wintypes.BOOL, [handle, ctypes.c_int, pointer, dword, pointer]),
            ("AssignProcessToJobObject", wintypes.BOOL, [handle, handle]),
            ("TerminateJobObject", wintypes.BOOL, [handle, wintypes.UINT]),
            ("OpenProcess", handle, [dword, wintypes.BOOL, dword]),
            ("GetProcessId", dword, [handle]),
            ("GetProcessTimes", wintypes.BOOL, [handle, pointer, pointer, pointer, pointer]),
            ("QueryFullProcessImageNameW", wintypes.BOOL, [handle, dword, wintypes.LPWSTR, pointer]),
            ("WaitForSingleObject", dword, [handle, dword]),
            ("CreateToolhelp32Snapshot", handle, [dword, dword]),
            ("Process32FirstW", wintypes.BOOL, [handle, pointer]),
            ("Process32NextW", wintypes.BOOL, [handle, pointer]),
            ("CloseHandle", wintypes.BOOL, [handle])):
        function = getattr(kernel, name)
        function.restype, function.argtypes = result, args
    return kernel


def _job(kernel):
    """A job that ends its processes when its last handle closes, or None."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("min_set", ctypes.c_size_t),
                    ("max_set", ctypes.c_size_t), ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                    ("scheduling", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

    job = kernel.CreateJobObjectW(None, None)  # not inheritable, so only this process holds it
    if not job:
        return None
    limits = Extended()
    limits.basic.flags = 0x2000  # kill on job close
    if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        kernel.CloseHandle(job)
        return None
    return job


def _assign(kernel, job, proc: subprocess.Popen) -> bool:
    """False where the host's own job forbids another one inside it."""
    return bool(kernel.AssignProcessToJobObject(job, int(proc._handle)))


def _watchdog(group: int) -> tuple[int, int]:
    """(pid, pipe) of a fork that kills `group` once the pipe closes, also when the runner dies."""
    read, write = os.pipe()
    try:
        pid = os.fork()
    except OSError:
        os.close(read)
        os.close(write)
        raise
    if pid == 0:
        try:
            os.setsid()  # a signal to the runner's group must not take the watchdog too
            os.close(write)  # or the pipe never closes
            # Holding any other handle would keep a ticket locked or an output open.
            os.closerange(0, read)
            os.closerange(read + 1, min(os.sysconf("SC_OPEN_MAX"), 65536))
            os.read(read, 1)
            os.killpg(group, signal.SIGKILL)
        finally:
            os._exit(0)
    os.close(read)
    return pid, write


class _Tree:
    """Everything one run starts: its own job on Windows, else its group and a watchdog.

    Each run has its own, so ending one never reaches the caller or another run.
    """

    def __init__(self, proc: subprocess.Popen):
        """`proc` was started with `own_group`, on Windows also suspended: it runs from here on."""
        self.proc, self.job, self.dog = proc, None, None
        if os.name != "nt":
            try:
                self.dog = _watchdog(proc.pid)
            except OSError:
                _say(PARTIAL)
            return
        import ctypes
        from ctypes import wintypes
        self.kernel = _kernel()
        job = _job(self.kernel)
        if job and _assign(self.kernel, job, proc):
            self.job = job
        else:
            if job:
                self.kernel.CloseHandle(job)
            _say(PARTIAL)
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.restype = ctypes.c_long
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        if ntdll.NtResumeProcess(int(proc._handle)) < 0:
            self.close()
            raise OSError("the command can't be resumed")

    def _count(self) -> tuple[int, int]:
        """(started, still running) in the job."""
        import ctypes
        from ctypes import wintypes

        class Accounting(ctypes.Structure):
            _fields_ = [("times", ctypes.c_int64 * 4), ("faults", wintypes.DWORD),
                        ("total", wintypes.DWORD), ("active", wintypes.DWORD),
                        ("terminated", wintypes.DWORD)]

        found = Accounting()
        self.kernel.QueryInformationJobObject(self.job, 1, ctypes.byref(found), ctypes.sizeof(found), None)
        return found.total, found.active

    def processes(self) -> int | None:
        return self._count()[0] if self.job else None

    def active(self) -> bool:
        if self.job:
            return self._count()[1] > 0
        if os.name != "nt":
            try:
                os.killpg(self.proc.pid, 0)
                return True
            except OSError:
                return False
        return self.proc.poll() is None

    def end(self) -> None:
        if self.job:
            self.kernel.TerminateJobObject(self.job, 1)
        _dcio._terminate_tree(self.proc)

    def close(self) -> None:
        """Ends whatever is left."""
        if self.job:
            self.kernel.CloseHandle(self.job)
            self.job = None
        if self.dog:
            pid, pipe = self.dog
            self.dog = None
            os.close(pipe)
            with contextlib.suppress(OSError):
                os.waitpid(pid, 0)


class _Host:
    """The processes a run is for: CLAUDE_PID and the ancestors up to it, else the parent.

    Looked up once a process for each CLAUDE_PID (`_host`). They are only ever waited on.
    """

    def __init__(self, env: dict):
        text = str(env.get("CLAUDE_PID", "")).strip()
        session = int(text) if text.isdigit() and int(text) < 2 ** 31 else 0
        self.parent = os.getppid()
        self.handles: list = []
        self.pids: list[int] = []
        if os.name == "nt":
            self._open_windows(session)
        else:
            self._open_posix(session)

    def _open_posix(self, session: int) -> None:
        chain, pid = [], self.parent
        while pid > 1 and pid not in chain and len(chain) < 64:
            chain.append(pid)
            if pid == session:
                break
            try:
                pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                try:
                    pid = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                                             capture_output=True, timeout=10).stdout)
                except (OSError, ValueError, subprocess.SubprocessError):
                    break
        if session not in chain:
            chain = chain[:1] + [session]
        self.pids = [p for p in chain if p > 1 and self._alive(p)]

    _asked: dict = {}  # pid -> (when ps was asked, alive)

    @classmethod
    def _alive(cls, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        try:  # a zombie still answers
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except (OSError, IndexError):
            pass
        # no /proc (macOS): ask ps, at most once a second a pid, since the watch is frequent
        when, alive = cls._asked.get(pid, (None, True))
        if when is None or time.monotonic() - when >= 1:
            try:
                got = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, timeout=10)
                alive = not got.stdout.strip().startswith(b"Z")
            except (OSError, subprocess.SubprocessError):
                alive = True
            cls._asked[pid] = (time.monotonic(), alive)
        return alive

    def _open_windows(self, session: int) -> None:
        import ctypes
        from ctypes import wintypes
        self.kernel = _kernel()

        class Entry(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                        ("heap", ctypes.c_size_t), ("module", wintypes.DWORD),
                        ("threads", wintypes.DWORD), ("parent", wintypes.DWORD),
                        ("priority", ctypes.c_long), ("flags", wintypes.DWORD),
                        ("exe", wintypes.WCHAR * 260)]

        parents = {}
        snapshot = self.kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot and snapshot != wintypes.HANDLE(-1).value:
            entry = Entry(size=ctypes.sizeof(Entry))
            more = self.kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                parents[entry.pid] = entry.parent
                more = self.kernel.Process32NextW(snapshot, ctypes.byref(entry))
            self.kernel.CloseHandle(snapshot)

        def born(handle) -> int:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not self.kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return 0
            return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime

        def open_(pid: int):
            handle = self.kernel.OpenProcess(0x101000, False, pid)  # wait and query only
            if handle and self.kernel.GetProcessId(handle) != pid:  # Windows rounds an odd id
                self.kernel.CloseHandle(handle)
                return None
            return handle

        chain: dict[int, int] = {}
        own = open_(os.getpid())
        pid, child_born = self.parent, born(own)
        self.kernel.CloseHandle(own)
        while pid and pid not in chain and len(chain) < 64:
            handle = open_(pid)
            if not handle:
                break
            when = born(handle)
            if when > child_born:  # the id was reused: the real parent is gone
                self.kernel.CloseHandle(handle)
                break
            chain[pid], child_born = handle, when
            if pid == session:
                break
            pid = parents.get(pid, 0)
        def launcher(handle) -> bool:
            """Whether it is this venv's python.exe, which only starts the real one and waits."""
            path, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
            if sys.prefix == sys.base_prefix or not self.kernel.QueryFullProcessImageNameW(
                    handle, 0, path, ctypes.byref(size)):
                return False
            with contextlib.suppress(OSError):
                return os.path.samefile(path.value, sys.executable)
            return False

        if session not in chain:
            found, keep = list(chain), 1  # the parent; past a launcher, the one who called it too
            while keep < len(found) and launcher(chain[found[keep - 1]]):
                keep += 1
            for pid in found[keep:]:
                self.kernel.CloseHandle(chain.pop(pid))
            handle = open_(session) if session else None
            if handle:
                chain[session] = handle
        self.handles = list(chain.values())

    def gone(self) -> bool:
        if os.name == "nt":
            return any(self.kernel.WaitForSingleObject(h, 0) == 0 for h in self.handles)
        if self.parent in self.pids and os.getppid() != self.parent:
            return True
        return not all(self._alive(p) for p in self.pids)


_hosts: dict = {}  # CLAUDE_PID -> its _Host, kept for the life of this process


def _host(env: dict) -> _Host:
    """One _Host a session, so one seen alive once also stops the next check, and its open
    handle keeps Windows from giving its id to another process."""
    key = str(env.get("CLAUDE_PID", "")).strip()
    return _hosts.get(key) or _hosts.setdefault(key, _Host(env))


def _watch(tree: _Tree, host: _Host, stop: Path | None, done: threading.Event,
           stopped: list[str]) -> None:
    """While the command runs, end the tree once it is replaced or nobody is left to run it for."""
    while not done.wait(POLL_SECONDS):
        why = REPLACED if stop and stop.exists() else ORPHANED if host.gone() else None
        if why and tree.active():
            stopped.append(why)
            tree.end()
            return


def _read(pipe, parts: list) -> None:
    """Take what a run prints into `parts` until its pipe ends."""
    with contextlib.suppress(OSError, ValueError):
        while True:
            chunk = pipe.read(65536)
            if not chunk:
                return
            parts.append(chunk)


def _run_child(argv: list[str], cwd: str, env: dict, timeout: float,
               waited: float, host: _Host, stop: Path | None = None, on_start=None) -> Result:
    if host.gone():
        return Result(NOT_RUN, None, waited, 0.0, NONE_STARTED, ORPHANED)
    started = time.monotonic()
    group = _dcio.own_group()
    if os.name == "nt":  # nothing may start before it is in the job
        group["creationflags"] |= SUSPENDED
    if on_start:
        on_start()  # the wait is over: the program starts now
    try:
        proc = subprocess.Popen(_command(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                bufsize=0, **group)  # a raw pipe: a reader left behind can't break the exit
        try:
            tree = _Tree(proc)
        except BaseException:
            proc.kill()
            proc.communicate(timeout=10)
            raise
    except OSError as exc:
        return Result(FAIL, None, waited, 0.0, NONE_STARTED,
                      f"cannot run {argv[0]}: {exc.strerror or exc}")
    done, stopped, parts, timed_out = threading.Event(), [], [], False
    watcher = threading.Thread(target=_watch, args=(tree, host, stop, done, stopped), daemon=True)
    reader = threading.Thread(target=_read, args=(proc.stdout, parts), daemon=True)
    try:
        reader.start()
        watcher.start()
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            done.set()
            watcher.join()
        if not timed_out:
            reader.join(LINGER_SECONDS)
        processes = tree.processes()
        tree.end()  # whatever the command left behind
        reader.join(10)
        out = b"".join(parts)
        if not reader.is_alive():
            proc.stdout.close()
    except BaseException:
        tree.end()
        raise
    finally:
        tree.close()
    ran = time.monotonic() - started
    if stopped:
        return Result(NOT_RUN, None, waited, ran, processes, f"{_capped(out)}\n{stopped[0]}")
    if timed_out:
        return Result(TIMEOUT, None, waited, ran, processes,
                      f"{_capped(out)}\nstopped: past the time limit of {timeout:g} s")
    status = PASS if proc.returncode == 0 else FAIL
    return Result(status, proc.returncode, waited, ran, processes, _capped(out))


def execute(argv: list[str], cwd: str | Path | None = None, env: dict | None = None,
            timeout: float = DEFAULT_TIMEOUT, max_wait: float = DEFAULT_MAX_WAIT,
            quick: bool = False, on_start=None) -> Result:
    """Run `argv` (never a shell string) and report it. A refused argv raises DcError."""
    cwd = os.path.abspath(cwd or os.getcwd())
    env = _dcio.child_env(env)
    resolved = _resolve(argv, cwd, env)
    if resolved is None:
        return Result(FAIL, None, 0.0, 0.0, NONE_STARTED, f"command not found: {argv[0]}")
    host = _host(env)  # before the queue, so a session that ends during the wait starts nothing
    result = _take_turn(argv, resolved, cwd, env, timeout, max_wait, quick, host, on_start)
    _note_time(argv, cwd, result)
    return result


def _take_turn(argv: list[str], resolved: list[str], cwd: str, env: dict, timeout: float,
               max_wait: float, quick: bool, host: _Host, on_start=None) -> Result:
    config = settings()
    if quick or config["classic"]:  # classic is read before the queue is touched
        return _run_child(resolved, cwd, env, timeout, 0.0, host, on_start=on_start)
    folder = base_dir() / "queue"
    try:
        if _slot_is_live(env.get(SLOT_ENV), folder):
            return _run_child(resolved, cwd, env, timeout, 0.0, host, on_start=on_start)
        folder.mkdir(parents=True, exist_ok=True)
        info = {"project": dc_registry.display_name(cwd), "folder": cwd, "argv": argv,
                "session": env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDE_PID") or ""}
        with _ticket(folder, info) as mine:
            waited, why = _wait_turn(folder, mine, config, max_wait, host)
            if why:
                return Result(NOT_RUN, None, waited, 0.0, NONE_STARTED, why)
            return _run_child(resolved, cwd, {**env, SLOT_ENV: str(mine)}, timeout, waited, host,
                              _stop_file(mine), on_start=on_start)
    except OSError as exc:
        return Result(NOT_RUN, None, 0.0, 0.0, NONE_STARTED,
                      f"NOT RUN: the queue can't be used ({exc.strerror or exc}); "
                      '"classic": true in run.json runs without it')


def _summary(code: int, result: Result | None = None) -> str:
    waited, ran, processes = ((result.waited, result.ran, result.processes) if result
                              else (0, 0, NONE_STARTED))
    counted = "processes: not counted on this system" if processes is None else f"processes {processes}"
    return f"DCRUN: exit {code}, waited {waited:.1f}s, ran {ran:.1f}s, {counted}"


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 <= value < float("inf"):
        raise argparse.ArgumentTypeError("a number of seconds, 0 or more")
    return value


class _Record:
    """The DC:VERIFY entry a run is for. Refuses unless the run is that entry's own."""

    def __init__(self, entry_id: str | None, digest: str | None, final: bool, argv: list[str]):
        import dc_verify  # here: dc_verify imports this module
        self.verify, self.id, self.final = dc_verify, entry_id, final
        try:
            if not entry_id or not digest:
                raise DcError("--record and --digest go together")
            self.root = _dcio.project_root(None)
            entries = {e["id"]: e for e in dc_verify.stored_entries(self.root)}
            entry = entries.get(entry_id)
            if entry is None:
                raise DcError(f"no DC:VERIFY entry with id '{entry_id}'")
            self.digest = dc_verify.digest_for(entry["argv"], entry.get("cwd", "."))
            if digest != self.digest:
                raise DcError(f"digest mismatch for '{entry_id}': got {digest}, entry hashes to {self.digest}")
            if argv != entry["argv"]:
                raise DcError(f"the command after -- is not the argv of entry '{entry_id}'")
            if _dcio.resolve_cwd(entry.get("cwd", "."), self.root) != Path.cwd().resolve():
                raise DcError(f"run it from the folder of entry '{entry_id}': {entry.get('cwd', '.')}")
            self.agent = _dcio.agent_dir(self.root)
        except (DcError, OSError, ValueError) as exc:
            raise DcError(f"{exc}; nothing was run or recorded", _dcio.EXIT_UNSAFE_COMMAND) from exc

    def start(self) -> None:
        """An older result goes now, so a run that is stopped or killed leaves no pass."""
        self.token = os.urandom(8).hex()  # tells this run from one that starts after it
        self.seen = None
        self.mark()
        self.before = self.verify.tree_fingerprint(self.root)

    def mark(self) -> None:
        """At asking, and again when the program starts: the run that started last is the one
        that saves."""
        self.seen = self.verify.save_record(self.agent, self.id, self.digest, "not-run", "", run=self.token)

    def save(self, result: Result) -> None:
        status = {PASS: "pass", FAIL: "fail", TIMEOUT: "fail"}.get(result.status, "not-run")
        if result.status == FAIL and result.code is None:
            status = "not-run"  # it never started, so nothing was checked
        tree = self.verify.tree_fingerprint(self.root)
        unknown = tree is None or self.before is None  # git could not say
        if tree != self.before:
            _say("the tree changed while it ran (or while it waited), so no pass is saved")
            status, tree = "not-run" if status == "pass" else status, None
        log, fail, text = "", "", None
        if status == "not-run":
            tree = None  # a record with no tree is neither a pass nor a fail
        else:
            path = self.agent / f"dcrun-{re.sub(r'[^A-Za-z0-9_-]', '_', self.id)}.log"
            log, text = str(path), result.output + "\n"
            if status == "fail":
                fail = self.verify.fail_hash(self.verify.log_failure(path, text))
        content = self.verify.content_fingerprint(self.root) if tree else None
        unknown = status == "fail" and (unknown or bool(tree) and not content)
        if self.verify.save_record(self.agent, self.id, self.digest, status, log, tree, fail, self.final,
                                   content=content, unknown=unknown, by=self.token,
                                   log_text=text, seen=self.seen,
                                   # the runner's own exit, never what the program printed
                                   replaced=result.status == NOT_RUN and result.code is None
                                   and (result.output or "").splitlines()[-1:] == [REPLACED]):
            _say(f"recorded {self.id}: {status}")
        else:
            _say(f"{self.id}: its {status} is not saved: {self.verify.why_not_saved(self.agent, self.id)}")


def cmd_run(args, argv: list[str]) -> int:
    result = None
    try:
        record = None
        if args.record is not None or args.digest is not None:
            record = _Record(args.record, args.digest, args.final, argv)
            record.start()
        result = execute(argv, timeout=args.timeout, max_wait=args.max_wait,
                         quick=is_quick(argv, os.getcwd()),
                         on_start=record.mark if record else None)
        if result.output.strip():
            print(result.output.rstrip("\n"))
        if result.status == FAIL and result.code is not None:
            print(f"DCRUN: command failed with code {result.code}")
        if record:
            record.save(result)
    except (DcError, OSError) as exc:
        code = getattr(exc, "code", _dcio.EXIT_CHECK_FAILED)
        print(f"DRAINCLAMP: {exc}", file=sys.stderr, flush=True)
        print(_summary(code, result), flush=True)  # `wait` looks for this line, so it is always there
        return code
    code = EXIT_FOR[result.status]
    print(_summary(code, result), flush=True)
    return code


def cmd_wait(args) -> int:
    wanted = {}
    for item in args.files:
        name, mark, text = (item, "", "") if os.path.isfile(item) else item.partition("=")
        wanted[name] = text if mark and text else LAST_LINE
    end = time.monotonic() + args.time
    while True:
        for name, text in list(wanted.items()):
            try:
                raw = Path(name).read_bytes()
            except OSError:
                continue
            # Windows PowerShell writes a redirected log as UTF-16
            encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
            lines = raw.decode(encoding, errors="replace").splitlines()
            hit = next((line for line in reversed(lines) if text in line), None)
            if hit is not None:
                del wanted[name]
                print(f"{name}: {_dcio.collapse(hit, 200)}", flush=True)
        if not wanted:
            return _dcio.EXIT_OK
        left = end - time.monotonic()
        if left <= 0:
            _say("wait: time up, still missing in " + ", ".join(wanted))
            return _dcio.EXIT_TIMEOUT
        time.sleep(min(args.every, left))


def main() -> int:
    words = sys.argv[1:]
    command: list[str] = []
    if "--" in words:
        cut = words.index("--")
        words, command = words[:cut], words[cut + 1:]
    parser = argparse.ArgumentParser(prog="dc_run.py", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="run a command after -- ")
    run.add_argument("--timeout", type=_seconds, default=DEFAULT_TIMEOUT,
                     help="time limit in seconds, the queue wait outside it")
    run.add_argument("--max-wait", type=_seconds, default=DEFAULT_MAX_WAIT,
                     help="longest wait for a turn, then NOT RUN")
    run.add_argument("--record", metavar="ID", help="save the result for this DC:VERIFY entry")
    run.add_argument("--digest", help="the digest issued with the APPROVAL-REQUIRED record")
    run.add_argument("--final", action="store_true", help="mark that record as made by a final run")
    wait = sub.add_parser("wait", help="wait for the last line of runs in the background")
    wait.add_argument("-t", "--time", type=_seconds, default=DEFAULT_WAIT, help="time limit in seconds")
    wait.add_argument("--every", type=_seconds, default=LOOK_SECONDS, help="seconds between looks")
    wait.add_argument("files", nargs="+", metavar="FILE[=TEXT]")
    try:
        args = parser.parse_args(words)
        if args.action == "wait":
            return cmd_wait(args)
        if not command:
            parser.error("put the command after --")
    except SystemExit as exc:  # `wait` ends on the last line, so a refused run needs one too
        if exc.code and words[:1] == ["run"]:
            print(_summary(exc.code), flush=True)
        raise
    return cmd_run(args, command)


if __name__ == "__main__":
    _dcio.run_cli(main)
