"""The run command: queue, places, wait and the way back setting. Each case has its own queue folder."""
import home_guard  # noqa: F401  first, before anything can look up the home folder
import contextlib
import inspect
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
    default = inspect.signature(dc_run.execute).parameters["timeout"].default
    check("a run's time limit is 1200 s unless another is given",
          dc_run.DEFAULT_TIMEOUT == default == 1200, (dc_run.DEFAULT_TIMEOUT, default))
    c = Case("settings", places=3, floor_gb=1.5, classic=True)
    os.environ["DC_QUEUE_DIR"] = str(c.queue)
    got = dc_run.settings()
    check("run.json is read", got == {"places": 3, "floor_gb": 1.5, "classic": True}, got)
    check("reading the settings makes no queue folder", not (c.queue / "queue").exists())
    defaults = {"places": 1, "floor_gb": 2.5, "classic": False}
    for label, text in (("broken", "{"), ("not an object", "[1]"),
                        ("bad values", '{"places": true, "floor_gb": -1, "classic": "yes"}'),
                        ("places 0", '{"places": 0}'),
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

    c = Case("queued-limit")
    first = c.start("a", c.job("a"))
    c.seen("start a")
    second = c.start("b", c.job("b", limit=0), "--timeout", "5")
    until(lambda: "waiting" in c.text(second))
    time.sleep(6)  # in the queue for longer than its own limit
    c.go("a")
    c.finish(first)
    code, out = c.finish(second)
    waited = re.search(r"waited ([\d.]+)s", out)
    check("the wait in the queue is not taken from --timeout",
          code == 0 and waited is not None and float(waited[1]) > 5, (code, out))


def unopened():
    """A ticket that can't be opened may be a live run's, so it keeps its place."""
    folder = tmp / "unopened"
    folder.mkdir()
    ticket = folder / "1-1"
    ticket.write_text("{}", encoding="utf-8")
    real = os.open

    def refuse(path, *args, **kwargs):
        if Path(path) == ticket:
            raise PermissionError("refused for this test")
        return real(path, *args, **kwargs)

    os.open = refuse
    try:
        live = dc_run._tickets(folder)
    finally:
        os.open = real
    check("a ticket that can't be opened keeps its place", live == [ticket] and ticket.exists(),
          (live, ticket.exists()))


def imitated_watchdog():
    """The forked watchdog's side, imitated so it runs on every system: it leaves the runner's group first."""
    class Left(Exception):
        pass

    calls, ends = [], []
    real_pipe = os.pipe

    def pipe():
        ends.extend(real_pipe())
        return ends[0], ends[1]

    def leave(code):
        calls.append("_exit")
        raise Left

    def note(name):
        return lambda *args: calls.append(name)

    stand_ins = [(os, "pipe", pipe), (os, "fork", lambda: 0), (os, "setsid", note("setsid")),
                 (os, "closerange", note("closerange")), (os, "read", note("read")),
                 (os, "killpg", lambda group, sig: calls.append(("killpg", group))), (os, "_exit", leave),
                 (os, "sysconf", lambda name: 256), (signal, "SIGKILL", getattr(signal, "SIGKILL", 9))]
    missing = object()
    before = [(module, name, getattr(module, name, missing)) for module, name, _ in stand_ins]
    try:
        for module, name, stand_in in stand_ins:
            setattr(module, name, stand_in)
        with contextlib.suppress(Left):
            dc_run._watchdog(4321)
    finally:
        for module, name, real in before:
            if real is missing:
                delattr(module, name)
            else:
                setattr(module, name, real)
        for end in ends:
            with contextlib.suppress(OSError):
                os.close(end)
    after_read = calls[calls.index("read"):] if "read" in calls else []
    check("the watchdog leaves the runner's group first, and kills its group only after the pipe closes",
          calls[:1] == ["setsid"] and ("killpg", 4321) in after_read, calls)


def nested():
    c = Case("nested")
    inner = [sys.executable, "-B", str(RUN), "run", "--max-wait", "5", "--",
             sys.executable, "-c", "print('inner here')"]
    code, out = c.run(inner)
    check("a run inside a queued run takes no second place", code == 0 and "inner here" in out, (code, out))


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
    # b is looked at before a, so once a's line is printed the first look at b is over
    later = subprocess.Popen([sys.executable, "-B", str(RUN), "wait", "-t", "20", "--every", "0.1", str(b), str(a)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=str(tmp))
    started.append(later)
    first = later.stdout.readline()
    with open(b, "a", encoding="utf-8") as f:
        f.write("DCRUN: exit 0\n")
    rest = later.communicate(timeout=30)[0]
    check("wait: all files, one of them late",
          later.returncode == 0 and str(a) in first and str(b) in rest, (later.returncode, first, rest))


def queue_order():
    c = Case("order")
    runs = [c.start("a", c.job("a"))]
    c.seen("start a")
    for count, name in enumerate("bc", 2):
        runs.append(c.start(name, c.job(name), "--max-wait", "12"))
        until(lambda: len(tickets(c)) == count)
    for name in "abc":
        c.go(name)
    codes = [c.finish(p)[0] for p in runs]
    order = [line for line in c.lines() if line.startswith("start")]
    check("two waiting on one place run in the order they came",
          codes == [0, 0, 0] and order == ["start a", "start b", "start c"], (codes, order))


def younger_parent():
    if os.name != "nt":
        return  # only Windows compares the two start times
    child = subprocess.Popen([sys.executable, "-B", "-c", "import time\ntime.sleep(20)"])
    started.append(child)
    real, os.getppid = os.getppid, lambda: child.pid
    try:
        host = dc_run._Host({})
    finally:
        os.getppid = real
    child.kill()
    child.wait(10)
    check("a parent younger than this process is not waited on",
          not host.handles and not host.gone(), (host.handles, host.gone()))


# R58 replaced runs. A run stopped because a newer run of the same command replaced it holds nothing,
# as long as that newer run is on record. row, events, A, B, holds left ("" is free), before
# "Ae" ends A with results A, "Bk" leaves B dead with only its marker; before "F" is a fail that had ended.
REPLACED_ROWS = [
    ("R1", "As Bs Ae Be", "replaced", "pass", "", ""),
    ("R2", "As Bs Ae Be", "replaced", "fail", "F", ""),
    ("R3-B-never-saves", "As Bs Ae Bk", "replaced", "kill", "F", "F"),
    ("R3-B-passes", "As Bs Ae Be", "replaced", "pass", "", "F"),
    ("R4-B-dies", "As Bs Ae Bk", "replaced", "kill", "N", ""),
    ("R4-B-never-starts", "As Bs Ae Be", "replaced", "never", "N", ""),
    ("R4-both-dead", "As Bs Ak Bk", "kill", "kill", "N", ""),
    ("R5-host-gone", "As Bs Ae Be", "orphaned", "pass", "N", ""),
    ("R5-max-wait", "As Bs Ae Be", "waited", "pass", "N", ""),
    ("R5-not-found", "As Bs Ae Be", "missing", "pass", "N", ""),
    ("R6-no-newer-run", "As Ae", "replaced", "", "N", ""),
    ("R7-other-entry", "As Bs Ae Be", "replaced", "pass", "N", ""),
    ("R7-other-command", "As Bs Ae Be", "replaced", "pass", "N", ""),
    ("R8-text-only", "As Bs Ae Be", "printed", "pass", "N", ""),
]


def replaced_table():
    """What a replaced run leaves: through the recorder's functions, then once for real."""
    c = Case("replaced-table", places=2)
    root = dc_testrepo.copy(c.dir / "repo", files={"a.txt": "a"})
    agent = root / ".agent"

    def result(how):
        if how in ("pass", "fail"):
            return dc_run.Result(how.upper(), int(how == "fail"), 0.0, 0.0, 0, "out")
        if how == "missing":
            return dc_run.Result("FAIL", None, 0.0, 0.0, 0, "command not found: x")
        text = {"printed": f"{dc_run.REPLACED}\n{dc_run.ORPHANED}",  # the program printed it
                "replaced": dc_run.REPLACED, "orphaned": dc_run.ORPHANED, "never": dc_run.ORPHANED,
                "waited": "NOT RUN: waited 30 min, no free place"}[how]
        return dc_run.Result("NOT-RUN", None, 0.0, 0.0, 0, text)

    def start(entry_id="custom", digest="d"):
        record = dc_run._Record.__new__(dc_run._Record)
        record.verify, record.id, record.final = dc_verify, entry_id, False
        record.root, record.agent, record.digest = root, agent, digest
        record.start()
        return record

    def end(record, how):
        with contextlib.redirect_stdout(io.StringIO()):
            record.save(result(how))

    def judge(name, holds):
        rec = dc_verify.load_records(agent).get("custom") or {}
        items = [rec, *(e for e in rec.get("earlier") or [] if isinstance(e, dict))]
        found = set()
        for item in items:
            if item.get("never_ran") or item.get("status") == "not-run":
                found.add("N")
            if item.get("status") == "fail" or item is not rec and "status" not in item and not item.get("never_ran"):
                found.add("F")
        free = rec.get("status") == "pass"
        short = {k: rec[k] for k in ("status", "never_ran", "earlier") if k in rec}
        check(name, free == (not holds) and set(holds) <= found,
              f"want {'held ' + holds if holds else 'free'}; rec {short}")

    for row, events, a, b, holds, before in REPLACED_ROWS:
        shutil.rmtree(agent, ignore_errors=True)
        agent.mkdir()
        if before:
            end(start(), "fail")
        runs = {}
        for event in events.split():
            name, what = event[0], event[1]
            if what == "s":
                other = name == "B" and row.startswith("R7")
                runs[name] = start("other" if other and row == "R7-other-entry" else "custom",
                                   "d2" if other and row == "R7-other-command" else "d")
            elif what == "e":
                end(runs[name], a if name == "A" else b)
        judge(row, holds)

    # once for real: A is stopped by B, a newer run of the same entry in the same session
    c.folder = c.dir / "real"
    root = dc_testrepo.copy(c.folder, files={"a.txt": "a"})
    agent = root / ".agent"
    argv = c.job("same")
    entries = c.dir / "verify.json"
    entries.write_text(json.dumps([{"id": "custom", "argv": argv, "cwd": ".", "tier": "milestone"}]),
                       encoding="utf-8")
    subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_state.py"), "--root", str(root),
                    "--set", "VERIFY", "--file", str(entries)], check=True, capture_output=True, env=c.env())
    opts = ("--record", "custom", "--digest", dc_verify.digest_for(argv, "."))
    stored = lambda: dc_verify.load_records(agent).get("custom") or {}
    old = c.start("old", argv, *opts, CLAUDE_CODE_SESSION_ID="s1")
    c.seen("start same")
    of_old = stored().get("run")
    new = c.start("new", argv, *opts, CLAUDE_CODE_SESSION_ID="s1")
    code, out = c.finish(old, limit=15)
    after_old = stored()
    check("real: the replaced run exits 6 and leaves the newer run's marker",
          code == 6 and dc_run.REPLACED in out and after_old.get("status") == "not-run"
          and after_old.get("run") not in (None, of_old), (code, after_old, out))
    c.go("same")
    code, out = c.finish(new)
    check("real R1: then the newer run passes and the entry is free",
          code == 0 and stored().get("status") == "pass", (code, stored(), out))

    # the same for a tier: a second `--tier` of the same command and session replaces the first
    stored = lambda: dc_verify.load_records(agent).get(dc_verify.TIER_RECORD_PREFIX + "milestone") or {}
    # a tier runs only an allowlisted runner without approval: a stand-in `pytest` that is the job
    (root / "pytest.py").write_text(f"import runpy, sys\nsys.argv = {c.job('tier')[2:]!r}\n"
                                 "runpy.run_path(sys.argv[0], run_name='__main__')\n", encoding="utf-8")
    argv = ["python", "-m", "pytest"]
    entries.write_text(json.dumps([{"id": "custom", "argv": argv, "cwd": ".", "tier": "milestone"}]),
                       encoding="utf-8")
    subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_state.py"), "--root", str(root),
                    "--set", "VERIFY", "--file", str(entries)], check=True, capture_output=True, env=c.env())

    def tier(key):
        out = c.dir / f"{key}.out"
        with open(out, "wb") as f:
            proc = subprocess.Popen([sys.executable, "-B", str(SCRIPTS / "dc_verify.py"), "--root", str(root),
                                     "--tier", "milestone", "--allow-no-state"], stdout=f,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    env=c.env(CLAUDE_CODE_SESSION_ID="s1", PYTHONDONTWRITEBYTECODE="1"))
        started.append(proc)
        c.outputs[proc] = out
        return proc

    old = tier("old-tier")
    c.seen("start tier")
    new = tier("new-tier")
    code, out = c.finish(old, limit=15)
    after_old = stored()
    check("real T: the replaced tier run ends as replaced and leaves the newer run's marker",
          code not in (0, "hung") and dc_run.REPLACED in out and after_old.get("status") == "not-run"
          and not after_old.get("never_ran") and not after_old.get("earlier"), (code, after_old, out))
    c.go("tier")
    code, out = c.finish(new)
    check("real T R1: then the newer tier run passes and the tier is free",
          code == 0 and stored().get("status") == "pass" and not dc_verify.record_hold(root),
          (code, stored(), out))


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

    def untouched(count):
        """All `count` runs hold a ticket and none was told to stop."""
        live = tickets(c)
        return len(live) == count and not any(dc_run._stop_file(p).exists() for p in live)

    def starts(line, count):
        end = time.time() + 10
        while c.lines().count(line) < count and time.time() < end:
            time.sleep(0.05)

    c = Case("replaced-elsewhere", places=3)
    argv = c.job("same")
    runs = [c.start("old", argv, CLAUDE_CODE_SESSION_ID="s1")]
    c.seen("start same")
    home, c.folder = c.folder, c.dir / "second"
    c.folder.mkdir()
    runs.append(c.start("folder", argv, CLAUDE_CODE_SESSION_ID="s1"))
    c.folder = home
    starts("start same", 2)
    runs.append(c.start("argv", c.job("else"), CLAUDE_CODE_SESSION_ID="s1"))
    c.seen("start else")
    check("the same session in another folder, or with another command, replaces nothing",
          untouched(3) and runs[0].poll() is None, c.text(runs[0]))
    c.go("same")
    c.go("else")
    codes = [c.finish(p)[0] for p in runs]
    check("all three pass", codes == [0, 0, 0], (codes, c.text(runs[0])))

    c = Case("replaced-nobody", places=2)
    argv = c.job("same")
    nobody = {"CLAUDE_CODE_SESSION_ID": "", "CLAUDE_PID": ""}
    runs = [c.start("first", argv, **nobody)]
    c.seen("start same")
    runs.append(c.start("second", argv, **nobody))
    starts("start same", 2)
    check("a run with no session replaces nothing", untouched(2) and runs[0].poll() is None, c.text(runs[0]))
    c.go("same")
    codes = [c.finish(p)[0] for p in runs]
    check("both runs with no session pass", codes == [0, 0], (codes, c.text(runs[0])))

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

    if os.name != "nt":
        c = Case("group-killed")
        with open(c.dir / "a.out", "wb") as f:
            proc = subprocess.Popen([sys.executable, "-B", str(RUN), "run", "--", *tree(c)], stdout=f,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    cwd=str(c.folder), env=c.env(), start_new_session=True)
        started.append(proc)
        found = pids(c)
        up = all(found) and all(alive(p) for p in found)
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(10)
        check("a signal to the runner's whole group leaves no grandchild", up and gone(found), found)


def chain(case, argv, depth=0, session="", python=sys.executable, host=sys.executable):
    """Test-owned parents over a run: (the top process, the pid of the run)."""
    full = [python, "-B", str(RUN), "run", "--", *argv]
    data = json.dumps([depth, str(case.log), str(case.release("chain")), session, full])
    top = subprocess.Popen([host, "-B", str(CHAIN), data], cwd=str(case.folder), env=case.env())
    started.append(top)
    case.outputs[top] = case.log / "out"
    return top, noted(case.log, "chain0")


def venv_caller():
    """A venv's python.exe on Windows is a launcher, which outlives the caller of the run."""
    c = Case("venv-caller")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(c.dir / "venv")], check=True,
                   capture_output=True, timeout=60)
    python = c.dir / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    caller, runner = chain(c, tree(c), python=str(python))
    found = pids(c)
    up = all(found) and all(alive(p) for p in found)
    caller.kill()
    caller.wait(10)
    check("a venv python's run ends when its caller is killed",
          up and gone(found) and gone([runner]), (found, runner))
    c.go("t")


def grandparent():
    c = Case("grandparent")
    base = getattr(sys, "_base_executable", sys.executable)  # no launcher between
    top, runner = chain(c, c.job("a"), depth=1, python=base, host=base)
    middle = noted(c.log, "chain1")
    up = c.seen("start a") and alive(runner)
    top.kill()
    top.wait(10)
    ran_on = not until(lambda: not alive(runner), 2)  # the watch looks every 0.2 s
    check("a grandparent that ends while the parent lives does not end the run",
          up and alive(middle) and ran_on and "end a" not in c.lines(), (middle, runner, c.lines()))
    c.go("a")
    c.release("chain").write_bytes(b"")
    gone([runner, middle])


def zombie():
    """Without /proc only ps can tell an exited, unreaped process from a running one."""
    def no_proc(path, *a, **k):
        if path.as_posix().startswith("/proc/"):
            raise FileNotFoundError(path)
        return read(path, *a, **k)

    def ps(state):
        return lambda argv, **k: subprocess.CompletedProcess(argv, 0, state, b"")

    read, kill, run = Path.read_text, os.kill, subprocess.run
    got = []
    Path.read_text = no_proc
    try:
        os.kill = lambda pid, sig: None  # it answers, as a zombie does
        for pid, state in ((2000000001, b"Z+\n"), (2000000002, b"S\n")):
            subprocess.run = ps(state)
            got.append(dc_run._Host._alive(pid))
    finally:
        Path.read_text, os.kill, subprocess.run = read, kill, run
    check("no /proc: a process ps calls a zombie is gone, a sleeping one is not", got == [False, True], got)
    if os.name != "nt":
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        Path.read_text = no_proc
        try:
            ended = until(lambda: not dc_run._Host._alive(proc.pid))
        finally:
            Path.read_text = read
            proc.wait(10)
        check("no /proc: an exited, unreaped child is gone", ended)


def overlapping():
    """A run that was overtaken writes neither the record nor the log; what is saved is one run's."""
    c = Case("overlapping")
    root = dc_testrepo.copy(c.dir / "repo", files={"a.txt": "a"})
    agent = root / ".agent"
    agent.mkdir(exist_ok=True)
    shared = agent / "dcrun-custom.log"

    def begin():
        shared.unlink(missing_ok=True)
        pair = []
        for _ in range(2):
            record = dc_run._Record.__new__(dc_run._Record)
            record.verify, record.id, record.final = dc_verify, "custom", False
            record.root, record.agent, record.digest = root, agent, "d"
            record.start()
            pair.append(record)
        return pair

    def save(record, status, text):
        with contextlib.redirect_stdout(io.StringIO()):
            record.save(dc_run.Result(status, int(status == "FAIL"), 0.0, 0.0, 0, text))

    def stored():
        return dc_verify.load_records(agent)["custom"]

    def seen():
        return stored()["status"], shared.read_text(encoding="utf-8") if shared.exists() else None

    def one_fail(last):
        """Under the top record: exactly A's fail, and no never ran; A's mark is the last saved."""
        rec = stored()
        return (len(rec.get("earlier") or []) == 1 and bool(rec["earlier"][0].get("tree"))
                and "never_ran" not in rec and rec.get("last") == last)

    def one_more_frees(row):
        after = dc_run._Record.__new__(dc_run._Record)
        after.verify, after.id, after.final = dc_verify, "custom", False
        after.root, after.agent, after.digest = root, agent, "d"
        after.start()
        save(after, "PASS", "after")
        check(f"{row} one more run, started after both ended, frees it", seen() == ("pass", "after\n"), seen())

    for row, mine in (("E1", "PASS"), ("E2", "FAIL")):
        for theirs in ("PASS", "FAIL"):
            older, newer = begin()
            save(newer, theirs, "newer")
            save(older, mine, "older")
            if (mine, theirs) == ("FAIL", "PASS"):  # the newer run started before the older fail ended
                rec = stored()  # the log belongs to the record on top: A's fail, A's text
                check("E2 an older FAIL saved after a newer PASS is held: its record and log on top",
                      (seen(), rec.get("last"), rec.get("earlier"), rec.get("never_ran"))
                      == (("fail", "older\n"), older.token, None, None), (seen(), rec))
                one_more_frees(row)
                continue
            check(f"{row} an older {mine} leaves a newer {theirs} and its log",
                  seen() == (theirs.lower(), "newer\n"), seen())
    for row, mine in (("E3", "PASS"), ("E4", "FAIL")):
        older, newer = begin()
        save(older, mine, "older")
        check(f"{row} an older {mine} leaves the marker of the run under way, and writes no log",
              (seen(), stored().get("run")) == (("not-run", None), newer.token)
              and (mine != "FAIL" or one_fail(older.token)), (seen(), stored()))
        save(newer, "PASS", "newer")
        if mine == "PASS":
            check(f"{row} then the newer one saves its own result", seen() == ("pass", "newer\n"), seen())
        else:
            check("E4 then the newer PASS does not count: the older fail is kept under the start mark",
                  (seen(), stored().get("run")) == (("not-run", None), newer.token)
                  and one_fail(older.token), (seen(), stored()))
            one_more_frees(row)

    older, newer = begin()
    save(older, "FAIL", "older")
    write = dc_run._dcio.atomic_write

    def stop_at_log(path, text):
        if Path(path).name == shared.name:
            raise OSError("stopped")
        write(path, text)

    dc_run._dcio.atomic_write = stop_at_log
    try:
        save(newer, "FAIL", "AssertionError: newer")
    except OSError:
        pass
    finally:
        dc_run._dcio.atomic_write = write
    own = dc_verify.fail_hash("AssertionError: newer")
    check("E6 a stop before the log leaves the newer run's record and no older log",
          (stored().get("fail"), seen()) == (own, ("fail", None)), (stored(), seen()))

    def overwritten(path, text):
        write(path, text)
        if Path(path).name == shared.name:
            write(path, "AssertionError: another\n")

    older, newer = begin()
    dc_run._dcio.atomic_write = overwritten
    try:
        save(newer, "FAIL", "one\rAssertionError: mine\r\nend")
    finally:
        dc_run._dcio.atomic_write = write
    check("the fail hash is that of the run's own text",
          stored().get("fail") == dc_verify.fail_hash("AssertionError: mine"), stored())

    for mine in ("PASS", "FAIL"):
        dc_verify.records_path(agent).unlink()  # so that only this turn's fails are on record
        older, newer = begin()
        shared.write_text("by hand\n", encoding="utf-8")
        dc_verify.save_record(agent, "custom", "d", "fail", str(shared))
        kept = stored()
        save(newer, mine, "run")
        rec = stored()
        if mine == "PASS":
            check("E9 a PASS after a fail recorded by hand writes neither record nor log",
                  (rec, seen()) == (kept, ("fail", "by hand\n")), (rec, seen()))
            continue
        earlier = rec.get("earlier") or []
        check("E9 a FAIL after a fail recorded by hand: the hand record and log stay, the run's fail under it",
              seen() == ("fail", "by hand\n") and "earlier" not in kept and "never_ran" not in rec
              and rec.get("last") == newer.token and len(earlier) == 1
              and earlier[0].get("tree") == dc_verify.tree_fingerprint(root), (rec, seen(), kept))


def program_start():
    """The run whose program starts last is the one that saves, whatever the asking order."""
    c = Case("program-start")
    root = dc_testrepo.copy(c.dir / "repo", files={"a.txt": "a"})
    agent = root / ".agent"
    agent.mkdir(exist_ok=True)

    def ask():
        record = dc_run._Record.__new__(dc_run._Record)
        record.verify, record.id, record.final = dc_verify, "custom", False
        record.root, record.agent, record.digest = root, agent, "d"
        record.start()
        return record

    def save(record, status, code):
        with contextlib.redirect_stdout(io.StringIO()):
            record.save(dc_run.Result(status, code, 0.0, 0.0, 0, "out"))
        return dc_verify.load_records(agent)["custom"]["status"]

    a, b = ask(), ask()
    for record in (b, a):
        getattr(record, "mark", lambda: None)()
    def held():
        rec = dc_verify.load_records(agent)["custom"]
        earlier = rec.get("earlier") or []
        return (rec["status"], rec.get("run"), rec.get("last"), rec.get("never_ran"),
                [bool(e.get("tree")) for e in earlier], (agent / "dcrun-custom.log").exists())

    first = save(b, "FAIL", 1)
    one = held()
    last = save(a, "PASS", 0)
    check("the run that started first has its fail held: the last one's pass does not count",
          (first, last, one, held()) == ("not-run", "not-run")
          + (("not-run", a.token, b.token, None, [True], False),) * 2, (first, last, one, held()))
    after = ask()
    getattr(after, "mark", lambda: None)()
    freed = save(after, "PASS", 0)
    check("one more run after that fail frees it",
          (freed, dc_verify.load_records(agent)["custom"].get("earlier")) == ("pass", None),
          dc_verify.load_records(agent)["custom"])
    seen = []
    try:
        dc_run.execute(["python", "-c", "pass"], cwd=root, timeout=30, max_wait=30,
                       on_start=lambda: seen.append(1))
    except TypeError as exc:
        seen.append(str(exc))
    check("the start of the program is told once", seen == [1], seen)


def tier_overlap():
    """Tier runs that overlap: the run that started later decides, a fail is never lost."""
    import threading
    from datetime import datetime, timedelta, timezone
    c = Case("tier-overlap")
    entry = {"id": "t", "argv": ["python", "-V"], "cwd": ".", "tier": "fast"}
    clock = [datetime(2020, 1, 1, tzinfo=timezone.utc)]

    class Tick(datetime):
        @classmethod
        def now(cls, tz=None):
            clock[0] += timedelta(seconds=1)
            return clock[0]

    class Killed(Exception):
        pass

    local = threading.local()

    def run_entry(entry, *args, **kwargs):
        run = local.run
        run.entered.set()
        if not run.release.wait(30) or run.status == "KILL":
            raise Killed()
        return {**entry, "status": run.status, "duration": 0.0, "detail": "marker-" + run.name}

    class Run:
        def __init__(self, root, name, tier="fast"):
            self.name, self.status = name, "KILL"
            self.entered, self.release = threading.Event(), threading.Event()
            argv = ["dc_verify.py", "--root", str(root), "--tier", tier, "--allow-no-state"]

            def body():
                local.run = self
                try:
                    dc_verify.main()
                except Killed:
                    pass
                except BaseException as exc:  # shown by the check that follows
                    print("RUN BROKE", repr(exc))
                    self.entered.set()

            sys.argv = argv
            self.thread = threading.Thread(target=body, daemon=True)
            self.thread.start()
            self.entered.wait(30)

        def finish(self, status):
            self.status = status
            self.release.set()
            self.thread.join(30)

    def repo(name):
        root = dc_testrepo.copy(c.dir / name, files={"a.txt": "a"})
        (root / ".agent").mkdir(exist_ok=True)
        return root

    def seen(root, tier="fast"):
        rec = dc_verify.load_records(root / ".agent").get("tier:" + tier) or {}
        log = root / ".agent" / "verify.log"
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        return rec.get("status"), ",".join(re.findall(r"marker-(\w+)", text))

    saved = dc_verify.stored_entries, dc_verify.run_entry, dc_verify.datetime, sys.argv
    write = dc_verify._dcio.atomic_write
    dc_verify.stored_entries = lambda root: [dict(entry)]
    dc_verify.run_entry, dc_verify.datetime = run_entry, Tick
    out = io.StringIO()
    stored = {"PASS": "pass", "FAIL": "fail", "NOT-RUN": "not-run"}
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            results = []
            for row, mine in (("T1/T2", "PASS"), ("T3", "FAIL"), ("T4", "NOT-RUN")):
                for theirs in ("PASS", "FAIL"):
                    for order in ("older first", "newer first"):
                        root = repo(f"r{len(results)}")
                        Run(root, "base").finish("PASS")
                        older, newer = Run(root, "older"), Run(root, "newer")
                        want = (stored[theirs], "newer")
                        if order == "older first":
                            older.finish(mine)
                            between = seen(root)
                            ok = between == (("pass", "base") if mine == "PASS" else (stored[mine], "older"))
                            newer.finish(theirs)
                        else:
                            newer.finish(theirs)
                            older.finish(mine)
                            between, ok = "", True
                        name = f"{row} {mine}/{theirs} {order}"
                        if mine == "PASS" or theirs == "FAIL":
                            rec = dc_verify.load_records(root / ".agent").get("tier:fast") or {}
                            never = mine != "NOT-RUN" or order != "older first" or rec.get("never_ran") is True
                            results.append((name, ok and never and seen(root) == want,
                                            (between, seen(root), rec.get("never_ran"))))
                            continue
                        # the newer run started before the older one ended: its pass does not count
                        records = dc_verify.load_records(root / ".agent")
                        held = dc_review.failed_tier(root) or dc_verify.record_hold(root)
                        rec = records.get("tier:fast") or {}  # A's hold alone, by its status and its log
                        results.append((name, ok and bool(held) and seen(root) == (stored[mine], "older")
                                        and not rec.get("earlier") and not rec.get("never_ran"),
                                        (between, seen(root), held, records.get("tier:fast"))))
                        Run(root, "after").finish("PASS")
                        held = dc_review.failed_tier(root) or dc_verify.record_hold(root)
                        results.append((f"{name}: one more run frees it",
                                        not held and seen(root) == ("pass", "after"), (held, seen(root))))
            root = repo("n3")
            Run(root, "base").finish("PASS")
            a, b = Run(root, "a"), Run(root, "b")
            a.finish("FAIL")
            b.finish("KILL")
            results.append(("N3 older fails, newer is killed: no pass", seen(root)[0] == "fail", seen(root)))
            for row, mine in (("T6", "FAIL"), ("T8", "PASS")):
                root = repo(row)
                Run(root, "base").finish("FAIL" if mine == "PASS" else "PASS")
                before = seen(root)
                run = Run(root, "new")

                def stop(path, text):
                    if str(path).endswith("verify.log"):
                        raise Killed()
                    write(path, text)

                dc_verify._dcio.atomic_write = stop
                run.finish(mine)
                dc_verify._dcio.atomic_write = write
                results.append((f"{row} a stop between record and log: new record, old log",
                                seen(root) == (stored[mine], before[1]), seen(root)))
            root = repo("skip")
            Run(root, "base").finish("PASS")
            path = dc_verify.records_path(root / ".agent")
            was = dc_verify.load_records(root / ".agent"), seen(root)
            Run(root, "skipper").finish("SKIP")
            now = dc_verify.load_records(root / ".agent"), seen(root)
            results.append(("a run that only skips leaves the record", now[0] == was[0], now[1]))
            root = repo("pin")
            Run(root, "base").finish("PASS")
            pins = dc_review.record_pins(root)
            run = Run(root, "started", "fast")
            one = dc_review.record_pins(root)
            other = Run(root, "first-final", "final")
            two = dc_review.record_pins(root)
            run.finish("KILL")
            other.finish("KILL")
            results.append(("a run that starts leaves the pins", pins == one == two, (pins, one, two)))
            root = repo("blank")
            dc_verify.save_record(root / ".agent", "tier:fast", "d", "pass", "")
            path = dc_verify.records_path(root / ".agent")
            records = dc_verify.load_records(root / ".agent")
            records["tier:fast"]["blank"] = True
            write(path, dc_verify.json.dumps(records))
            results.append(("a pass that calls itself blank is pinned all the same",
                            "tier:fast" in dc_review.record_pins(root), dc_review.record_pins(root)))
            root = repo("r1case")
            final = Run(root, "final", "final")
            Run(root, "milestone", "milestone").finish("FAIL")
            held = dc_review.check_hold(root)
            final.finish("PASS")
            results.append(("R1 a final pass begun before a milestone fail does not lift it",
                            bool(held) and bool(dc_review.check_hold(root)),
                            (held, dc_review.check_hold(root))))
            Run(root, "later", "final").finish("PASS")
            results.append(("R1 control: a final pass begun after the fail lifts it",
                            not dc_review.check_hold(root), dc_review.check_hold(root)))
            root = repo("r2case")
            Run(root, "milestone", "milestone").finish("FAIL")
            was, clock[0] = clock[0], datetime(2999, 1, 1, tzinfo=timezone.utc)
            Run(root, "ahead", "final").finish("PASS")
            clock[0] = was
            results.append(("R2 a final pass dated in the future lifts no fail",
                            bool(dc_review.check_hold(root)), dc_review.check_hold(root)))
            def old_save(root, status, tier="fast"):
                """What a release without run tokens leaves: the whole record, no `run`, no `pending`."""
                dc_verify.save_record(root / ".agent", "tier:" + tier, "d", status, "",
                                      dc_verify.tree_fingerprint(root))
                rec = dc_verify.load_records(root / ".agent")["tier:" + tier]
                return "run" not in rec and "pending" not in rec

            for before in ("none", "pass"):
                root = repo("old-during-" + before)
                plain = before == "none" or old_save(root, before)
                run = Run(root, "older")
                plain = old_save(root, "fail") and plain
                run.finish("PASS")
                results.append((f"old release: its newer fail stays, record before: {before}",
                                plain and seen(root)[0] == "fail", (plain, seen(root))))
            for status in ("PASS", "FAIL"):
                root = repo("old-before-" + status)
                plain = old_save(root, "fail")
                Run(root, "newer").finish(status)
                results.append((f"old release: its older fail gives way to a newer {status}",
                                plain and seen(root) == (status.lower(), "newer"), (plain, seen(root))))
            root = repo("old-overlap")
            plain = old_save(root, "pass")
            older, newer = Run(root, "older"), Run(root, "newer")
            newer.finish("FAIL")
            older.finish("PASS")
            results.append(("old release: over its pass, a newer fail stands against an older pass",
                            plain and seen(root) == ("fail", "newer"), (plain, seen(root))))
            root = repo("old-final")
            plain = old_save(root, "pass", "final")
            Run(root, "milestone", "milestone").finish("FAIL")
            results.append(("old release: its older final pass lifts no newer fail",
                            plain and bool(dc_review.check_hold(root)), (plain, dc_review.check_hold(root))))
    finally:
        dc_verify.stored_entries, dc_verify.run_entry, dc_verify.datetime, sys.argv = saved
        dc_verify._dcio.atomic_write = write
    check("no tier run broke", "RUN BROKE" not in out.getvalue(),
          re.findall(r"RUN BROKE.*", out.getvalue())[:2])
    for name, ok, detail in results:
        check(name, ok, str(detail)[:160])


def older_pass():
    """Two runs of one record that overlap: the earlier one's pass never covers the later one."""
    c = Case("older-pass")
    root = dc_testrepo.copy(c.dir / "repo", files={"a.txt": "a"})
    agent = root / ".agent"
    agent.mkdir(exist_ok=True)

    def begin():
        record = dc_run._Record.__new__(dc_run._Record)
        record.verify, record.id, record.final = dc_verify, "custom", False
        record.root, record.agent, record.digest = root, agent, "d"
        record.start()
        return record

    def save(record, status, code, text="out"):
        with contextlib.redirect_stdout(io.StringIO()):
            record.save(dc_run.Result(status, code, 0.0, 0.0, 0, text))

    def stored():
        return dc_verify.load_records(agent)["custom"]["status"]

    older, newer = begin(), begin()
    save(newer, "FAIL", 1)
    save(older, "PASS", 0)
    check("an older pass saved after a newer fail leaves the fail", stored() == "fail", stored())
    older, newer = begin(), begin()
    save(older, "PASS", 0)
    between = stored()
    save(newer, "FAIL", 1)
    check("an older pass saved before the newer fail is not stored either",
          (between, stored()) == ("not-run", "fail"), (between, stored()))
    older, newer = begin(), begin()
    save(newer, "FAIL", 1)
    save(older, "NOT-RUN", None)
    check("an older run that did not run leaves a newer fail", stored() == "fail", stored())
    dc_verify.records_path(agent).unlink()  # so that only this turn's holds are on record
    (agent / "dcrun-custom.log").unlink(missing_ok=True)
    older, newer = begin(), begin()
    save(older, "FAIL", 1, "older")
    save(newer, "PASS", 0, "newer")
    rec = dc_verify.load_records(agent)["custom"]
    log = agent / "dcrun-custom.log"
    text = log.read_text(encoding="utf-8") if log.exists() else None
    got = (rec["status"], text, rec.get("run"), rec.get("last"), rec.get("never_ran"),
           len(rec.get("earlier") or []))
    check("an older fail saved under a later run is held as a fail: that run's pass does not count",
          got == ("not-run", None, newer.token, older.token, None, 1), (got, rec))
    save(begin(), "PASS", 0)
    check("one more run, started after both ended, passes and frees it", stored() == "pass", stored())
    older, newer = begin(), begin()
    save(newer, "NOT-RUN", None)
    save(older, "PASS", 0)
    check("an older pass does not cover a later run that did not run", stored() == "not-run", stored())
    tier = dc_verify.TIER_RECORD_PREFIX + "milestone"
    alone = begin()
    dc_verify.save_record(agent, tier, "d", "pass", "")
    save(alone, "PASS", 0)
    check("a tier run beside a run does not cost it its pass", stored() == "pass", stored())
    older = begin()
    dc_verify.save_record(agent, "custom", "d", "fail", "")
    save(older, "PASS", 0)
    check("a fail recorded by hand during a run stays", stored() == "fail", stored())

    dc_verify.save_record(agent, "held", "d", "fail", "", tree="t", fail="f")  # before either run
    pair = []
    for _ in range(2):
        record = dc_run._Record.__new__(dc_run._Record)
        record.verify, record.id, record.final = dc_verify, "held", False
        record.root, record.agent, record.digest = root, agent, "d"
        record.start()
        pair.append(record)
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        pair[0].save(dc_run.Result("PASS", 0, 0.0, 0.0, 0, "out"))
    check("an overtaken pass says the record holds a fail, not that it came in since",
          "not saved" in said.getvalue() and "holds a fail" in said.getvalue()
          and "since it started" not in said.getvalue(), said.getvalue())


# R58 order table. A hold is a fail or a "never ran"; it goes only for a pass of a run that started after it ended.
# id, order, A, B, holds left ("" is free)
ORDER_ROWS = [(row[0], row[1], row[2], row[3], row[4] if len(row) > 4 else "") for row in (line.split() for line in """
S1 SEQ fail pass
S2 SEQ never pass
S3 SEQ pass fail B
S4 SEQ pass never B
S5 SEQ fail never AB
S6 SEQ never fail AB
S7 SEQ pass pass
I1 IN fail pass A
I2 IN never pass A
I3 IN pass fail B
I4 IN pass never B
I5 IN fail never AB
I6 IN never fail AB
I7 IN pass pass
C1 CROSS fail pass A
C2 CROSS never pass A
C3 CROSS pass fail B
C4 CROSS pass never B
C5 CROSS fail never AB
C6 CROSS never fail AB
C7 CROSS pass pass
""".split("\n") if line.strip())]
ORDERS = {"SEQ": "As Ae Bs Be", "IN": "As Bs Be Ae", "CROSS": "As Bs Ae Be"}


def order_table():
    """Which hold stays, by the order of two runs: entry records (E) and tier records (T)."""
    import threading
    from datetime import datetime, timedelta, timezone
    c = Case("order-table")
    tier_id = dc_verify.TIER_RECORD_PREFIX + "milestone"
    word = {"pass": "PASS", "fail": "FAIL", "never": "NOT-RUN", "kill": "KILL", "skip": "SKIP"}
    said_by = {"printed": dc_run.ORPHANED, "replaced": dc_run.REPLACED, "orphaned": dc_run.ORPHANED, "waited": "NOT RUN: waited 30 min",
               "missing": "command not found: x"}
    local = threading.local()
    made = []
    # One second for each event, no sleeps; `frozen` keeps a row in one second on purpose.
    clock, frozen = [datetime.now(timezone.utc).replace(microsecond=0)], [False]

    class Tick(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0]

    def tick():
        if not frozen[0]:
            clock[0] += timedelta(seconds=1)

    def run_entry(entry, *args, **kwargs):
        run = local.run
        run.entered.set()
        if not run.release.wait(60) or run.status == "KILL":
            raise SystemExit(99)
        return {**entry, "status": run.status, "duration": 0.0, "detail": run.detail}

    class Tier:
        def __init__(self, root, tier="milestone"):
            self.status, self.token, self.detail = "KILL", None, "x"
            self.entered, self.release = threading.Event(), threading.Event()

            def body():
                local.run = self
                try:
                    dc_verify.main()
                except SystemExit:
                    pass

            tick()
            sys.argv = ["dc_verify.py", "--root", str(root), "--tier", tier, "--allow-no-state"]
            self.thread = threading.Thread(target=body, daemon=True)
            self.thread.start()
            made.append(self)
            if not self.entered.wait(60):
                raise RuntimeError("tier run never reached its check")

        def end(self, result):
            tick()
            self.status, self.detail = word.get(result, "NOT-RUN"), said_by.get(result, "x")
            self.release.set()
            self.thread.join(60)

    class Entry:
        def __init__(self, root):
            r = self.record = dc_run._Record.__new__(dc_run._Record)
            r.verify, r.id, r.final = dc_verify, "custom", False
            r.root, r.agent, r.digest = root, root / ".agent", "d"
            tick()
            r.start()
            self.token = r.token

        def end(self, result):
            tick()
            if result != "kill":
                self.record.save(dc_run.Result(word[result], {"pass": 0, "fail": 1, "never": None}[result],
                                               0.0, 0.0, 0, "out"))

    shared = dc_testrepo.copy(c.dir / "r", files={"a.txt": "a"})

    def repo():  # one repository for every row: only its records and a.txt ever change
        shutil.rmtree(shared / ".agent", ignore_errors=True)
        (shared / ".agent").mkdir()
        (shared / "a.txt").write_text("a", encoding="utf-8")
        return shared

    prints = {}

    def once(real_print):  # git is asked once per content of the only file that changes
        def cached(root, *args, **kwargs):
            key = (real_print.__name__, str(root), (shared / "a.txt").read_bytes(), repr((args, kwargs)))
            if key not in prints:
                prints[key] = real_print(root, *args, **kwargs)
            return prints[key]
        return cached

    def rid(kind):
        return "custom" if kind == "E" else tier_id

    def new(kind, root):
        return Entry(root) if kind == "E" else Tier(root)

    def old(kind, root, status, when=None):
        """The whole record as 1.23.0 writes it: no `run`, `pending` or `during`."""
        tick()
        agent = root / ".agent"
        records = dc_verify.load_records(agent)
        tree, content = dc_verify.tree_fingerprint(root), dc_verify.content_fingerprint(root)
        records[rid(kind)] = {
            "digest": "d" if kind == "E" else dc_verify.verify_digest(root), "tree": tree, "status": status,
            "when": when or Tick.now(timezone.utc).replace(microsecond=0).isoformat(), "log": "",
            **({"fail": "sha256:0123456789ab"} if status == "fail" else {}), "content": content}
        dc_verify.records_path(agent).write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")

    def pin(root):
        fix = {"records_at": dc_verify.load_records(root / ".agent")}
        dc_verify.slim_fix(root, fix)
        return fix["records_at"]

    def dicts(value):
        if isinstance(value, dict):
            yield value
            value = list(value.values())
        if isinstance(value, list):
            for item in value:
                yield from dicts(item)

    def judge(name, kind, root, holds, markers=(), was=None, dead=False, odd=False):
        """holds: the kinds ("fail", "never") that must be on record; empty means free.
        `odd`: the record must read as odd or forged (True) or must not (False)."""
        rec = dc_verify.load_records(root / ".agent").get(rid(kind)) or {}
        if kind == "E":
            free = rec.get("status") == "pass"
        else:
            free = bool(dc_review.gate3_status(root)) and not dc_review.failed_tier(root) and not dc_verify.record_hold(root)
        found = set()
        for item in dicts(rec):
            marker = item is rec and not dead and (item.get("blank") or kind == "E" and item.get("run") in markers)
            if item.get("never_ran") or item.get("status") == "not-run" and not marker:
                found.add("never")
            if item.get("status") == "fail" or (item is not rec and "status" not in item and not item.get("never_ran")
                                                and (item.get("tree") or item.get("content") or item.get("unknown"))):
                found.add("fail")
        wrong = []
        if free != (not holds):
            wrong.append("answer free" if free else "answer held")
        if holds:
            wrong += [f"no {h} on record" for h in sorted(set(holds) - found)]
            if any(item.get("unknown") for item in dicts(rec)):
                wrong.append("unknown on record")
            if kind == "T" and odd != bool(dc_verify._odd_earlier(rec)
                                           or dc_verify.earlier_forged((was or {}).get(tier_id) or {}, rec)):
                wrong.append("not odd" if odd else "odd or forged")
        elif not free:
            pass
        if dc_verify.record_hold(root).startswith("DAMAGED"):
            wrong.append("record damaged")
        short = {k: rec[k] for k in ("status", "never_ran", "unknown", "during") if k in rec}
        for k in ("run", "pending"):
            if k in rec:
                short[k] = 1
        if "earlier" in rec:
            short["earlier"] = [sorted(set(e) - {"tree", "content", "when"}) or "fail" for e in rec["earlier"]]
        check(name, not wrong, f"want {'held ' + '+'.join(holds) if holds else 'free'}; {', '.join(wrong)}; rec {short}")

    def play(kind, root, events, results):
        """events: "As" starts run A, "Ae" ends it with results["A"]."""
        runs, was = {}, None
        for event in events.split():
            name, what = event[0], event[1]
            if what == "s":
                runs[name] = new(kind, root)
                was = was or pin(root)
            else:
                runs[name].end(results[name])
        return runs, was

    def reading(kind, root, was):
        """(free, read as odd or forged) as it is."""
        rec = dc_verify.load_records(root / ".agent").get(rid(kind)) or {}
        if kind == "E":
            return rec.get("status") == "pass", False
        free = bool(dc_review.gate3_status(root)) and not dc_review.failed_tier(root) \
            and not dc_verify.record_hold(root)
        return free, bool(dc_verify._odd_earlier(rec)
                          or dc_verify.earlier_forged((was or {}).get(tier_id) or {}, rec))

    SAME_SECOND = {"E": (False, False), "T": (False, True)}

    def then_pass(name, kind, root):
        new(kind, root).end("pass")
        judge(name, kind, root, [])

    def table(kind):
        for row, order, a, b, left in ORDER_ROWS:
            results = {"A": a, "B": b, "D": "pass"}
            holds = [results[x] for x in left]
            events = ORDERS[order]
            root = repo()
            _, was = play(kind, root, events, results)
            judge(f"{row}/{kind}", kind, root, holds, was=was)
            if not left:
                continue
            then_pass(f"N1-{row}/{kind}", kind, root)
            *head, last_end = events.split()
            if results[last_end[0]] != "pass":  # D starts before the last one ends
                root = repo()
                _, was = play(kind, root, " ".join(head + ["Ds", last_end, "De"]), results)
                judge(f"N2-{row}/{kind}", kind, root, [results[last_end[0]]], was=was)

    def others(kind):
        for first in ("fail", "never"):
            root = repo()
            play(kind, root, "As Ae", {"A": first})
            (root / "a.txt").write_text("changed", encoding="utf-8")
            then_pass(f"N3-{first}/{kind}", kind, root)
        root = repo()
        runs, was = play(kind, root, "Bs Xs Be", {"B": "never"})
        runs["X"].end("kill")
        judge(f"N4/{kind}", kind, root, ["never"], markers=(runs["X"].token,), was=was)
        then_pass(f"N1-N4/{kind}", kind, root)
        for first, second in (("fail", "never"), ("never", "fail")):
            results = {"A": first, "B": second, "D": "pass"}
            frozen[0] = True  # N6: both holds in the same second
            root = repo()
            _, was = play(kind, root, "As Ae Bs Be", results)
            # Known limit, on the safe side: a never ran in the second of the fail reads odd.
            judge(f"N6-kept-{first}-{second}/{kind}", kind, root, [first, second], was=was,
                  odd=kind == "T" and first == "fail")
            root = repo()
            _, was = play(kind, root, "As Bs Ae Ds Be De", results)
            judge(f"N6-between-{first}-{second}/{kind}", kind, root, [second], was=was)
            frozen[0] = False
        # (b) a never ran added in the same second as a fail, then one pass a second later
        root = repo()
        frozen[0] = True
        _, was = play(kind, root, "As Ae Bs Be", {"A": "fail", "B": "never"})
        frozen[0] = False
        got = reading(kind, root, was)
        check(f"same-second-fail-never/{kind}", got == SAME_SECOND[kind], got)
        then_pass(f"same-second-then-pass/{kind}", kind, root)
        got = reading(kind, root, was)
        check(f"same-second-then-pass-not-odd/{kind}", got[0] and not got[1], got)
        # O: a release with no `run`, `pending` or `during`
        for row, at_start, saved, mine, holds in (
                ("O1", True, "fail", "pass", []), ("O2", False, "fail", "pass", ["fail"]),
                ("O3", False, "pass", "fail", ["fail"]), ("O4", False, "pass", "never", ["never"]),
                ("O5", False, "pass", "pass", []), ("O6", True, "fail", "fail", ["fail"])):
            root = repo()
            if at_start:
                old(kind, root, saved, "2020-01-01T00:00:00+00:00")
            run = new(kind, root)
            if not at_start:
                old(kind, root, saved)
            was = pin(root)
            run.end(mine)
            judge(f"{row}/{kind}", kind, root, holds, was=was)
            if holds:
                then_pass(f"N1-{row}/{kind}", kind, root)

    def replaced_tiers():  # REPLACED_ROWS again, on tier records
        real_digest = dc_verify.verify_digest
        for row, events, a, b, holds, before in REPLACED_ROWS:
            root = repo()
            if before:
                Tier(root).end("fail")
            runs = {}
            for event in events.split():
                name, what = event[0], event[1]
                if name == "B" and row == "R7-other-command":
                    dc_verify.verify_digest = lambda root: "d2"
                if what == "s":
                    runs[name] = Tier(root, "fast" if name == "B" and row == "R7-other-entry" else "milestone")
                elif what == "e":
                    runs[name].end(a if name == "A" else b)
                dc_verify.verify_digest = real_digest
            judge(f"{row}/T", "T", root, [{"F": "fail", "N": "never"}[h] for h in holds], dead="Bk" in events)

    def final_beside_milestone():
        root = repo()
        a = Tier(root, "final")
        Tier(root).end("fail")
        Tier(root).end("never")
        was = pin(root)
        a.end("pass")
        judge("N5/T", "T", root, ["fail", "never"], was=was)
        Tier(root, "final").end("pass")
        judge("N1-N5/T", "T", root, [])

    def final_in_the_same_second():  # (a), tiers only: an entry has no final run
        root = repo()
        frozen[0] = True
        Tier(root).end("fail")
        was = pin(root)
        Tier(root, "final").end("pass")
        frozen[0] = False
        judge("same-second-final-pass/T", "T", root, ["fail"], was=was)
        Tier(root, "final").end("pass")
        judge("same-second-final-then-pass/T", "T", root, [])

    def final_over_never():  # a milestone hold saved under a final run is not lifted by it
        for row, mine, after in (("P1", "pass", "final"), ("P1-fail", "fail", "final"),
                                 ("P1b", "pass", "milestone")):
            root = repo()
            a = Tier(root, "final")
            Tier(root).end("never")
            was = pin(root)
            a.end(mine)
            judge(f"{row}/T", "T", root, ["never"], was=was)  # A's own fail is on the final record
            check(f"{row}-never-holds/T", "milestone" in dc_verify.record_hold(root),
                  dc_verify.record_hold(root))
            check(f"{row}-own-result/T", bool(dc_review.failed_tier(root)) == (mine == "fail"),
                  dc_review.failed_tier(root))
            Tier(root, after).end("pass")
            judge(f"N1-{row}/T", "T", root, [])
        root = repo()
        Tier(root).end("never")
        was = pin(root)
        Tier(root, "final").end("pass")
        judge("P1c/T", "T", root, [], was=was)

    def finals_and_ends():  # a final pass lifts only the milestone holds saved before it began
        for ended in ("kill", "skip"):  # K: the mark on the older hold names a run that is gone
            for late in ("fail", "never"):
                root = repo()
                a = Tier(root, "final")
                first, second = Tier(root), Tier(root)
                if ended == "kill":
                    a.end("kill")
                second.end("fail")
                if ended == "skip":
                    a.end("skip")
                b = Tier(root, "final")
                first.end(late)
                was = pin(root)
                b.end("pass")
                judge(f"K-{ended}-{late}/T", "T", root, ["fail", late], was=was)
                Tier(root, "final").end("pass")
                judge(f"N1-K-{ended}-{late}/T", "T", root, [])
        for hold in ("fail", "never"):  # F: of two final runs, the later one ends with nothing to save
            for order in ("hold-b-a", "b-hold-a", "hold-a-b", "a-hold-b"):
                root = repo()
                runs = {"a": Tier(root, "final"), "b": Tier(root, "final")}
                for step in order.split("-"):
                    if step == "hold":
                        Tier(root).end(hold)
                    else:
                        runs[step].end("pass" if step == "a" else "skip")
                judge(f"F-{hold}-{order}/T", "T", root, [hold])
                Tier(root, "final").end("pass")
                judge(f"N1-F-{hold}-{order}/T", "T", root, [])

    def odd_marks():  # P2: a hand edit of a mark on the top record reads odd and holds
        for key, value in (("during", 5), ("during", []), ("during", ""), ("run", 5), ("pending", 5)):
            root = repo()
            a = Tier(root, "final")
            Tier(root).end("fail")
            was = pin(root)
            path = dc_verify.records_path(root / ".agent")
            records = dc_verify.load_records(root / ".agent")
            records[tier_id][key] = value
            path.write_text(json.dumps(records), encoding="utf-8")
            a.end("pass")
            judge(f"P2-{key}-{value!r}/T", "T", root, ["fail"], was=was, odd=True)

    entry = {"id": "t", "argv": ["python", "-V"], "cwd": ".", "tier": "fast"}
    saved = dc_verify.stored_entries, dc_verify.run_entry, dc_verify.datetime, sys.argv
    dc_verify.stored_entries = lambda root: [dict(entry)]
    dc_verify.run_entry, dc_verify.datetime = run_entry, Tick
    review_clock, dc_review.datetime = dc_review.datetime, Tick  # it refuses a future `when`
    fingerprints = dc_verify.tree_fingerprint, dc_verify.content_fingerprint
    dc_verify.tree_fingerprint, dc_verify.content_fingerprint = map(once, fingerprints)
    real, quiet = sys.stdout, io.StringIO()
    said = globals()["check"]

    def aloud(*args):
        with contextlib.redirect_stdout(real):
            said(*args)

    globals()["check"] = aloud
    try:
        with contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
            for part, args in ((table, ("E",)), (others, ("E",)), (table, ("T",)), (others, ("T",)),
                               (final_beside_milestone, ()),
                               (final_in_the_same_second, ()), (replaced_tiers, ()),
                               (final_over_never, ()), (finals_and_ends, ()),
                               (odd_marks, ())):
                part(*args)
    finally:
        globals()["check"] = said
        for run in made:
            if isinstance(run, Tier):
                run.release.set()
                run.thread.join(30)
        dc_verify.stored_entries, dc_verify.run_entry, dc_verify.datetime, sys.argv = saved
        dc_review.datetime = review_clock
        dc_verify.tree_fingerprint, dc_verify.content_fingerprint = fingerprints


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
if mode == 'spoil':
    pathlib.Path('new.txt').write_text('changed by a failing run')
    print('FAILED test_y - bang')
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
          and set(got) == {"digest", "tree", "status", "when", "log", "content", "run"} and got["run"], (code, out, got))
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

    code, out = run("spoil")
    got = stored()
    check("a fail that also changed the tree is still recorded as a fail",
          code == 2 and got.get("status") == "fail" and got.get("tree") is None and bool(got.get("fail"))
          and bool(got.get("log")) and "changed while it ran" in out, (code, out, got))

    dc_verify.save_record(agent, "custom", digest, "pass", "")  # an older pass
    old = stored().get("status")
    (agent / "mode").write_text("sleep", encoding="utf-8")
    (agent / "ran").unlink()
    killed = c.start("killed", argv, *opts)
    began = until((agent / "ran").exists)
    killed.kill()
    killed.wait(10)
    got = stored()
    check("a recorded run killed over an old pass leaves no pass",
          old == "pass" and began and got.get("status") != "pass", (old, began, got))

    code, out = run("pass", command=absent,
                    options=("--record", "absent", "--digest", dc_verify.digest_for(absent, ".")))
    got = dc_verify.load_records(agent).get("absent", {})
    check("a check that never started is recorded as not run",
          code == 2 and got.get("status") == "not-run" and got.get("tree") is None
          and "recorded absent: not-run" in out, (code, out, got))

    for name in ("content_fingerprint", "tree_fingerprint"):
        record = object.__new__(dc_run._Record)
        record.__dict__.update(verify=dc_verify, id="custom", digest=digest, final=False, root=root, agent=agent)
        real = getattr(dc_verify, name)
        with contextlib.redirect_stdout(io.StringIO()):
            record.start()
            setattr(dc_verify, name, lambda *_: None)
            try:
                record.save(dc_run.Result("FAIL", 1, 0.0, 0.0, None, "boom"))
            finally:
                setattr(dc_verify, name, real)
        got = stored()
        check(f"a fail saved while git gives no {name} is marked unknown",
              got.get("status") == "fail" and got.get("unknown") is True, got)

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
          ["tsc", "--noEmit", "--watch"], ["tsc", "--noEmit", "-b"],
          ["tsc", "--noEmit", "--build"], ["ruff", "check", "--unsafe-fixes"], ["eslint", "--fix"], ["gofmt", "-l", "-w", "."],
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
    other = c.dir / "other"
    other.mkdir()
    (other / "t_a.py").write_text("", encoding="utf-8")
    check("a slow last run makes it full, for this folder only",
          not dc_run.is_quick(argv, str(f)) and dc_run.is_quick(["ruff", "check", "."], str(f))
          and dc_run.is_quick(argv, str(other)))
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

    c = Case("locked-exit")
    folder = c.queue / "queue"
    folder.mkdir()
    real, dc_run.GATE_SECONDS = dc_run.GATE_SECONDS, 0.2
    error = None
    try:
        held = dc_run._ticket(folder, {"session": "", "folder": str(c.folder), "argv": ["x"]})
        held.__enter__()
        with dc_run._gate(folder):
            try:
                held.__exit__(None, None, None)
            except OSError as exc:
                error = exc
            left = tickets(c)
    finally:
        dc_run.GATE_SECONDS = real
    check("a queue still locked when a run ends costs no result and leaves no ticket",
          error is None and not left, (error, left))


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
        end = time.time() + 2  # a command that was never suspended has this long to leave its mark
        while not mark_file.exists() and time.time() < end:
            time.sleep(0.05)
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


def batch_paths():
    if os.name != "nt":
        return
    c = Case("batch-paths")
    # each run of the file writes its arguments down, so a pass shows that it ran and what it got
    text = b'@echo off\r\n>"%~dp0got.txt" echo [%1][%2][%3]\r\n'
    given = ["plain", "a b", "(c)"]
    want = '[plain]["a b"][(c)]'

    def ran(folder, argv, **extra):
        mark_file = folder / "got.txt"
        mark_file.unlink(missing_ok=True)
        code, out = c.run([*argv, *given], **extra)
        got = mark_file.read_text(errors="replace").strip() if mark_file.exists() else None
        return code == 0 and got == want, (code, got, out)

    for name in ("R&D", "R&D sp", "a^b", "x(1)", "a(b)&c", "Pro Files", "hi!"):
        folder = c.dir / name
        folder.mkdir()
        (folder / "dcshim.cmd").write_bytes(text)
        (folder / "dcbat.bat").write_bytes(text)
        c.folder = folder  # the command's folder: typed names stay plain, the full path does not
        check(f"a batch file in a folder named {name!r} runs, named with its folder",
              *ran(folder, ["./dcshim.cmd"]))
        check(f"a batch file in a folder named {name!r} runs, found through PATH and PATHEXT",
              *ran(folder, ["dcbat"], PATH=str(folder) + os.pathsep + os.environ["PATH"]))
    folder = c.dir / "100%OS%"
    folder.mkdir()
    (folder / "dcshim.cmd").write_bytes(text)
    c.folder = folder
    code, out = c.run(["./dcshim.cmd"])
    check("a batch file whose path holds % is refused and does not run",
          code == 4 and "path holds '%'" in out and last(out).startswith("DCRUN: exit 4,")
          and not (folder / "got.txt").exists(), (code, out))


def folder_suffix():
    if os.name != "nt":
        return
    c = Case("folder-suffix")
    folder = c.folder / "a;b"  # one folder, though PATH would split it
    folder.mkdir()
    (folder / "dcshim.cmd").write_bytes(b"@echo off\r\n")
    real = shutil.which
    # shutil.which before Python 3.12: a name with a folder is tested as it is, with no suffix
    shutil.which = lambda name, *a, **k: name if os.path.isfile(name) else None
    try:
        got = dc_run._resolve(["./dcshim", "x"], str(folder), dict(os.environ))
    finally:
        shutil.which = real
    check("a program named with a folder gets its suffix without help from shutil.which",
          got is not None and os.path.normcase(got[0]) == os.path.normcase(str(folder / "dcshim.cmd"))
          and got[1:] == ["x"], got)


def usage_errors():
    c = Case("usage-errors")
    job = [sys.executable, "-c", "pass"]
    for label, words in (("no -- before the command", ["run", "--timeout", "600", "pytest", "tests"]),
                         ("no command", ["run", "--"]),
                         ("a bad option value", ["run", "--timeout", "soon", "--", *job])):
        got = subprocess.run([sys.executable, "-B", str(RUN), *words], capture_output=True, text=True,
                             timeout=20, cwd=str(c.folder), env=c.env())
        check(f"a run with {label} still ends with the DCRUN exit line",
              got.returncode == 2 and last(got.stdout).startswith("DCRUN: exit 2,") and "usage:" in got.stderr,
              (got.returncode, got.stdout, got.stderr))
    got = subprocess.run([sys.executable, "-B", str(RUN), "run", "--help"], capture_output=True, text=True,
                         timeout=20, cwd=str(c.folder), env=c.env())
    check("run --help prints no exit line", got.returncode == 0 and "DCRUN:" not in got.stdout, got.stdout)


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
    for part in (records, quick, quick_while_held, basics, settings, turns, queue_order, younger_parent, nested, two_places, killed_holder, unopened, imitated_watchdog, never_a_turn, memory, way_back, waiting,
                 replaced, reused_id, cleanup, counting, two_in_one,
                 session_between, venv_caller, grandparent, zombie, program_start, tier_overlap, older_pass, order_table, replaced_table, overlapping, no_folder, locked_queue, no_command, not_resumed, capped_output,
                 batch_paths, folder_suffix, usage_errors):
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
