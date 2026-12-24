"""The run command: queue, places, wait and the way back setting. Each case has its own queue folder."""
import home_guard  # noqa: F401  first, before anything can look up the home folder
import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
RUN = SCRIPTS / "dc_run.py"
sys.path.insert(0, str(SCRIPTS))
import _dcio  # noqa: E402
import dc_reuse  # noqa: E402
import dc_review  # noqa: E402
import dc_run  # noqa: E402
import dc_testrepo  # noqa: E402
import dc_verify  # noqa: E402

fails = []
tmp = Path(tempfile.mkdtemp(prefix="dcruntest-")).resolve()
started = []  # every dc_run this suite starts
releases = []  # touched at the end, so no job waits on
for name in ("DC_SLOT", "DC_QUEUE_DIR", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID",
             "NoDefaultCurrentDirectoryInExePath"):  # Claude Code sets it, and that hides a bare-name bug
    os.environ.pop(name, None)

# A job that notes its start and end, and waits for its release file or a time limit.
JOB = tmp / "job.py"
JOB.write_text("""import os, sys, time
log, name, limit, release = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4]
notes = 0
def note(word):  # one file a note: appends from several processes can overwrite each other on Windows
    global notes
    notes += 1  # two notes can share one clock tick, and the second would replace the first
    path = os.path.join(log, '%020d-%d-%d' % (time.time_ns(), os.getpid(), notes))
    with open(path + '.part', 'w') as f:
        f.write(word + ' ' + name)
    os.replace(path + '.part', path)
note('start')
end = time.time() + limit
while time.time() < end and not os.path.exists(release):
    time.sleep(0.05)
note('end')
print('job ' + name + ' done')
""", encoding="utf-8")


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'' if cond else '  ' + str(detail)[-600:]}")
    if not cond:
        fails.append(name)


class Case:
    """One scenario: its own queue folder, project folder, log and runs."""

    def __init__(self, name, **config):
        self.dir = tmp / name
        self.queue = self.dir / "queue-home"
        self.folder = self.dir / "proj-" f"{name}"
        self.folder.mkdir(parents=True)
        self.queue.mkdir()
        (self.dir / "log").mkdir()
        self.log = self.dir / "log"
        self.outputs = {}
        config = {"places": 1, "floor_gb": 0, "classic": False, **config}
        (self.queue / "run.json").write_text(json.dumps(config), encoding="utf-8")

    def env(self, **extra):
        return {**os.environ, "DC_QUEUE_DIR": str(self.queue), **extra}

    def release(self, name):
        path = self.dir / f"release-{name}"
        releases.append(path)
        return path

    def job(self, name, limit=20):
        return [sys.executable, "-B", str(JOB), str(self.log), name, str(limit), str(self.release(name))]

    def start(self, key, argv, *options, **extra):
        out = self.dir / f"{key}.out"
        with open(out, "wb") as f:
            proc = subprocess.Popen([sys.executable, "-B", str(RUN), "run", *options, "--", *argv],
                                    stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    cwd=str(self.folder), env=self.env(**extra))
        started.append(proc)
        self.outputs[proc] = out
        return proc

    def finish(self, proc, limit=20):
        try:
            code = proc.wait(limit)
        except subprocess.TimeoutExpired:
            proc.kill()
            code = "hung"
        return code, self.text(proc)

    def text(self, proc):
        return self.outputs[proc].read_text(encoding="utf-8", errors="replace")

    def run(self, argv, *options, **extra):
        self.count = getattr(self, "count", 0) + 1
        return self.finish(self.start(f"run{self.count}", argv, *options, **extra))

    def lines(self):
        return [p.read_text() for p in sorted(self.log.iterdir()) if p.suffix != ".part"]

    def seen(self, line, limit=10):
        end = time.time() + limit
        while line not in self.lines() and time.time() < end:
            time.sleep(0.05)
        return line in self.lines()

    def go(self, name):
        self.release(name).write_bytes(b"")


LAST = re.compile(r"^DCRUN: exit (\d), waited [\d.]+s, ran [\d.]+s, processes:? .+$")


def last(out):
    return out.strip().splitlines()[-1] if out.strip() else ""


def basics():
    c = Case("basics")
    code, out = c.run([sys.executable, "-c", "print('hello from child')"])
    found = LAST.match(last(out))
    check("a passing command: exit 0, its output, and the DCRUN line last",
          code == 0 and "hello from child" in out and found and found[1] == "0", (code, out))
    shell = ["cmd", "/c", "exit 3"] if os.name == "nt" else ["sh", "-c", "exit 3"]
    code, out = c.run(shell)
    check("a non-Python command: exit 2 and its own code printed",
          code == 2 and "code 3" in out and last(out).startswith("DCRUN: exit 2,"), (code, out))

    bin_dir = c.dir / "bin"
    bin_dir.mkdir()
    if os.name == "nt":
        (bin_dir / "dcshim.cmd").write_bytes(b"@echo shim ran %1\r\n@exit /b 3\r\n")
    else:
        (bin_dir / "dcshim").write_bytes(b"#!/bin/sh\necho shim ran $1\nexit 3\n")
        (bin_dir / "dcshim").chmod(0o755)
    path = str(bin_dir) + os.pathsep + os.environ["PATH"]
    code, out = c.run(["dcshim", "two words"], PATH=path)
    check("a shim on PATH runs by its bare name", code == 2 and "shim ran" in out and "code 3" in out, (code, out))
    if os.name == "nt":
        code, out = c.run(["dcshim", "a&echo_injected"], PATH=path)
        check("a .cmd shim never gets an argument cmd.exe would read as a command",
              code == 4 and "shim ran" not in out and last(out).startswith("DCRUN: exit 4,"), (code, out))
    if os.name == "nt":
        (c.folder / "dcshim.cmd").write_bytes(b"@echo local ran\r\n")
    else:
        (c.folder / "dcshim").write_bytes(b"#!/bin/sh\necho local ran\n")
        (c.folder / "dcshim").chmod(0o755)
    code, out = c.run(["dcshim", "x"], PATH=path)
    check("a program in the current folder never stands in for a bare name",
          code == 2 and "shim ran" in out and "local ran" not in out, (code, out))
    code, out = c.run(["./dcshim.cmd" if os.name == "nt" else "./dcshim"], PATH=path)
    check("named with a path, the one in the folder runs", code == 0 and "local ran" in out, (code, out))
    real = os.environ["PATH"]
    os.environ["PATH"] = path
    try:
        got = [dc_verify._resolved_executable("dcshim", c.folder),
               dc_reuse._resolve("dcshim", c.folder, dict(os.environ))]
    finally:
        os.environ["PATH"] = real
    check("dc_verify and pass reuse find the file the run command starts",
          all(found and found.parent.samefile(bin_dir) for found in got), got)
    code, out = c.run(["dc-no-such-program"])
    check("a missing program fails", code == 2 and "not found" in out, (code, out))
    code, out = c.run(c.job("slow"), "--timeout", "0.8")
    check("past the time limit: exit 5", code == 5 and last(out).startswith("DCRUN: exit 5,")
          and "end slow" not in c.lines(), (code, out))


def settings():
    c = Case("settings", places=3, floor_gb=1.5, classic=True)
    os.environ["DC_QUEUE_DIR"] = str(c.queue)
    got = dc_run.settings()
    check("run.json is read", got == {"places": 3, "floor_gb": 1.5, "classic": True}, got)
    check("reading the settings makes no queue folder", not (c.queue / "queue").exists())
    defaults = {"places": 1, "floor_gb": 2.5, "classic": False}
    for label, text in (("broken", "{"), ("not an object", "[1]"),
                        ("bad values", '{"places": true, "floor_gb": -1, "classic": "yes"}'),
                        ("missing", None)):
        path = c.queue / "run.json"
        path.unlink(missing_ok=True)
        if text is not None:
            path.write_text(text, encoding="utf-8")
        code, out = c.run([sys.executable, "-c", "pass"], "--max-wait", "1")
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            got = dc_run.settings()
        if label == "missing":
            check("run.json missing: the defaults, and nothing is printed",
                  got == defaults and said.getvalue() == "" and "run.json" not in out, (got, code, out))
        else:
            check(f"run.json {label}: the defaults, and it says so",
                  got == defaults and "default" in out, (got, code, out))
    os.environ.pop("DC_QUEUE_DIR")


def tickets(case):
    folder = case.queue / "queue"
    return sorted(p for p in folder.glob("*") if re.fullmatch(r"\d+-\d+", p.name)) if folder.is_dir() else []


def turns():
    c = Case("turns")
    first = c.start("a", c.job("a"))
    c.seen("start a")
    second = c.start("b", c.job("b"))
    time.sleep(2)
    check("one place: the second run waits", "start b" not in c.lines(), c.lines())
    waiting = [line for line in c.text(second).splitlines() if "waiting" in line]
    check("a waiting run says its place and who holds the queue, at once and only once in a minute",
          len(waiting) == 1 and "place 2" in waiting[0] and c.folder.name in waiting[0], c.text(second))
    check("a waiting line never looks like the last line", "DCRUN: exit" not in c.text(second), c.text(second))
    c.go("a")
    c.seen("start b")
    c.go("b")
    (code_a, _), (code_b, out) = c.finish(first), c.finish(second)
    check("two runs take turns in order", (code_a, code_b) == (0, 0)
          and c.lines() == ["start a", "end a", "start b", "end b"], (code_a, code_b, c.lines()))
    check("the wait is reported", float(re.search(r"waited ([\d.]+)s", last(out))[1]) >= 1, out)
    check("a finished run leaves no ticket", not tickets(c), tickets(c))


def two_places():
    c = Case("places", places=2)
    runs = [c.start(n, c.job(n)) for n in "ab"]
    both = c.seen("start a") and c.seen("start b")
    runs.append(c.start("c", c.job("c")))
    time.sleep(1.5)
    check("two places: two run and the third waits", both and "start c" not in c.lines(), c.lines())
    c.go("a")
    check("a place that comes free goes to the third", c.seen("start c"), c.lines())
    c.go("b")
    c.go("c")
    codes = [c.finish(p)[0] for p in runs]
    check("all three pass", codes == [0, 0, 0], codes)


def killed_holder():
    c = Case("killed")
    holder = c.start("a", c.job("a", limit=4))
    c.seen("start a")
    second = c.start("b", c.job("b", limit=0))
    time.sleep(1)
    holder.kill()
    holder.wait(10)
    code, out = c.finish(second)
    check("a killed holder frees its place", code == 0 and "start b" in c.lines(), (code, out))
    c.go("a")  # ending the holder's job is the next step's work, so see it out here
    c.seen("end a")


def never_a_turn():
    c = Case("maxwait")
    holder = c.start("a", c.job("a"))
    c.seen("start a")
    code, out = c.run(c.job("b"), "--max-wait", "0.7")
    check("no turn in time: exit 6, NOT RUN, the holder named, never run anyway",
          code == 6 and "NOT RUN: waited" in out and f"held by {c.folder.name}" in out
          and "start b" not in c.lines() and last(out).startswith("DCRUN: exit 6,"), (code, out, c.lines()))
    check("a run that gave up leaves no ticket", len(tickets(c)) == 1, tickets(c))
    slot = tickets(c)[0]

    code, out = c.run([sys.executable, "-c", "print('nested ran')"], "--max-wait", "5", DC_SLOT=str(slot))
    check("DC_SLOT naming a live ticket passes the queue", code == 0 and "nested ran" in out, (code, out))
    stale = slot.parent / "1-1"
    stale.write_text("{}", encoding="utf-8")
    for label, value in (("unlocked", stale), ("missing", slot.parent / "2-2"), ("not a ticket", JOB)):
        code, out = c.run([sys.executable, "-c", "pass"], "--max-wait", "0.3", DC_SLOT=str(value))
        check(f"a stale DC_SLOT queues: {label}", code == 6, (code, out))
    code, out = c.run([sys.executable, "-c", "import os; print(os.environ['DC_SLOT'])"], "--max-wait", "0.3")
    c.go("a")
    c.finish(holder)
    code, out = c.run([sys.executable, "-c", "import os; print(os.environ['DC_SLOT'])"])
    check("a queued command is handed its ticket as DC_SLOT", code == 0 and str(c.queue) in out, (code, out))


def memory():
    c = Case("memory", floor_gb=1000000)
    code, out = c.run(c.job("a"), "--max-wait", "0.5")
    check("never enough memory: exit 6 with free and floor, never run anyway",
          code == 6 and re.search(r"NOT RUN: waited .*free [\d.]+ GB < floor", out) and not c.lines(), (code, out))
    os.environ["DC_QUEUE_DIR"] = str(c.queue)
    real = dc_run.dc_swarm.free_memory
    dc_run.dc_swarm.free_memory = lambda: None
    try:
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            result = dc_run.execute([sys.executable, "-c", "pass"], max_wait=5)
        check("unknown memory skips the floor and says so",
              result.status == "PASS" and "memory unknown" in said.getvalue(), (result, said.getvalue()))
    finally:
        dc_run.dc_swarm.free_memory = real
        os.environ.pop("DC_QUEUE_DIR")


def way_back():
    c = Case("quick")
    holder = c.start("a", c.job("a"))
    c.seen("start a")
    os.environ["DC_QUEUE_DIR"] = str(c.queue)
    result = dc_run.execute([sys.executable, "-c", "pass"], max_wait=0.3, quick=True)
    check("a quick run skips the queue", result.status == "PASS" and len(tickets(c)) == 1, result)
    result = dc_run.execute([sys.executable, "-c", "pass"], max_wait=0.3)
    check("execute() without its turn is NOT-RUN", result.status == "NOT-RUN" and result.code is None
          and "NOT RUN" in result.output, result)
    os.environ.pop("DC_QUEUE_DIR")
    c.go("a")
    c.finish(holder)
    for classic, want in ((True, 0), (False, 6)):
        c = Case(f"classic{int(classic)}", classic=classic)
        (c.queue / "queue").write_bytes(b"not a folder")
        code, out = c.run([sys.executable, "-c", "pass"], "--max-wait", "0.5")
        check("classic never touches the queue" if classic else "a queue that can't be used is NOT RUN",
              code == want, (code, out))


def wait_cli(*words, limit=30):
    started_at = time.monotonic()
    done = subprocess.run([sys.executable, "-B", str(RUN), "wait", *words], capture_output=True,
                          text=True, timeout=limit, cwd=str(tmp))
    return done.returncode, done.stdout + done.stderr, time.monotonic() - started_at


def waiting():
    c = Case("wait")
    a, b = c.dir / "a.out", c.dir / "b out.txt"
    a.write_text("x\nDCRUN: exit 2, waited 0s\n", encoding="utf-8")
    b.write_text("still going\n", encoding="utf-8")
    code, out, _ = wait_cli(str(a))
    check("wait: the line already there, exit 0 and shown", code == 0 and "DCRUN: exit 2" in out, (code, out))
    code, out, took = wait_cli("-t", "0.5", str(a), str(b))
    check("wait: time up is 5 and names what is missing", code == 5 and "b out.txt" in out and took < 10,
          (code, out, took))
    code, out, took = wait_cli("-t", "0.3", str(c.dir / "not-there.txt"))
    check("wait: a file that does not exist yet is waited for, up to the limit, not the look interval",
          code == 5 and took < 10, (code, out, took))
    wide = c.dir / "wide.out"
    wide.write_text("DCRUN: exit 0\n", encoding="utf-16")
    code, out, _ = wait_cli("-t", "0.5", str(wide))
    check("wait: a UTF-16 log, as Windows PowerShell writes one, is read",
          code == 0 and "DCRUN: exit 0" in out, (code, out))
    code, out, _ = wait_cli("-t", "5", f"{b}=still go")
    check("wait: FILE=TEXT looks for that text", code == 0, (code, out))
    later = subprocess.Popen([sys.executable, "-B", "-c", "import sys, time\ntime.sleep(0.8)\n"
                              "open(sys.argv[1], 'a').write('DCRUN: exit 0\\n')", str(b)])
    started.append(later)
    code, out, _ = wait_cli("-t", "20", "--every", "0.1", str(a), str(b))
    check("wait: all files, one of them late", code == 0 and str(b) in out, (code, out))


def replaced():
    c = Case("replaced", places=2)
    argv = c.job("same")
    alone = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    started.append(alone)
    c.seen("start same")
    old = c.start("old", argv, CLAUDE_CODE_SESSION_ID="s1")
    end = time.time() + 10
    while c.lines().count("start same") < 2 and time.time() < end:
        time.sleep(0.05)
    others = [c.start("other", argv, CLAUDE_CODE_SESSION_ID="s2"), c.start("nobody", argv)]
    time.sleep(1)
    check("another session or none replaces nothing", old.poll() is None, c.text(old))
    new = c.start("new", argv, CLAUDE_CODE_SESSION_ID="s1")
    code, out = c.finish(old, limit=10)
    check("a newer run of the same command stops the older one, which exits 6",
          code == 6 and "NOT RUN: replaced" in out and last(out).startswith("DCRUN: exit 6,"), (code, out))
    check("a same-argv process without a ticket is left alone", alone.poll() is None, alone.poll())
    c.go("same")
    codes = [c.finish(p)[0] for p in (new, *others)]
    alone.wait(10)
    check("the newer run and the others pass", codes == [0, 0, 0], (codes, c.text(new)))
    check("the stopped run's command did not finish", c.lines().count("end same") == 4, c.lines())
    check("nothing is left in the queue", [p.name for p in (c.queue / "queue").iterdir()] == [".gate"],
          list((c.queue / "queue").iterdir()))

    c = Case("replaced-waiting")
    holder = c.start("a", c.job("a"))
    c.seen("start a")
    argv = c.job("b")
    old = c.start("old", argv, CLAUDE_PID="7")
    end = time.time() + 10
    while len(tickets(c)) < 2 and time.time() < end:
        time.sleep(0.05)
    new = c.start("new", argv, CLAUDE_PID="7")
    code, out = c.finish(old, limit=10)
    check("a waiting run is replaced too", code == 6 and "NOT RUN: replaced" in out, (code, out))
    c.go("a")
    c.go("b")
    check("its successor gets the turn", c.finish(new)[0] == 0 and c.finish(holder)[0] == 0, c.text(new))


# A process tree the cleanup cases can watch. Every member ends by itself after its limit.
TREE = tmp / "tree.py"
TREE.write_text("""import os, subprocess, sys, time
def mark(name, pid):
    path = os.path.join(sys.argv[2], name)
    with open(path + '.part', 'w') as f:
        f.write(str(pid))
    os.replace(path + '.part', path)
role, marks = sys.argv[1], sys.argv[2]
if role == 'many':
    for _ in range(int(sys.argv[3]) - 1):
        subprocess.run([sys.executable, '-c', 'pass'], timeout=30)
    sys.exit(0)
name, release = sys.argv[3], sys.argv[4]
def linger():
    end = time.time() + 30
    while time.time() < end and not os.path.exists(release):
        time.sleep(0.05)
mark(name + '.' + role, os.getpid())
if role == 'leaf':
    linger()
    sys.exit(0)
quiet = {'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL} if role == 'leaver' else {}
leaf = subprocess.Popen([sys.executable, '-B', __file__, 'leaf', marks, name, release], **quiet)
if role == 'child':
    linger()
    leaf.wait()
else:  # leave the leaf behind
    end = time.time() + 10
    while not os.path.exists(os.path.join(marks, name + '.leaf')) and time.time() < end:
        time.sleep(0.02)
""", encoding="utf-8")

# A chain of parents: `depth` more of itself, then the run.
CHAIN = tmp / "chain.py"
CHAIN.write_text("""import json, os, subprocess, sys, time
depth, marks, release, session, argv = json.loads(sys.argv[1])
if session == 'here':
    os.environ['CLAUDE_PID'] = str(os.getpid())
    session = ''
if depth:
    argv_next = [sys.executable, '-B', __file__, json.dumps([depth - 1, marks, release, session, argv])]
    proc = subprocess.Popen(argv_next)
else:
    with open(os.path.join(marks, 'out'), 'wb') as f:
        proc = subprocess.Popen(argv, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
path = os.path.join(marks, 'chain%d' % depth)
with open(path + '.part', 'w') as f:
    f.write(str(proc.pid))
os.replace(path + '.part', path)
end = time.time() + 30
while time.time() < end and not os.path.exists(release):
    time.sleep(0.05)
""", encoding="utf-8")

# Two runs inside one process, the library way.
TWICE = tmp / "twice.py"
TWICE.write_text("""import json, sys, threading
sys.path.insert(0, sys.argv[1])
import dc_run
def one(name, argv, limit):
    got = dc_run.execute(argv, timeout=limit)
    with open(sys.argv[2] + '/' + name + '.result', 'w') as f:
        json.dump([got.status, got.processes], f)
threads = [threading.Thread(target=one, args=(n, a, t)) for n, a, t in json.loads(sys.argv[3])]
for t in threads:
    t.start()
for t in threads:
    t.join()
""", encoding="utf-8")

# A venv's python is a launcher that starts the real one, so each counts twice.
PER_PYTHON = 2 if os.name == "nt" and sys.prefix != sys.base_prefix else 1
marked: dict[int, float] = {}  # every pid a tree or chain noted -> when it wrote its note


def alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            state = Path(f"/proc/{pid}/stat")
            return not state.exists() or state.read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except OSError:
            return False
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.c_void_p] * 4
    handle = kernel.OpenProcess(0x101000, False, pid)
    if not handle:
        return False
    try:
        if kernel.WaitForSingleObject(handle, 0) != 0x102:
            return False
        times = [wintypes.FILETIME() for _ in range(4)]
        if pid not in marked or not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return True
        born = (times[0].dwHighDateTime << 32 | times[0].dwLowDateTime) / 1e7 - 11644473600
        return born <= marked[pid]  # born after the note: another suite's process got the freed id
    finally:
        kernel.CloseHandle(handle)


def until(test, limit=10):
    end = time.time() + limit
    while not test() and time.time() < end:
        time.sleep(0.05)
    return test()


def noted(marks, name):
    found = []

    def read():  # Windows can refuse a file for a moment after it is renamed into place
        with contextlib.suppress(OSError, ValueError):
            when = (marks / name).stat().st_mtime
            found.append(int((marks / name).read_text()))
            marked[found[0]] = when
        return bool(found)

    if not until(read):
        return 0
    return found[0]


def tree(case, name="t", role="child"):
    return [sys.executable, "-B", str(TREE), role, str(case.log), name, str(case.release(name))]


def other_tree(case):
    """The same tree under a child that is not Python."""
    words = " ".join(f'"{word}"' for word in tree(case))
    if os.name == "nt":
        script = case.dir / "other.cmd"
        script.write_text(f"@{words}\n", encoding="mbcs")
        return [str(script)]
    return ["sh", "-c", f"{words}; :"]


def pids(case, name="t"):
    return [noted(case.log, f"{name}.child"), noted(case.log, f"{name}.leaf")]


def gone(found, limit=8):
    return all(found) and until(lambda: not any(alive(p) for p in found), limit)


def reused_id():
    """A freed id that now belongs to a younger process is not a leftover; the noted one is."""
    if os.name != "nt":
        return
    proc = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    try:
        marked[proc.pid] = time.time() + 1
        own = alive(proc.pid)
        marked[proc.pid] = time.time() - 60
        check("only the noted process counts as alive", own and not alive(proc.pid), proc.pid)
    finally:
        del marked[proc.pid]
        proc.communicate(b"\n", timeout=15)


def cleanup():
    for label, argv_of in (("python", tree), ("other", other_tree)):
        c = Case(f"limit-{label}")
        proc = c.start("a", argv_of(c), "--timeout", "4")
        found = pids(c)
        code, out = c.finish(proc)
        check(f"{label}: the time limit leaves no grandchild", code == 5 and gone(found), (code, found, out))

        c = Case(f"runner-{label}")
        proc = c.start("a", argv_of(c))
        found = pids(c)
        up = all(found) and all(alive(p) for p in found)
        proc.kill()
        proc.wait(10)
        check(f"{label}: a killed runner leaves no grandchild", up and gone(found), found)

        c = Case(f"parent-{label}")
        parent, runner = chain(c, argv_of(c))
        found = pids(c)
        up = all(found) and all(alive(p) for p in found)
        parent.kill()
        parent.wait(10)
        check(f"{label}: a dead parent ends the run and its tree", up and gone(found) and gone([runner]),
              (found, runner))

    c = Case("session")
    host = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    started.append(host)
    c.outputs[host] = c.dir / "host.out"
    proc = c.start("a", tree(c), CLAUDE_PID=str(host.pid))
    found = pids(c)
    host.kill()
    host.wait(10)
    ended = gone(found)
    code, out = c.finish(proc, limit=8)
    check("a dead host session ends the tree, NOT RUN", ended and code == 6 and "NOT RUN" in out, (code, out))

    c = Case("ancestor")
    top, _ = chain(c, tree(c), depth=2, session="here")
    middle = noted(c.log, "chain2")
    runner = noted(c.log, "chain0")
    found = pids(c)
    up = all(found) and all(alive(p) for p in found)
    if middle:
        os.kill(middle, signal.SIGTERM)
    check("a dead ancestor below the host session ends the run", up and gone(found) and gone([runner]),
          (found, runner, top.poll()))

    c = Case("orphaned-wait")
    holder = c.start("a", c.job("a"))
    c.seen("start a")
    parent, runner = chain(c, c.job("b"))
    until(lambda: len(tickets(c)) == 2)
    parent.kill()
    parent.wait(10)
    quit_early = gone([runner])
    c.go("a")
    c.finish(holder)
    check("a waiting run whose parent died never starts its command",
          quit_early and "start b" not in c.lines(), c.lines())

    c = Case("leftover")
    code, out = c.run(tree(c, role="leaver"))
    found = [noted(c.log, "t.leaf")]
    check("a run that ends normally leaves nothing behind", code == 0 and gone(found), (code, found, out))

    c = Case("held-output")
    began = time.time()
    code, out = c.run(tree(c, role="orphan"), "--timeout", "25")
    took = time.time() - began
    found = [noted(c.log, "t.leaf")]
    check("a command whose child holds the output ends soon after it, and takes the child along",
          code == 0 and took < 15 and gone(found), (code, took, found, out))

    c = Case("replaced-tree")
    argv = tree(c)
    old = c.start("old", argv, CLAUDE_CODE_SESSION_ID="s")
    found = pids(c)
    for role in ("child", "leaf"):
        (c.log / f"t.{role}").unlink()
    new = c.start("new", argv, CLAUDE_CODE_SESSION_ID="s")
    ended = gone(found)
    code, out = c.finish(old, limit=8)
    check("a replaced run ends its whole tree", ended and code == 6, (code, out))
    pids(c)
    c.go("t")
    check("its successor passes", c.finish(new)[0] == 0, c.text(new))


def chain(case, argv, depth=0, session=""):
    """Test-owned parents over a run: (the top process, the pid of the run)."""
    full = [sys.executable, "-B", str(RUN), "run", "--", *argv]
    data = json.dumps([depth, str(case.log), str(case.release("chain")), session, full])
    top = subprocess.Popen([sys.executable, "-B", str(CHAIN), data], cwd=str(case.folder), env=case.env())
    started.append(top)
    case.outputs[top] = case.log / "out"
    return top, noted(case.log, "chain0")


def counting():
    c = Case("count", places=2)
    os.environ["DC_QUEUE_DIR"] = str(c.queue)
    try:
        for n in (1, 4):
            got = dc_run.execute([sys.executable, "-B", str(TREE), "many", str(c.log), str(n)], timeout=30)
            if os.name == "nt":
                check(f"{n} processes are counted as {n}",
                      got.status == "PASS" and got.processes == n * PER_PYTHON, got)
            else:
                check("not counted here", got.status == "PASS" and got.processes is None, got)
        code, out = c.run([sys.executable, "-c", "pass"])
        want = f"processes {PER_PYTHON}" if os.name == "nt" else "processes: not counted on this system"
        check("the last line says how many processes", last(out).endswith(want), out)

        if os.name == "nt":
            real, said = dc_run._assign, io.StringIO()
            dc_run._assign = lambda *a: False
            try:
                with contextlib.redirect_stdout(said):
                    got = dc_run.execute([sys.executable, "-c", "print('ran')"], timeout=10)
            finally:
                dc_run._assign = real
            check("a job that can't be joined: the command still runs, cleanup is said to be partial",
                  got.status == "PASS" and "ran" in got.output and got.processes is None
                  and "partial" in said.getvalue(), (got, said.getvalue()))
    finally:
        os.environ.pop("DC_QUEUE_DIR")


def two_in_one():
    c = Case("twice", places=2)
    runs = [["short", tree(c, "s"), 4], ["long", tree(c, "l"), 25]]
    proc = subprocess.Popen([sys.executable, "-B", str(TWICE), str(SCRIPTS), str(c.log), json.dumps(runs)],
                            cwd=str(c.folder), env=c.env())
    started.append(proc)
    c.outputs[proc] = c.dir / "twice.out"
    short, long = pids(c, "s"), pids(c, "l")
    ended = gone(short) and until(lambda: (c.log / "short.result").exists())
    time.sleep(0.5)
    spared = all(long) and all(alive(p) for p in long) and proc.poll() is None
    c.go("l")
    until(lambda: (c.log / "long.result").exists(), 20)
    proc.wait(15)
    got = [json.loads((c.log / f"{n}.result").read_text()) for n in ("short", "long")]
    count = 2 * PER_PYTHON if os.name == "nt" else None
    check("ending one run leaves the caller and the other run alone", ended and spared, (short, long))
    check("each run has its own result and count", got == [["TIMEOUT", count], ["PASS", count]], got)


CHECK = """import pathlib, sys, time
mode = pathlib.Path('.agent/mode').read_text() if pathlib.Path('.agent/mode').exists() else 'pass'
pathlib.Path('.agent').mkdir(exist_ok=True)
pathlib.Path('.agent/ran').write_text(mode)
if mode == 'sleep':
    time.sleep(8)
if mode == 'touch':
    pathlib.Path('new.txt').write_text('changed while running')
if mode == 'fail':
    print('FAILED test_x - boom')
    sys.exit(1)
"""


def records():
    c = Case("record")
    root = c.folder = dc_testrepo.copy(c.dir / "repo", files={"check.py": CHECK, "sub/a.txt": "a"})
    argv = [sys.executable, "-B", "check.py"]
    entries = c.dir / "verify.json"
    absent = ["dc-no-such-program"]
    entries.write_text(json.dumps([{"id": "custom", "argv": argv, "cwd": ".", "tier": "milestone"},
                                   {"id": "absent", "argv": absent, "cwd": ".", "tier": "final"}]),
                       encoding="utf-8")
    subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_state.py"), "--root", str(root),
                    "--set", "VERIFY", "--file", str(entries)], check=True, capture_output=True, env=c.env())
    agent = root / ".agent"
    digest = dc_verify.digest_for(argv, ".")
    opts = ("--record", "custom", "--digest", digest)
    stored = lambda: dc_verify.load_records(agent).get("custom", {})

    def run(mode, *more, command=argv, options=opts):
        (agent / "mode").write_text(mode, encoding="utf-8")
        (agent / "ran").unlink(missing_ok=True)
        return c.run(command, *options, *more)

    def refused(name, **how):
        code, out = run("pass", **how)
        check(f"--record {name}: exit 4, nothing started or recorded",
              code == 4 and last(out).startswith("DCRUN: exit 4,") and not (agent / "ran").exists()
              and not stored(), (code, out))

    refused("with a wrong digest", options=("--record", "custom", "--digest", "sha256:deadbeefdead"))
    refused("without --digest", options=("--record", "custom"))
    refused("with an unknown id", options=("--record", "nope", "--digest", digest))
    refused("with another argv", command=argv + ["extra"])
    c.folder = root / "sub"
    refused("from another folder", command=[sys.executable, "-B", "../check.py"])
    refused("from another folder, same argv")
    c.folder = root

    code, out = run("pass")
    got = stored()
    check("a pass is saved from the exit code, for this tree, with the usual keys only",
          code == 0 and got.get("status") == "pass" and got.get("tree") == dc_verify.tree_fingerprint(root)
          and set(got) == {"digest", "tree", "status", "when", "log", "content"}, (code, out, got))
    verify = lambda: subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "dc_verify.py"), "--root", str(root), "--tier", "milestone",
         "--allow-no-state"], capture_output=True, text=True, env=c.env())
    got = verify()
    check("dc_verify takes that record", got.returncode == 0 and "host-approved record" in got.stdout,
          got.stdout)

    code, out = run("pass", "--final")
    dc_verify.save_record(agent, "other", "d", "pass", "")
    check("--final marks the record, and a later save keeps the mark",
          code == 0 and stored().get("final") is True
          and "final" not in dc_verify.load_records(agent)["other"], (code, out, stored()))

    code, out = run("fail")
    got = stored()
    check("a fail is saved from the exit code, with its failure and log",
          code == 2 and got.get("status") == "fail" and got.get("fail") and got.get("log"), (code, out, got))

    run("pass")
    code, out = run("sleep", "--timeout", "1")
    check("a time limit leaves no pass behind", code == 5 and stored().get("status") == "fail",
          (code, out, stored()))

    run("pass")
    holder = c.start("hold", c.job("h"))
    c.seen("start h")
    code, out = run("pass", "--max-wait", "0.3")
    got = stored()
    check("NOT RUN leaves no pass behind", code == 6 and got.get("status") == "not-run"
          and got.get("tree") is None and not (agent / "ran").exists(), (code, out, got))
    c.go("h")
    c.finish(holder)
    got = verify()
    check("dc_verify then asks for the run again", got.returncode == 4
          and dc_verify.APPROVAL in got.stdout, got.stdout)

    code, out = run("touch")
    got = stored()
    check("a tree that changed while it ran saves no pass, and says so",
          code == 0 and got.get("status") != "pass" and "changed while it ran" in out, (code, out, got))

    code, out = run("pass", command=absent,
                    options=("--record", "absent", "--digest", dc_verify.digest_for(absent, ".")))
    got = dc_verify.load_records(agent).get("absent", {})
    check("a check that never started is recorded as not run",
          code == 2 and got.get("status") == "not-run" and got.get("tree") is None
          and "recorded absent: not-run" in out, (code, out, got))

    (root / "sub" / "a.txt").write_text("b", encoding="utf-8")
    code, out = run("fail")
    before = verify()
    for git_args in (["add", "--", "check.py", "sub/a.txt"], ["commit", "-q", "-m", "the failed files"]):
        subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        *git_args], check=True)
    after = verify()
    hold = dc_review.check_hold(root)
    check("a recorded fail keeps its hold after a plain commit of the same files",
          code == 2 and before.returncode != 0 and after.returncode != 0
          and "host-approved record" in after.stdout and hold.startswith("FAILED: the milestone"),
          (code, hold, after.stdout))


def quick():
    c = Case("isquick")
    f = c.folder
    for name in ("t_a.py", "t_b.py", "t_c.py", "d/__init__.py", "repo/tests/t_one.py",
                 "repo/tests/t_two.py", "repo/tests/t_twin.py", "repo/skills/s/scripts/dc_selftest.py"):
        (f / name).parent.mkdir(parents=True, exist_ok=True)
        (f / name).write_text("", encoding="utf-8")
    os.environ["DC_QUEUE_DIR"] = str(c.queue)
    py = [sys.executable, "-B", "-m", "pytest"]
    self_ = [sys.executable, "-B", "repo/skills/s/scripts/dc_selftest.py"]
    yes = [["ruff", "check", "."], ["ruff", "format", "--check"], ["black", "--check", "."],
           ["mypy", "src"], ["npx", "eslint", "src"], ["tsc", "--noEmit"], ["gofmt", "-l", "."],
           [sys.executable, "-m", "mypy", "."], ["pytest", "t_a.py"], py + ["-q", "t_a.py", "t_b.py"],
           ["pytest", "-k", "x", "--tb=short", "-p", "no:cacheprovider", "t_a.py"],
           self_ + ["--only", "one"], self_ + ["--only=tw", "--jobs", "2"]]
    no = [["pytest"], py, ["pytest", "t_a.py", "t_b.py", "t_c.py"], ["pytest", "missing.py"],
          ["pytest", "d"], ["pytest", "d/__init__.py"], ["pytest", "t_a.py::test_x"], ["pytest", "-k", "x"],
          ["pytest", "--rootdir", "d", "t_a.py"], ["pytest", "-n", "4", "t_a.py"], ["pytest", "t_a.py", "-k"],
          ["ruff", "check", "--fix"], ["ruff", "format", "."], ["black", "."], ["tsc"],
          ["tsc", "--noEmit", "--watch"], ["eslint", "--fix"], ["gofmt", "-l", "-w", "."],
          ["pytest", "-p", "xdist", "t_a.py"], ["pytest", "t_a.py", "-p"],
          [sys.executable, "t_a.py"], [sys.executable, "-c", "pass"], ["npm", "test"],
          self_, self_ + ["--only", "t"], self_ + ["--only", "nothing"], self_ + ["--only", "one", "--keep", "-x"]]
    wrong = [a for a in yes if not dc_run.is_quick(a, str(f))]
    check("lint, type checks, up to 2 pytest files and 2 suites are quick", not wrong, wrong)
    no += [["selftest"], ["selftest", "--only", "t_a"], ["python", "-m", "selftest"], ["pytest"], ["python"]]
    wrong = [a for a in no if dc_run.is_quick(a, str(f))]
    check("everything else is full", not wrong, wrong)

    argv = ["pytest", "t_a.py"]
    note = lambda status, ran, a=argv: dc_run._note_time(a, str(f), dc_run.Result(status, 0, 0.0, ran, 1, ""))
    note("PASS", 500.0)
    check("a slow last run makes it full, for this folder only",
          not dc_run.is_quick(argv, str(f)) and dc_run.is_quick(["ruff", "check", "."], str(f)))
    check("the program's path does not change which command it is",
          not dc_run.is_quick([str(f / "bin" / "pytest.exe"), "t_a.py"], str(f)))
    note("FAIL", 1.0)
    note("NOT-RUN", 1.0)
    check("a short fail or NOT RUN does not clear it", not dc_run.is_quick(argv, str(f)))
    note("PASS", 1.0)
    check("a short pass does", dc_run.is_quick(argv, str(f)))
    note("TIMEOUT", 500.0)
    check("a slow time limit counts too", not dc_run.is_quick(argv, str(f)))
    path = c.queue / "durations.json"
    for text in ("{", "[1]", '{"a": "b"}'):
        path.write_text(text, encoding="utf-8")
        check(f"a broken durations file {text} is unknown", dc_run.is_quick(argv, str(f)))
    note("PASS", 500.0)
    check("and the next slow run writes a good one", not dc_run.is_quick(argv, str(f)))

    path.unlink()
    real, dc_run.SLOW_SECONDS = dc_run.SLOW_SECONDS, 0.0
    try:
        command = [sys.executable, "-c", "pass"]
        dc_run.execute(command, cwd=f, quick=True)
        check("execute() notes how long a run took", len(json.loads(path.read_text())) == 1)
        path.unlink()
        (c.queue / "run.json").write_text('{"classic": true}', encoding="utf-8")
        dc_run.execute(command, cwd=f)
        check("classic keeps no durations", not path.exists())
    finally:
        dc_run.SLOW_SECONDS = real
    os.environ.pop("DC_QUEUE_DIR")

    writer = c.dir / "writer.py"
    writer.write_text("import sys\nsys.path.insert(0, sys.argv[1])\nimport dc_run\n"
                      "for i in range(8):\n    dc_run._note_time(['x', sys.argv[2], str(i)], '.', "
                      "dc_run.Result('PASS', 0, 0.0, 500.0, 1, ''))\n", encoding="utf-8")
    path.unlink(missing_ok=True)
    (c.queue / "run.json").write_text("{}", encoding="utf-8")
    both = [subprocess.Popen([sys.executable, "-B", str(writer), str(SCRIPTS), str(n)], env=c.env(),
                             cwd=str(c.dir)) for n in range(4)]
    started.extend(both)
    codes = [p.wait(30) for p in both]
    check("runs writing durations at once lose nothing",
          codes == [0] * 4 and len(json.loads(path.read_text())) == 32, codes)


def quick_while_held():
    c = Case("held")
    bin_dir = c.dir / "bin"
    bin_dir.mkdir()
    if os.name == "nt":
        (bin_dir / "pytest.cmd").write_bytes(b"@echo fake pytest ran\r\n")
    else:
        (bin_dir / "pytest").write_bytes(b"#!/bin/sh\necho fake pytest ran\n")
        (bin_dir / "pytest").chmod(0o755)
    for name in ("t_a.py", "t_b.py", "t_c.py"):
        (c.folder / name).write_text("", encoding="utf-8")
    path = str(bin_dir) + os.pathsep + os.environ["PATH"]
    holder = c.start("a", c.job("a"))
    c.seen("start a")
    code, out = c.run(["pytest", "t_a.py"], "--max-wait", "1", PATH=path)
    check("a quick run starts while the only place is held, without a wait",
          code == 0 and "fake pytest ran" in out and "waited 0.0s" in out and holder.poll() is None, (code, out))
    code, out = c.run(["pytest", "t_a.py", "t_b.py", "t_c.py"], "--max-wait", "1", PATH=path)
    check("a full one still waits its turn", code == 6 and "fake pytest ran" not in out, (code, out))
    c.go("a")
    c.finish(holder)


@contextlib.contextmanager
def own_queue(case, **env):
    """For a run inside this process: the case's queue, and `env` on top of ours."""
    os.environ["DC_QUEUE_DIR"] = str(case.queue)
    try:
        yield {**os.environ, **env}
    finally:
        os.environ.pop("DC_QUEUE_DIR", None)


def session_between():
    c = Case("session-between")
    session = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    started.append(session)
    mark_file = c.dir / "ran"
    argv = [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()", str(mark_file)]
    with own_queue(c, CLAUDE_PID=str(session.pid)) as env:
        first = dc_run.execute(argv, cwd=c.folder, env=env, quick=True)
        mark_file.unlink(missing_ok=True)
        session.kill()
        session.wait(10)
        if os.name == "nt":
            session._handle.Close()  # ours would keep the dead process there to be looked up
        second = dc_run.execute(argv, cwd=c.folder, env=env, quick=True)
    check("a session seen alive and gone since stops the next run",
          first.status == "PASS" and second.status == "NOT-RUN" and second.code is None
          and "its session, is gone" in second.output and not mark_file.exists(), (first, second))


def no_folder():
    c = Case("no-folder")
    with own_queue(c) as env:
        got = dc_run.execute([sys.executable, "-c", "pass"], cwd=c.dir / "nowhere", env=env, quick=True)
    check("a folder that is not there is a fail with no code",
          got.status == "FAIL" and got.code is None and "cannot run" in got.output, got)


def locked_queue():
    c = Case("locked")
    folder = c.queue / "queue"
    folder.mkdir()
    real, dc_run.GATE_SECONDS = dc_run.GATE_SECONDS, 0.2
    try:
        with own_queue(c) as env, dc_run._gate(folder):
            got = dc_run.execute([sys.executable, "-c", "pass"], cwd=c.folder, env=env)
    finally:
        dc_run.GATE_SECONDS = real
    check("a queue that stays locked is NOT RUN",
          got.status == "NOT-RUN" and "stayed locked" in got.output, got)


def no_command():
    c = Case("no-command")
    code, out = c.run([])
    check("no command after -- is exit 2 and says where to put it",
          code == 2 and "put the command after --" in out, (code, out))


def not_resumed():
    if os.name != "nt":
        return
    import ctypes
    c = Case("not-resumed")
    real, calls = ctypes.WinDLL, []

    def resume(handle):
        calls.append(handle)
        return -1

    def fake(name, *args, **kwargs):
        return types.SimpleNamespace(NtResumeProcess=resume) if name == "ntdll" else real(name, *args, **kwargs)

    mark_file = c.dir / "ran"
    ctypes.WinDLL = fake
    try:
        with own_queue(c) as env:
            got = dc_run.execute([sys.executable, "-c", "import sys; open(sys.argv[1], 'w').close()",
                                  str(mark_file)], cwd=c.folder, env=env, quick=True)
    finally:
        ctypes.WinDLL = real
    check("a command that can't be resumed never runs",
          bool(calls) and got.status == "FAIL" and got.code is None and "cannot run" in got.output
          and not mark_file.exists(), got)


def capped_output():
    real, _dcio.MAX_CAPTURE_BYTES = _dcio.MAX_CAPTURE_BYTES, 20
    try:
        cut = dc_run._capped(b"a" * 10 + b"lost" + b"z" * 10)
        whole = dc_run._capped(b"b" * 20)
    finally:
        _dcio.MAX_CAPTURE_BYTES = real
    check("over the cap both ends are kept, with the marker between",
          cut.startswith("a" * 10) and "TRUNCATED at 20 bytes" in cut and cut.rstrip().endswith("z" * 10)
          and "lost" not in cut, cut)
    check("at the cap the output stays whole", whole.strip() == "b" * 20, whole)


try:
    for part in (records, quick, quick_while_held, basics, settings, turns, two_places, killed_holder, never_a_turn, memory, way_back, waiting,
                 replaced, reused_id, cleanup, counting, two_in_one,
                 session_between, no_folder, locked_queue, no_command, not_resumed, capped_output):
        part()
finally:
    for path in releases:
        if path.parent.is_dir():
            path.write_bytes(b"")
    for proc in started:
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
    left = [pid for pid in marked if not gone([pid], 3)]
    check("no process of this suite is left", not left, left)
    time.sleep(0.3)
    shutil.rmtree(tmp, ignore_errors=True)

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
