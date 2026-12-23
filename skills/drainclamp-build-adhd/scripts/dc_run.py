#!/usr/bin/env python3
"""dc_run.py - run one full check: queued, time-limited and measured.

  run [--timeout S] [--max-wait S] -- <argv...>
      Exit 0 pass, 2 failed (the command's code is printed), 4 refused argument,
      5 time limit, 6 NOT RUN. The last line is
      `DCRUN: exit N, waited Xs, ran Ys, processes P`.
  wait [-t S] FILE[=TEXT]...
      One process that looks every 15 s until every file holds its text
      (default `DCRUN: exit`). Exit 0 all found, 5 time up.

Settings live in `run.json` in DC_QUEUE_DIR, else the DrainClamp home folder:
{"places": 1, "floor_gb": 2.5, "classic": false}.

A new run with the same Claude session, folder and command stops the older one,
which reports NOT RUN.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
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
LAST_LINE = "DCRUN: exit"
REPLACED = "NOT RUN: replaced by a newer run of the same command"
SLOT_ENV = "DC_SLOT"
LOCK_AT = 1 << 30  # the locked byte is past the text, so the text stays readable
TICKET = re.compile(r"\d+-\d+")
_held: set[str] = set()  # this process's tickets: POSIX drops a lock when any handle on it closes

PASS, FAIL, TIMEOUT, NOT_RUN = "PASS", "FAIL", "TIMEOUT", "NOT-RUN"
EXIT_FOR = {PASS: _dcio.EXIT_OK, FAIL: _dcio.EXIT_CHECK_FAILED,
            TIMEOUT: _dcio.EXIT_TIMEOUT, NOT_RUN: _dcio.EXIT_NO_CHECKS}
CMD_META = set('&|<>^%!"\r\n')  # cmd.exe reads these even in an argument list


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
    """`places`, `floor_gb` and `classic`. A missing or broken file gives the defaults and says so."""
    found = dict(DEFAULTS)
    path = base_dir() / "run.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except FileNotFoundError:
        _say("no run.json, using the defaults")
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
        found = shutil.which(os.path.normpath(os.path.join(cwd, name)))
    else:
        found = shutil.which(name, path=env.get("PATH", os.defpath))
    if not found:
        return None
    found = os.path.abspath(found)
    if os.name == "nt" and found.lower().endswith((".cmd", ".bat")):
        if any(CMD_META & set(part) for part in argv[1:]):
            raise DcError(f"{name!r} is a batch file, and an argument holds a character "
                          "cmd.exe would read as its own", _dcio.EXIT_UNSAFE_COMMAND)
    return [found, *argv[1:]]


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
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, LOCK_AT)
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
            fcntl.lockf(fd, fcntl.LOCK_UN, 1, LOCK_AT)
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


def _wait_turn(folder: Path, mine: Path, config: dict, max_wait: float) -> tuple[float, str | None]:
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


def _watch(proc: subprocess.Popen, stop: Path, done: threading.Event,
           stopped: threading.Event) -> None:
    """While the command runs, end it and what it started once `stop` appears."""
    while not done.wait(POLL_SECONDS):
        if stop.exists() and proc.poll() is None:
            stopped.set()
            _dcio._terminate_tree(proc)
            return


def _run_child(argv: list[str], cwd: str, env: dict, timeout: float,
               waited: float, stop: Path | None = None) -> Result:
    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                **_dcio.own_group())
    except OSError as exc:
        return Result(FAIL, None, waited, 0.0, None, f"cannot run {argv[0]}: {exc.strerror or exc}")
    done, stopped = threading.Event(), threading.Event()
    watcher = threading.Thread(target=_watch, args=(proc, stop, done, stopped), daemon=True) if stop else None
    if watcher:
        watcher.start()
    try:
        out, _, timed_out = _dcio.finish_tree(proc, timeout)
    finally:
        done.set()
        if watcher:
            watcher.join()
    ran = time.monotonic() - started
    if stopped.is_set():
        return Result(NOT_RUN, None, waited, ran, None, f"{_capped(out)}\n{REPLACED}")
    if timed_out:
        return Result(TIMEOUT, None, waited, ran, None,
                      f"{_capped(out)}\nstopped: past the time limit of {timeout:g} s")
    status = PASS if proc.returncode == 0 else FAIL
    return Result(status, proc.returncode, waited, ran, None, _capped(out))


def execute(argv: list[str], cwd: str | Path | None = None, env: dict | None = None,
            timeout: float = DEFAULT_TIMEOUT, max_wait: float = DEFAULT_MAX_WAIT,
            quick: bool = False) -> Result:
    """Run `argv` (never a shell string) and report it. A refused argv raises DcError."""
    cwd = os.path.abspath(cwd or os.getcwd())
    env = dict(os.environ if env is None else env)
    resolved = _resolve(argv, cwd, env)
    if resolved is None:
        return Result(FAIL, None, 0.0, 0.0, None, f"command not found: {argv[0]}")
    config = settings()
    if quick or config["classic"]:  # classic is read before the queue is touched
        return _run_child(resolved, cwd, env, timeout, 0.0)
    folder = base_dir() / "queue"
    try:
        if _slot_is_live(env.get(SLOT_ENV), folder):
            return _run_child(resolved, cwd, env, timeout, 0.0)
        folder.mkdir(parents=True, exist_ok=True)
        info = {"project": dc_registry.display_name(cwd), "folder": cwd, "argv": argv,
                "session": env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDE_PID") or ""}
        with _ticket(folder, info) as mine:
            waited, why = _wait_turn(folder, mine, config, max_wait)
            if why:
                return Result(NOT_RUN, None, waited, 0.0, None, why)
            return _run_child(resolved, cwd, {**env, SLOT_ENV: str(mine)}, timeout, waited,
                              _stop_file(mine))
    except OSError as exc:
        return Result(NOT_RUN, None, 0.0, 0.0, None,
                      f"NOT RUN: the queue can't be used ({exc.strerror or exc}); "
                      '"classic": true in run.json runs without it')


def _summary(code: int, result: Result | None = None) -> str:
    waited, ran, processes = (result.waited, result.ran, result.processes) if result else (0, 0, None)
    counted = "not counted" if processes is None else processes
    return f"DCRUN: exit {code}, waited {waited:.1f}s, ran {ran:.1f}s, processes {counted}"


def _seconds(text: str) -> float:
    value = float(text)
    if not 0 <= value < float("inf"):
        raise argparse.ArgumentTypeError("a number of seconds, 0 or more")
    return value


def cmd_run(args, argv: list[str]) -> int:
    try:
        result = execute(argv, timeout=args.timeout, max_wait=args.max_wait)
    except DcError as exc:
        print(f"DRAINCLAMP: {exc}", file=sys.stderr, flush=True)
        print(_summary(exc.code), flush=True)  # `wait` looks for this line, so it is always there
        return exc.code
    if result.output.strip():
        print(result.output.rstrip("\n"))
    if result.status == FAIL and result.code is not None:
        print(f"DCRUN: command failed with code {result.code}")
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
                lines = Path(name).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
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
    wait = sub.add_parser("wait", help="wait for the last line of runs in the background")
    wait.add_argument("-t", "--time", type=_seconds, default=DEFAULT_WAIT, help="time limit in seconds")
    wait.add_argument("--every", type=_seconds, default=LOOK_SECONDS, help="seconds between looks")
    wait.add_argument("files", nargs="+", metavar="FILE[=TEXT]")
    args = parser.parse_args(words)
    if args.action == "wait":
        return cmd_wait(args)
    if not command:
        parser.error("put the command after --")
    return cmd_run(args, command)


if __name__ == "__main__":
    _dcio.run_cli(main)
