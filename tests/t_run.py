"""The run command: queue, places, wait and the way back setting. Each case has its own queue folder."""
import home_guard  # noqa: F401  first, before anything can look up the home folder
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
RUN = SCRIPTS / "dc_run.py"
sys.path.insert(0, str(SCRIPTS))
import dc_run  # noqa: E402

fails = []
tmp = Path(tempfile.mkdtemp(prefix="dcruntest-")).resolve()
started = []  # every dc_run this suite starts
releases = []  # touched at the end, so no job waits on
for name in ("DC_SLOT", "DC_QUEUE_DIR", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID"):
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


LAST = re.compile(r"^DCRUN: exit (\d), waited [\d.]+s, ran [\d.]+s, processes .+$")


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
    for label, text in (("broken", "{"), ("not an object", "[1]"), ("missing", None),
                        ("bad values", '{"places": true, "floor_gb": -1, "classic": "yes"}')):
        path = c.queue / "run.json"
        path.unlink(missing_ok=True)
        if text is not None:
            path.write_text(text, encoding="utf-8")
        code, out = c.run([sys.executable, "-c", "pass"], "--max-wait", "1")
        check(f"run.json {label}: the defaults, and it says so",
              dc_run.settings() == defaults and "default" in out, (dc_run.settings(), code, out))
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


try:
    for part in (basics, settings, turns, two_places, killed_holder, never_a_turn, memory, way_back, waiting,
                 replaced):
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
    time.sleep(0.3)
    shutil.rmtree(tmp, ignore_errors=True)

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
