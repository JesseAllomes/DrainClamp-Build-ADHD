"""Windows lock + atomic write checks for _dcio.py (skeleton step 2)."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
sys.path.insert(0, str(SCRIPTS))
import _dcio  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


tmp = Path(tempfile.mkdtemp(prefix="dcio-"))

# 1. plain replacement of an existing file
target = tmp / "state.md"
_dcio.atomic_write(target, "one\n")
_dcio.atomic_write(target, "two\n")
check("replaces an existing file", target.read_text(encoding="utf-8") == "two\n")

# 1a. a TRANSIENT external reader is waited out, not failed on
import threading  # noqa: E402

holder = open(target, "r", encoding="utf-8")


def _release_soon():
    time.sleep(0.6)
    holder.close()


threading.Thread(target=_release_soon, daemon=True).start()
t0 = time.monotonic()
try:
    _dcio.atomic_write(target, "three\n")
    transient_ok = target.read_text(encoding="utf-8") == "three\n"
    err = f"waited {time.monotonic() - t0:.2f}s"
except _dcio.DcError as exc:
    transient_ok, err = False, str(exc)
check("transient external reader is retried through", transient_ok, err)

# 1b. a PERSISTENT holder fails loudly and leaves the old content intact.
#
# This is Windows behaviour and cannot be reproduced elsewhere: os.replace over
# a file another process holds open raises there, while POSIX permits it and
# the write correctly succeeds. Asserting it on POSIX would report a platform
# difference as a defect, which is the same dishonesty as letting an absent
# runner read as a passing test -- so it is declared unverifiable here rather
# than failed.
if os.name == "nt":
    stuck = open(target, "r", encoding="utf-8")
    try:
        _dcio.REPLACE_RETRY_SECONDS = 0.4  # keep the test quick
        try:
            _dcio.atomic_write(target, "four\n")
            raised = False
        except _dcio.DcError as exc:
            raised = "holding the file open" in str(exc)
        intact = target.read_text(encoding="utf-8") == "three\n"
    finally:
        stuck.close()
        _dcio.REPLACE_RETRY_SECONDS = 5.0
    check("persistent holder raises DcError", raised)
else:
    intact = None
    print("SKIP  persistent holder raises DcError  "
          "(POSIX permits replace over an open handle)")
if intact is None:
    print("SKIP  failed write leaves previous content intact  (Windows-only)")
else:
    check("failed write leaves previous content intact", intact)

# no temp turds left behind, even after the failure
leftovers = [p.name for p in tmp.iterdir() if p.name.startswith(".state.md")]
check("no temp files left after write or failure", not leftovers, str(leftovers))

# 2. exclusive acquisition
lock_a = _dcio.FileLock(tmp, timeout=0.5)
lock_a.acquire()
lock_b = _dcio.FileLock(tmp, timeout=0.5)
try:
    lock_b.acquire()
    exclusive = False
except _dcio.DcError:
    exclusive = True
check("second acquire blocks while first is held", exclusive)
lock_a.release()
lock_b2 = _dcio.FileLock(tmp, timeout=0.5)
lock_b2.acquire()
check("lock is reacquirable after release", True)
lock_b2.release()

# 3. a lock owned by a LIVE pid is not broken, even when old
live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
try:
    (tmp / _dcio.LOCK_NAME).write_text(
        json.dumps({"pid": live.pid, "acquired": time.time() - 10_000}), encoding="utf-8"
    )
    lk = _dcio.FileLock(tmp, timeout=0.4)
    try:
        lk.acquire()
        broke_live = True
    except _dcio.DcError:
        broke_live = False
    check("stale-aged lock with LIVE owner is not broken", not broke_live)
finally:
    live.kill()
    live.wait()

# 4. a lock owned by a DEAD pid, aged out, is broken
dead = subprocess.Popen([sys.executable, "-c", "pass"])
dead.wait()
(tmp / _dcio.LOCK_NAME).write_text(
    json.dumps({"pid": dead.pid, "acquired": time.time() - 10_000}), encoding="utf-8"
)
# The dead-PID check shells out to tasklist on Windows (over a second on a busy machine).
lk = _dcio.FileLock(tmp, timeout=5.0)
try:
    lk.acquire()
    broke_dead = True
except _dcio.DcError:
    broke_dead = False
check("aged lock with DEAD owner is broken", broke_dead)
lk.release()

# 5. a DEAD owner that has NOT aged out is still not broken
dead2 = subprocess.Popen([sys.executable, "-c", "pass"])
dead2.wait()
(tmp / _dcio.LOCK_NAME).write_text(
    json.dumps({"pid": dead2.pid, "acquired": time.time()}), encoding="utf-8"
)
lk2 = _dcio.FileLock(tmp, timeout=0.4)
try:
    lk2.acquire()
    early = True
except _dcio.DcError:
    early = False
check("fresh lock is not broken even when owner is dead", not early)
try:
    (tmp / _dcio.LOCK_NAME).unlink()
except OSError:
    pass

# 5a. an empty lock (owner between create and write) is owned until the file ages out
(tmp / _dcio.LOCK_NAME).write_text("", encoding="utf-8")
try:
    _dcio.FileLock(tmp, timeout=0.4).acquire()
    stolen = True
except _dcio.DcError:
    stolen = False
check("a fresh empty lock is not broken", not stolen)
old = time.time() - _dcio.LOCK_STALE_SECONDS - 60
os.utime(tmp / _dcio.LOCK_NAME, (old, old))
lk_empty = _dcio.FileLock(tmp, timeout=2.0)
try:
    lk_empty.acquire()
    aged = True
except _dcio.DcError as exc:
    aged = exc
check("an aged empty lock is broken", aged is True, str(aged))
if aged is True:
    lk_empty.release()

# 5b. Windows races between holders and waiters (e1: flaky concurrent appends).
# A waiter reading the lock made the holder's delete fail (WinError 32), which
# stranded the lock until every other waiter timed out.
import threading  # noqa: E402

held = _dcio.FileLock(tmp, timeout=0.5)
held.acquire()
reader = open(tmp / _dcio.LOCK_NAME, encoding="utf-8")
threading.Timer(0.3, reader.close).start()
try:
    held.release()
    released = True
except OSError as exc:
    released = exc
check("release waits out a transient reader instead of stranding the lock",
      released is True and not (tmp / _dcio.LOCK_NAME).exists(), str(released))

# Creating the lock while the last holder's file is still delete-pending raises
# PermissionError on Windows: that is a busy lock, not a crash.
real_open, raised = os.open, []


def delete_pending(path, flags, *rest):
    if not raised and os.name == "nt" and str(path).endswith(_dcio.LOCK_NAME):
        raised.append(path)
        raise PermissionError(13, "Permission denied", str(path))
    return real_open(path, flags, *rest)


os.open = delete_pending
try:
    lk3 = _dcio.FileLock(tmp, timeout=1.0)
    lk3.acquire()
    retried = True
except (OSError, _dcio.DcError) as exc:
    retried = exc
finally:
    os.open = real_open
check("a delete-pending lock file is retried, not raised", retried is True, str(retried))
if retried is True:
    lk3.release()

# An ACL denial is not a busy lock: on timeout it is named, not blamed on a peer.
def always_denied(path, flags, *rest):
    if str(path).endswith(_dcio.LOCK_NAME):
        raise PermissionError(13, "Permission denied", str(path))
    return real_open(path, flags, *rest)


os.open = always_denied
try:
    _dcio.FileLock(tmp, timeout=0.3).acquire()
    denied = "acquired"
except (OSError, _dcio.DcError) as exc:
    denied = exc
finally:
    os.open = real_open
if os.name == "nt":
    check("a lasting permission denial is reported as one",
          isinstance(denied, _dcio.DcError) and "permission denied" in str(denied)
          and "another DrainClamp process" not in str(denied), str(denied))
else:
    check("a permission denial off Windows raises at once",
          isinstance(denied, PermissionError), str(denied))

# 6. _process_alive agrees with reality
check("_process_alive(self) is True", _dcio._process_alive(os.getpid()))
check("_process_alive(dead pid) is False", not _dcio._process_alive(dead.pid))

# 7. path containment
root = tmp / "repo"
(root / "pkg").mkdir(parents=True)
check("subdir is within root", _dcio.is_within(root / "pkg", root))
check("root is within root", _dcio.is_within(root, root))
check("sibling is not within root", not _dcio.is_within(tmp / "elsewhere", root))

# 8. load line: under the title, once, line endings and byte order mark kept
LINE = _dcio.LOAD_LINE
titled = _dcio.with_load_line("# Restart\nstep one\n")
check("load line goes under the title", titled == f"# Restart\n{LINE}\nstep one\n", repr(titled))
check("load line goes first without a title",
      _dcio.with_load_line("step one\n") == f"{LINE}\n\nstep one\n")
check("a second pass changes nothing", _dcio.with_load_line(titled) == titled)
crlf = _dcio.with_load_line("\ufeff# Restart\r\nstep one\r\n")
check("CRLF and byte order mark are kept",
      crlf == f"\ufeff# Restart\r\n{LINE}\r\nstep one\r\n", repr(crlf))
for ends in ("# T\na\nb\nc\nd\ne\nf\r\ng\n", "# T\r\na\nb\nc\nd\ne\nf\n"):
    mixed = _dcio.with_load_line(ends)
    check("mixed line endings: the line goes under the title, once",
          _dcio.has_load_line(mixed) and mixed.splitlines()[:3] == ["# T", LINE, "a"]
          and _dcio.with_load_line(mixed) == mixed and mixed.replace(LINE, "", 1).endswith(ends[5:]), mixed)
check("an empty note gets the line", _dcio.has_load_line(_dcio.with_load_line("")))
check("a title with no newline gets the line on its own row",
      _dcio.with_load_line("# Restart").splitlines()[:2] == ["# Restart", LINE])
check("a line stamped by hand counts",
      _dcio.has_load_line(f"# T\n\n**First load DrainClamp: `{_dcio.SKILL_ID}`.**\n"))
check("a line far down the note does not count",
      not _dcio.has_load_line("a\nb\nc\nd\ne\n" + LINE))
check("a line that only names the skill does not count",
      not _dcio.has_load_line(f"about {_dcio.SKILL_ID}\n"))
check("a line with a version number does not count",
      not _dcio.has_load_line(f"load {_dcio.SKILL_ID} from 1.21.4/skills\n"))

# 9. a time limit stops the whole tree: the clean-tree check's command has a child that holds
# the output pipes
TREE = (
    "import subprocess, sys\n"
    "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
    "open(sys.argv[1], 'w').write(str(kid.pid))\n"
    "kid.wait()\n")
repo, pid_file, kid = tmp / "treerepo", tmp / "kid.pid", 0
repo.mkdir()
(repo / "tree.py").write_text(TREE, encoding="utf-8")
for args in (("init", "-q"), ("add", "tree.py"),
             ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "t")):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
scratch = Path(tempfile.mkdtemp(prefix="dcio-scratch-"))
limit, _dcio.CLEAN_TREE_TIMEOUT = _dcio.CLEAN_TREE_TIMEOUT, 4
try:
    started = time.monotonic()
    why = _dcio._clean_tree(repo, "", "HEAD", [sys.executable, "tree.py", str(pid_file)], scratch)
    took = time.monotonic() - started
    kid = int(pid_file.read_text())
    check("a clean-tree check returns at its limit", why == "clean-tree check timed out"
          and took < 20, f"{took:.1f}s {why}")
    for _ in range(50):
        if not _dcio._process_alive(kid):
            break
        time.sleep(0.1)
    check("and the grandchild is gone", not _dcio._process_alive(kid), str(kid))
finally:
    _dcio.CLEAN_TREE_TIMEOUT = limit
    if kid and _dcio._process_alive(kid):
        os.kill(kid, signal.SIGTERM)
    _dcio._rmtree(scratch)

# 9a. the same when the first process has already exited and only its child holds the pipes
def gone(pid):
    end = time.monotonic() + 5
    while time.monotonic() < end:
        if not _dcio._process_alive(pid):
            return True
        time.sleep(0.1)
    os.kill(pid, signal.SIGTERM)
    return False


pid_file.unlink()
started = time.monotonic()
done = _dcio.run_tree([sys.executable, "-c", TREE.replace("kid.wait()", "print('said')"), str(pid_file)], 4)
took = time.monotonic() - started
check("a call whose first process has exited returns at its limit",
      done.returncode is None and took < 20, f"{took:.1f}s {done}")
check("the child it left behind is stopped", gone(int(pid_file.read_text())))
check("what was printed before is kept", done.stdout.strip() == b"said", str(done))

# 9b. an interrupt while waiting stops the tree and comes out
pid_file.unlink()
proc = subprocess.Popen([sys.executable, "-c", TREE, str(pid_file)], stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, **_dcio.own_group())


def interrupt(*_args, **_kw):
    for _ in range(200):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.05)
    raise KeyboardInterrupt


proc.communicate = interrupt
try:
    _dcio.finish_tree(proc, 30)
    came_out = False
except KeyboardInterrupt:
    came_out = True
check("an interrupt comes out of the wait", came_out)
check("and stops the process and its child", proc.poll() is not None and gone(int(pid_file.read_text())))
proc.stdout.close()
proc.stderr.close()

# 9c. a run that ends in time leaves what it started alone
pid_file.unlink()
quiet_kid = TREE.replace("'-c', 'import time; time.sleep(120)']",
                         "'-c', 'import time; time.sleep(120)'], stdin=subprocess.DEVNULL, "
                         "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL")
done = _dcio.run_tree([sys.executable, "-c", quiet_kid.replace("kid.wait()", ""), str(pid_file)], 20)
kid = int(pid_file.read_text())
check("a run that ends in time stops nothing", done.returncode == 0 and _dcio._process_alive(kid), str(done))
os.kill(kid, signal.SIGTERM)

# 10. output over the cap keeps its start and its end, where the failure summary is
LOUD = ("import sys\n"
        "out = getattr(sys, sys.argv[1])\n"
        "out.write('first line\\n' + 'a passing line\\n' * 20000 + 'FAILED: the last check\\n')\n")
for stream in ("stdout", "stderr"):
    r = _dcio.run_sandboxed([sys.executable, "-c", LOUD, stream], tmp)
    got = getattr(r, stream)
    check(f"long {stream} keeps a failure at its end",
          _dcio.first_failure_line(r.output) == "FAILED: the last check",
          _dcio.first_failure_line(r.output))
    check(f"long {stream} keeps its start, with the marker in between",
          r.truncated and got.startswith("first line")
          and f"\n[TRUNCATED at {_dcio.MAX_CAPTURE_BYTES} bytes]\n" in got
          and len(got) < _dcio.MAX_CAPTURE_BYTES + 100, f"{len(got)} chars")

# 11. one `rev-parse` answers top level and prefix, once per process and folder
starts = []


class Counting(subprocess.Popen):
    def __init__(self, args, *rest, **kw):
        if list(args)[:1] == ["git"]:
            starts.append(list(args))
        super().__init__(args, *rest, **kw)


real_popen, subprocess.Popen = subprocess.Popen, Counting


def git_starts(fn):
    starts.clear()
    result = fn()
    return result, len(starts)


def where(folder):
    return _dcio.repo_root(folder), _dcio.git_prefix(folder)


repo = (tmp / "where").resolve()
sub = repo / "a b"
sub.mkdir(parents=True)
check("outside git: the folder itself and no prefix", where(sub) == (sub, ""), str(where(sub)))
missing = repo / "nowhere"
check("a missing folder: itself and no prefix", where(missing) == (missing, ""))
subprocess.run(["git", "init", "-q", str(repo)], capture_output=True, timeout=60)
check("a repository made after the first call is seen", where(sub) == (repo, "a b/"), str(where(sub)))
where(repo)
got, n = git_starts(lambda: (where(repo), where(sub), _dcio.project_head(sub)))
check("top level and prefix are not asked again", n == 0, f"{n} starts")
check("and are the same answers", got[0] == (repo, "") and got[1] == (repo, "a b/")
      and got[2] == ["log", "-1", "--format=%H", "--", "."], str(got))
fresh = sub / "c"
fresh.mkdir()
got, n = git_starts(lambda: where(fresh))
check("a new folder costs one start for both", got == (repo, "a b/c/") and n == 1, f"{got} {n}")
here = os.getcwd()
os.chdir(sub)
check("no argument follows the current folder", _dcio.repo_root() == repo)
os.chdir(here)
subprocess.run(["git", "init", "-q", str(fresh)], capture_output=True, timeout=60)
check("a repository made inside a cached folder is seen", where(fresh) == (fresh, ""), str(where(fresh)))
os.rename(fresh / ".git", fresh / "git-off")
check("a repository taken away is not remembered", where(fresh) == (repo, "a b/c/"), str(where(fresh)))
lone = (tmp / "lone").resolve()
(lone / "d").mkdir(parents=True)
subprocess.run(["git", "init", "-q", str(lone)], capture_output=True, timeout=60)
first = where(lone / "d")
os.rename(lone / ".git", lone / "git-off")
check("a lone repository taken away leaves the folder itself",
      first == (lone, "d/") and where(lone / "d") == (lone / "d", ""), f"{first} {where(lone / 'd')}")
where(fresh)
shutil.rmtree(fresh)
check("a cached folder that is deleted has no answer", _dcio.git_where(fresh) is None, str(_dcio.git_where(fresh)))

# 12. the status and index readers behind pass reuse
(repo / ".gitignore").write_text("*.log\ncache/\n", encoding="utf-8")
(repo / "old name.txt").write_text("one two three\n" * 20, encoding="utf-8")
(repo / "kept.txt").write_text("kept\n", encoding="utf-8")
git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
       "-c", "core.autocrlf=false"]
for args in (["add", ".gitignore", "old name.txt", "kept.txt"], ["commit", "-qm", "base"],
             ["mv", "old name.txt", "new name.txt"]):
    subprocess.run(git + args, capture_output=True, timeout=60)
(repo / "kept.txt").write_text("changed\n", encoding="utf-8")
(repo / "extra file").write_text("x", encoding="utf-8")
(repo / "x.log").write_text("x", encoding="utf-8")
(repo / "cache").mkdir()
(repo / "cache" / "y").write_text("y", encoding="utf-8")
subprocess.run(git + ["update-index", "--assume-unchanged", ".gitignore"], capture_output=True, timeout=60)
status, n = git_starts(lambda: _dcio.tree_status(repo))
check("status is one start", n == 1 and status is not None, f"{n} {status}")
if status:
    check("it names HEAD and the branch", len(status["head"]) >= 40 and bool(status["branch"]))
    changed = {path: record[:4] for record, path in status["changed"]}
    check("changed files, spaces and renames included",
          changed == {"kept.txt": "1 .M", "new name.txt": "2 R."}, str(changed))
    check("untracked files", "extra file" in status["untracked"], str(status["untracked"]))
    check("ignored files and whole folders",
          sorted(status["ignored"]) == ["cache/", "x.log"], str(status["ignored"]))
index, n = git_starts(lambda: _dcio.index_files(repo))
check("the index is one start", n == 1 and index is not None, f"{n}")
check("and shows a file marked assume-unchanged",
      {path: tag for tag, path in index or []}.get(".gitignore") == "h", str(index))
check("no repository: no status and no index",
      _dcio.tree_status(tmp / "nowhere") is None and _dcio.index_files(tmp / "nowhere") is None)
subprocess.Popen = real_popen

# 13. a program in the current folder never stands in for one on PATH
if os.name == "nt":
    trap = tmp / "trap"
    trap.mkdir()
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "hostname.exe", trap / "git.exe")
    name = "NoDefaultCurrentDirectoryInExePath"  # Claude Code sets it, and that hides the fault
    bare = {k: v for k, v in os.environ.items() if k.upper() != name.upper()}
    code = ("import subprocess, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import _dcio\n"
            "print(subprocess.run(['git', '--version'], capture_output=True, text=True).stdout.strip(), flush=True)\n"
            "print(_dcio.which('git'))\n"
            "print(sys.argv[2].upper() in {key.upper() for key in _dcio.child_env()})\n")
    ran = subprocess.run([sys.executable, "-B", "-c", code, str(Path(_dcio.__file__).parent), name],
                         cwd=str(trap), env=bare, capture_output=True, text=True, timeout=60)
    lines = ran.stdout.splitlines() + ["", "", ""]
    check("a git.exe in the current folder is not the one a bare name starts",
          lines[0].startswith("git version"), f"{ran.stdout!r} {ran.stderr[-300:]}")
    check("nor the one found by looking", bool(lines[1]) and lines[1] != "None"
          and Path(lines[1]).parent.resolve() != trap.resolve(), lines[1])
    check("and a project's own command gets no setting of ours", lines[2] == "False", lines[2])

print()
print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
