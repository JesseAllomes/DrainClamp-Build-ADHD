"""dc_selftest.py checks: every fixture family exists, and gaps are declared.

A fixture that quietly fails to materialise turns a real assertion into a
vacuous one, so the manifest has to say what was skipped and why.
"""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "drainclamp-build-adhd" / "scripts"
os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DC_QUEUE_DIR"] = tempfile.mkdtemp(prefix="dcqueue-")  # never the real queue
os.environ.pop("DC_SLOT", None)  # or a run under this suite counts as already queued
sys.path.insert(0, str(SCRIPTS))
import dc_map  # noqa: E402
import dc_run  # noqa: E402
import dc_testrepo  # noqa: E402
import dc_selftest  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


dest = Path(tempfile.mkdtemp(prefix="dcselftest-")) / "fixtures"
manifest = dc_selftest.materialise(dest)

EXPECTED = {
    "py_pkg/core.py", "py_pkg/duplicate_a.py", "py_pkg/duplicate_b.py",
    "py_pkg/malformed.py", "py_pkg/crlf_module.py",
    "py_pkg/deep/deeper/deepest/buried.py", "js_pkg/app.js",
    "unsupported/legacy.rb", "spaced dir/module with spaces.py",
    "state/roadmap_empty.md", "repo_calc/src/calc.py",
    "repo_calc/notes_untracked.py",
}
missing = sorted(rel for rel in EXPECTED if not (dest / rel).is_file())
check("every fixture family is on disk", not missing, ", ".join(missing))
check("the manifest is written", (dest / dc_selftest.MANIFEST_NAME).is_file())

unicode_files = [p for p in (dest / "py_pkg").iterdir() if "naïve" in p.name]
check("the Unicode filename exists or is declared SKIPPED",
      bool(unicode_files) or manifest["families"]["unicode filename"] == "SKIPPED",
      manifest["families"]["unicode filename"])

crlf = (dest / "py_pkg" / "crlf_module.py").read_bytes()
check("the CRLF fixture really has CRLF endings", b"\r\n" in crlf)
check("the CRLF fixture does not duplicate core.py symbols",
      b"orphan_helper" not in crlf)

link = dest / "links" / "linked_pkg"
declared_skip = any("directory link" in note for note in manifest["notes"])
check("the directory link exists or is declared SKIPPED",
      dc_map.is_link(link) or declared_skip,
      manifest["families"]["directory link"])

status = subprocess.run(["git", "status", "--porcelain"], cwd=str(dest / "repo_calc"),
                        capture_output=True, text=True)
check("the git fixture leaves exactly one untracked file",
      [ln.split()[-1] for ln in status.stdout.splitlines()] == ["notes_untracked.py"],
      status.stdout.replace("\n", " | ").strip())

head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(dest / "repo_calc"),
                      capture_output=True, text=True)
check("the git fixture has a HEAD to compare against",
      head.returncode == 0 and len(head.stdout.strip()) >= 7,
      head.stdout.strip()[:12])

status2 = dc_selftest.materialise(dest)
check("materialising twice is deterministic",
      status2["families"] == manifest["families"],
      f"{len(status2['families'])} families both runs")

# The index must see the fixtures as the suites assume: two `handle` symbols,
# one malformed file, one unsupported extension.
records = dc_map.refresh(dest)
handles = [rel for rel, (_key, status, symbols) in records.items()
           if any(name == "handle" for name, _s, _e in symbols)]
check("the duplicate-symbol fixture really is ambiguous", len(handles) == 2,
      ", ".join(sorted(handles)))
check("the malformed fixture is PARSE-FAILED",
      records.get("py_pkg/malformed.py", [None, None])[1] == dc_map.PARSE_FAILED,
      str(records.get("py_pkg/malformed.py", ["", "?"])[1]))
check("the unsupported fixture is UNSUPPORTED",
      records.get("unsupported/legacy.rb", [None, None])[1] == dc_map.UNSUPPORTED,
      str(records.get("unsupported/legacy.rb", ["", "?"])[1]))

out = subprocess.run(
    [sys.executable, "-B", str(SCRIPTS / "dc_selftest.py"), "--materialise",
     "--dest", str(dest)], capture_output=True, text=True)
check("the CLI reports what it wrote", out.returncode == 0 and "FIXTURES:" in out.stdout,
      out.stdout.strip().splitlines()[0] if out.stdout else out.stderr.strip())
check("anything skipped is printed, not swallowed",
      (not manifest["notes"]) or "SKIPPED" in out.stdout,
      "; ".join(manifest["notes"]) or "nothing skipped on this host")

print()
# Destination ownership is checked before either cleanup or overwriting.
from _dcio import DcError
from unittest.mock import MagicMock, patch
unowned = Path(tempfile.mkdtemp(prefix='dc-unowned-'))
(unowned / '.git').mkdir()
(unowned / 'sentinel').write_bytes(b'preserve exactly')
for clean in (True, False):
    (unowned / '.git').mkdir(exist_ok=True)
    (unowned / 'sentinel').write_bytes(b'preserve exactly')
    try:
        dc_selftest.materialise(unowned, clean=clean)
        refused_owned = False
    except DcError:
        refused_owned = True
    check('unowned destination refuses clean=' + str(clean), refused_owned
          and (unowned / 'sentinel').exists()
          and (unowned / 'sentinel').read_bytes() == b'preserve exactly'
          and (unowned / '.git').is_dir() and not (unowned / 'py_pkg').exists())
(unowned / '.git').mkdir(exist_ok=True)
(unowned / 'sentinel').write_bytes(b'preserve exactly')
cli_refused = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'dc_selftest.py'),
                             '--materialise', '--dest', str(unowned)],
                            capture_output=True, text=True)
check('CLI refuses unowned destination', cli_refused.returncode != 0
      and (unowned / 'sentinel').exists()
      and (unowned / 'sentinel').read_bytes() == b'preserve exactly')
(unowned / 'sentinel').write_bytes(b'preserve exactly')
(unowned / 'MANIFEST.txt').write_text('# wrong owner\n', encoding='utf-8')
try:
    dc_selftest.materialise(unowned)
    wrong_owner = False
except DcError:
    wrong_owner = True
check('mismatched fixture marker refuses', wrong_owner and (unowned / 'sentinel').exists())
empty_dest = Path(tempfile.mkdtemp(prefix='dc-empty-'))
check('empty fixture destination works', bool(dc_selftest.materialise(empty_dest)))
owned_manifest_before = (empty_dest / 'MANIFEST.txt').read_bytes()
dc_selftest.materialise(empty_dest)
check('owned manifest rematerialises deterministically',
      (empty_dest / 'MANIFEST.txt').read_bytes() == owned_manifest_before)
with patch.object(dc_selftest.shutil, 'rmtree', side_effect=AssertionError('root cleanup attempted')):
    try:
        dc_selftest.materialise(Path(empty_dest.anchor))
        root_refused = False
    except DcError:
        root_refused = True
    except AssertionError:
        root_refused = False
check('root fixture destination refuses', root_refused)
link_parent = Path(tempfile.mkdtemp(prefix='dc-linkguard-'))
marker_source = link_parent / 'marker-source'
marker_source.write_text('# drainclamp-build fixtures; schema=1\n', encoding='utf-8')
for kind in ('destination', 'marker'):
    target = link_parent / ('target-' + kind)
    target.mkdir()
    (target / 'sentinel').write_bytes(b'keep')
    linked = link_parent / ('linked-' + kind)
    try:
        if kind == 'destination':
            os.symlink(target, linked, target_is_directory=True)
            candidate = linked
        else:
            os.symlink(marker_source, target / 'MANIFEST.txt')
            candidate = target
    except (OSError, NotImplementedError):
        check('linked fixture ' + kind + ' refuses', True, 'SKIPPED: host cannot create link')
        continue
    try:
        dc_selftest.materialise(candidate)
        link_refused = False
    except DcError:
        link_refused = True
    except OSError:
        link_refused = False
    check('linked fixture ' + kind + ' refuses', link_refused
          and (target / 'sentinel').exists()
          and (target / 'sentinel').read_bytes() == b'keep')

# Owned Windows Git objects may be read-only; cleanup retries only unlink.
import stat
readonly_dest = Path(tempfile.mkdtemp(prefix='dc-readonly-'))
(readonly_dest / 'MANIFEST.txt').write_text('# drainclamp-build fixtures; schema=1\n', encoding='utf-8')
readonly_file = readonly_dest / 'owned-object'
readonly_file.write_bytes(b'owned object')
readonly_file.chmod(stat.S_IREAD)
readonly_manifest = dc_selftest.materialise(readonly_dest)
check('owned read-only file can be rematerialised', bool(readonly_manifest)
      and not readonly_file.exists())

retry_dest = Path(tempfile.mkdtemp(prefix='dc-retry-'))
(retry_dest / 'MANIFEST.txt').write_text('# drainclamp-build fixtures; schema=1\n', encoding='utf-8')
retry_file = retry_dest / 'object'
retry_file.write_bytes(b'owned')
retry_file.chmod(stat.S_IREAD)
permission_failure = PermissionError('owned file is read-only')
def simulate_readonly_cleanup(path, **kwargs):
    callback = kwargs.get('onerror')
    if callback is None:
        raise permission_failure
    callback(os.unlink, str(retry_file), (PermissionError, permission_failure, None))
with patch.object(dc_selftest.shutil, 'rmtree', side_effect=simulate_readonly_cleanup):
    try:
        dc_selftest.materialise(retry_dest)
        retry_ok = not retry_file.exists()
    except PermissionError:
        retry_ok = False
check('owned regular file PermissionError is chmodded and retried', retry_ok)

cleanup_dest = Path(tempfile.mkdtemp(prefix='dc-cleanup-error-'))
(cleanup_dest / 'MANIFEST.txt').write_text('# drainclamp-build fixtures; schema=1\n', encoding='utf-8')
cleanup_file = cleanup_dest / 'keep'
cleanup_file.write_bytes(b'keep')
cleanup_failure = OSError('unrelated cleanup failure')
def simulate_cleanup_failure(path, **kwargs):
    callback = kwargs.get('onerror')
    if callback is None:
        raise cleanup_failure
    callback(os.unlink, str(cleanup_file), (OSError, cleanup_failure, None))
with patch.object(dc_selftest.shutil, 'rmtree', side_effect=simulate_cleanup_failure), \
        patch.object(dc_selftest.os, 'chmod') as chmod:
    try:
        dc_selftest.materialise(cleanup_dest)
        propagated = False
    except OSError as exc:
        propagated = exc is cleanup_failure
check('non-permission cleanup errors propagate without chmod',
      propagated and not chmod.called and cleanup_file.read_bytes() == b'keep')

# Side by side, proved with stub suites: the real tests/ folder is never run here.
import _thread
import contextlib
import io
import json
import threading
import time

# Waits are on marker files, not the clock: this suite runs under load too.
STUB_HEAD = """import json, os, subprocess, sys, time
from pathlib import Path
out = Path(os.environ["STUB_OUT"])
name = Path(__file__).stem
def up(mark):
    (out / mark).write_text("x")
def wait_for(mark):
    end = time.time() + 20
    while not (out / mark).exists():
        if time.time() > end:
            sys.exit(1)
        time.sleep(0.05)
up(name + ".up")
"""


def stubs(**bodies):
    """A throwaway checkout of stub suites. Returns (tests, run root, marker dir)."""
    base = Path(tempfile.mkdtemp(prefix="dcstub-"))
    tests, root, out = base / "tests", base / "run", base / "out"
    for folder in (tests, root, out):
        folder.mkdir()
    for name, body in bodies.items():
        (tests / f"{name}.py").write_text(STUB_HEAD + body, encoding="utf-8")
    os.environ["STUB_OUT"] = str(out)
    return tests, root, out


def suites(tests, root, jobs, only=None):
    try:
        return dc_selftest.run_suites(tests, root, only, jobs)
    except TypeError as exc:  # no jobs argument at all
        return [(str(exc), 1, "")], 1


def flat(text):
    return text.strip().replace("\n", " | ")


def cli(tests, *argv):
    """main() over the stubs. Returns (exit code, stdout, stderr)."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with patch.object(dc_selftest, "suite_dir", return_value=tests), \
            patch.dict(os.environ, {"DC_SELFTEST_CHILD": "1"}), \
            patch.object(sys, "argv", ["dc_selftest.py", *argv]), \
            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = dc_selftest.main()
        except SystemExit as exc:
            code = exc.code
        except DcError as exc:
            code = exc.code
            print(exc, file=sys.stderr)
    return code, stdout.getvalue(), stderr.getvalue()


SEEN = """json.dump([os.environ["DRAINCLAMP_HOME"], os.environ["DC_FIXTURES"],
           os.path.isdir(os.environ["DRAINCLAMP_HOME"]),
           os.path.isfile(os.path.join(os.environ["DC_FIXTURES"], "MANIFEST.txt"))],
          open(out / (name + ".json"), "w"))
"""
tests, root, out = stubs(t_a=SEEN + 'wait_for("t_b.up")\n', t_b=SEEN + 'wait_for("t_a.up")\n')
results, failed = suites(tests, root, 2)
check("two suites run at once", failed == 0 and len(results) == 2, str(results))
seen = [json.loads(p.read_text()) for p in sorted(out.glob("*.json"))]
for index, label in ((0, "registry home"), (1, "fixtures folder")):
    paths = [Path(item[index]).resolve() for item in seen]
    check(f"each suite has its own {label} inside the run folder",
          len(set(paths)) == 2 and all(root.resolve() in p.parents for p in paths),
          str(paths))
check("each home exists and each fixtures folder is materialised",
      len(seen) == 2 and all(item[2] and item[3] for item in seen))

# t_a finishes last and t_b fails: the report must not follow finishing order.
tests, root, out = stubs(t_a='wait_for("b.done")\nwait_for("c.done")\n',
                         t_b='up("b.done")\nprint("FAILURES: [1]")\nsys.exit(1)\n',
                         t_c='up("c.done")\n')
code, text, _err = cli(tests, "--jobs", "3")
lines = [ln.split()[:2] for ln in text.splitlines()[:3]]
check("results print in name order",
      lines == [["PASS", "t_a"], ["FAIL", "t_b"], ["PASS", "t_c"]], flat(text))
check("the RESULT line is unchanged and a failure still fails the run",
      code == dc_selftest._dcio.EXIT_CHECK_FAILED and "RESULT: FAIL (2/3 suites)" in text,
      f"rc={code}")
code, text, _err = cli(tests, "--only", "t_c", "--jobs", "3")
check("--only still picks suites",
      code == 0 and "RESULT: PASS (1/1 suites)" in text and "t_a" not in text,
      flat(text))

# Git's objects are read-only, which on Windows stops a plain rmtree halfway.
tests, root, out = stubs(t_a="pass\n")
mine = root / "tmp"
mine.mkdir()
with patch.object(tempfile, "tempdir", str(mine)):
    code, text, _err = cli(tests)
    check("a run leaves no fixtures behind", code == 0 and not list(mine.iterdir()), flat(text))
    code, text, _err = cli(tests, "--only", "nothing")
    check("nor does a run that matched no suite",
          code == dc_selftest._dcio.EXIT_NO_CHECKS and not list(mine.iterdir()), flat(text))
    code, text, _err = cli(tests, "--keep")
    check("--keep keeps them", code == 0 and len(list(mine.iterdir())) == 1, flat(text))

# t_z is the largest file, so it takes one of the two first slots.
tests, root, out = stubs(t_a='wait_for("t_z.up")\n', t_b="",
                         t_z='sys.exit(1 if (out / "t_b.up").exists() else 0)\n'
                             + "#" * 4000 + "\n")
results, failed = suites(tests, root, 2)
check("the largest suite starts first",
      failed == 0 and [r[0] for r in results] == ["t_a", "t_b", "t_z"], str(results))

ALONE = """os.close(os.open(out / "busy", os.O_CREAT | os.O_EXCL))
time.sleep(0.5)
os.remove(out / "busy")
"""
tests, root, out = stubs(t_a=ALONE, t_b=ALONE, t_c=ALONE)
results, failed = suites(tests, root, 1)
check("--jobs 1 is a serial run", failed == 0 and len(results) == 3, str(results))

tests, root, out = stubs(t_a="")
for value in ("0", "9"):
    code, _text, err = cli(tests, "--jobs", value)
    check(f"--jobs {value} is refused", code != 0 and "invalid choice" in err,
          flat(err)[-120:])
check("a refused run starts no suite", not list(out.iterdir()))
for cpus, want in ((2, 2), (64, 8), (None, 1)):
    with patch.object(dc_selftest.os, "cpu_count", return_value=cpus), \
            patch.object(dc_selftest, "run_suites", return_value=([], 0)) as ran:
        cli(tests)
    got = ran.call_args.args[3] if ran.call_args and len(ran.call_args.args) > 3 else None
    check(f"--jobs defaults to {want} with {cpus} CPUs", got == want, str(got))

# A suite past the limit fails by name, its tree is stopped, and the others still finish.
STUCK = """kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
(out / "kid.pid").write_text(str(kid.pid))
kid.wait()
"""
tests, root, out = stubs(t_a=STUCK, t_b="")
kid = 0
try:
    with patch.object(dc_selftest, "SUITE_TIMEOUT", 5, create=True):
        started = time.monotonic()
        code, text, _err = cli(tests, "--jobs", "2")
        took = time.monotonic() - started
    kid = int((out / "kid.pid").read_text())
    check("a stuck suite fails by name as timed out",
          re.search(r"^FAIL  t_a  timed out", text, re.M) is not None and took < 25,
          f"{took:.1f}s {flat(text)}")
    check("the other suites still finish and the run fails",
          code == dc_selftest._dcio.EXIT_CHECK_FAILED and "PASS  t_b" in text
          and "RESULT: FAIL (1/2 suites)" in text, f"rc={code} {flat(text)}")
    for _ in range(50):
        if not dc_selftest._dcio._process_alive(kid):
            break
        time.sleep(0.1)
    check("the stuck suite's own child is gone", not dc_selftest._dcio._process_alive(kid), str(kid))
finally:
    if kid and dc_selftest._dcio._process_alive(kid):
        os.kill(kid, signal.SIGTERM)

# A stopped run. Each long stub and its grandchild write a heartbeat; a process
# still alive keeps growing its file. Both expire by themselves if left behind.
BEAT = """import sys, time
end = time.time() + 30
while time.time() < end:
    with open(sys.argv[1], "a") as f:
        f.write(".")
    time.sleep(0.1)
"""
LONG = f"""subprocess.Popen([sys.executable, "-c", {BEAT!r}, str(out / (name + ".child"))])
sys.argv = ["", str(out / (name + ".self"))]
exec({BEAT!r})
""" + "#" * 4000 + "\n"
BEATS = ["t_a.child", "t_a.self", "t_b.child", "t_b.self"]


def wait_beats(out):
    end = time.time() + 25
    while time.time() < end and not all((out / b).exists() for b in BEATS):
        time.sleep(0.05)
    return all((out / b).exists() for b in BEATS)


def still_beating(out):
    def sizes():
        return {b: (out / b).stat().st_size for b in BEATS if (out / b).exists()}
    time.sleep(0.5)
    before = sizes()
    time.sleep(1.5)
    return [b for b, size in sizes().items() if size != before.get(b)]


tests, root, out = stubs(t_a=LONG, t_b=LONG, t_c="")
armed = threading.Event()
armed.set()


def press_ctrl_c():
    if wait_beats(out) and armed.is_set():
        _thread.interrupt_main()


presser = threading.Thread(target=press_ctrl_c, daemon=True)
interrupted = False
try:
    presser.start()
    dc_selftest.run_suites(tests, root, None, 2)
    armed.clear()
except KeyboardInterrupt:
    interrupted = True
except TypeError:
    armed.clear()
check("Ctrl-C comes out of the run", interrupted)
left = still_beating(out)
check("Ctrl-C leaves no child process", interrupted and not left, ", ".join(left))
check("Ctrl-C starts no queued suite", interrupted and not (out / "t_c.up").exists())


if os.name == "nt":
    kernel = MagicMock()
    kernel.CreateJobObjectW.return_value = 0
    said = ""
    with patch("ctypes.WinDLL", return_value=kernel):
        try:
            dc_selftest.child_job()
        except DcError as exc:
            said = str(exc)
    check("no job object is an error, not a run without clean-up", "cannot create a job object" in said, said)

# A time limit kills the run outright, so none of its own clean-up happens.
if os.name == "nt":
    tests, root, out = stubs(t_a=LONG, t_b=LONG)
    driver = subprocess.Popen(
        [sys.executable, "-B", "-c",
         "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
         "import dc_selftest; "
         "dc_selftest.run_suites(Path(sys.argv[2]), Path(sys.argv[3]), None, 2)",
         str(SCRIPTS), str(tests), str(root)])
    started = wait_beats(out)
    driver.kill()
    driver.wait(timeout=10)
    left = still_beating(out)
    check("a killed run leaves no child process", started and not left, ", ".join(left))
else:
    check("a killed run leaves no child process", True, "SKIPPED: Windows job object only")

# The run command: a whole stub checkout with the real scripts, so a child runs the stubs only.
import shutil


def checkout(**bodies):
    """A committed checkout of stub suites on main. Markers and the queue lie outside it."""
    base = Path(tempfile.mkdtemp(prefix="dcrepo-"))
    repo, out, queue = base / "repo", base / "out", base / "queue-dir"
    out.mkdir()
    queue.mkdir()
    files = {f"skills/drainclamp-build-adhd/scripts/{p.name}": p.read_text(encoding="utf-8")
             for p in SCRIPTS.glob("*.py")}
    files[".claude-plugin/plugin.json"] = '{"version": "1.0.0"}\n'
    files.update({f"tests/{name}.py": STUB_HEAD + 'open(out / (name + ".runs"), "a").write("x")\n'
                  + 'if (out / ("fail-" + name)).exists():\n    sys.exit(1)\n' + body
                  for name, body in bodies.items()})
    dc_testrepo.copy(repo, files=files)
    for words in (["add", "-A"], ["commit", "-qm", "stubs"]):
        subprocess.run(["git", "-C", str(repo), *words], check=True, capture_output=True)
    (queue / "run.json").write_text('{"floor_gb": 0}', encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if k not in ("DC_SLOT", "DC_SELFTEST_CHILD", "PYTHONPATH")}
    env.update(DC_QUEUE_DIR=str(queue), STUB_OUT=str(out))
    return repo, out, queue, env


def selftest(repo, env, *argv):
    done = subprocess.run(
        [sys.executable, "-B", str(repo / "skills/drainclamp-build-adhd/scripts/dc_selftest.py"), *argv],
        env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    return done.returncode, done.stdout + done.stderr


def runs(out, name="t_a"):
    mark = out / f"{name}.runs"
    return len(mark.read_text()) if mark.exists() else 0


repo, out, queue, env = checkout(t_a="", t_b="", t_c="")
code, text = selftest(repo, env)
check("a full run passes and reports the process count",
      code == 0 and "RESULT: PASS (3/3 suites)" in text and "DCRUN: exit 0," in text
      and re.search(r"processes(:)? ", text) is not None,
      f"rc={code} {flat(text)}")
check("the slowest suites are listed", "SLOWEST:" in text, flat(text))
code, text = selftest(repo, env)
check("a second identical run reuses the pass and says so",
      code == 0 and "reused" in text and "DCRUN: exit 0," in text and runs(out) == 1,
      f"rc={code} runs={runs(out)} {flat(text)}")
code, text = selftest(repo, env, "--final")
check("--final runs again", code == 0 and "reused" not in text and runs(out) == 2,
      f"rc={code} runs={runs(out)} {flat(text)}")
code, text = selftest(repo, {**env, "DC_SLOT": "elsewhere"})
check("a run inside another queued run never reuses", code == 0 and "reused" not in text,
      f"rc={code} {flat(text)}")
plugin = repo / ".claude-plugin" / "plugin.json"
plugin.write_text('{"version": "1.0.1"}\n', encoding="utf-8")
before = runs(out)
codes = [selftest(repo, env)[0] for _ in range(2)]
check("a changed plugin.json turns reuse off", codes == [0, 0] and runs(out) == before + 2,
      f"{codes} runs={runs(out) - before}")
plugin.write_bytes(b'{"version": "1.0.0"}\n')  # the committed bytes, with no CRLF
selftest(repo, env)  # the rewritten file has a new time, so this one runs
before = runs(out)
code, text = selftest(repo, env)
check("a restored plugin.json turns reuse on again",
      code == 0 and "reused" in text and runs(out) == before, f"rc={code} {flat(text)}")

(out / "fail-t_b").write_text("x")
code, text = selftest(repo, env, "--final")
check("a failing suite exits 2", code == 2 and "FAIL  t_b" in text, f"rc={code} {flat(text)}")
before = runs(out)
code, text = selftest(repo, env)
check("a failure ends the earlier pass", "reused" not in text and runs(out) == before + 1,
      f"rc={code} {flat(text)}")
before = [runs(out, n) for n in ("t_a", "t_b", "t_c")]
code, text = selftest(repo, env, "--fix", "--jobs", "1")
after = [runs(out, n) for n in ("t_a", "t_b", "t_c")]
check("--fix runs the last failure first and stops there",
      [b - a for a, b in zip(before, after)] == [0, 1, 0], f"{before} {after} {flat(text)}")
check("--fix never passes with suites not run",
      code == 2 and "NOT RUN  t_a" in text and "NOT RUN  t_c" in text
      and "RESULT: FAIL (0/3 suites, 2 NOT RUN)" in text and "RESULT: PASS" not in text,
      f"rc={code} {flat(text)}")
(out / "fail-t_b").unlink()
code, text = selftest(repo, env, "--fix", "--jobs", "1")
fixed = runs(out)
code2, text2 = selftest(repo, env)
check("--fix saves no pass", code == 0 and code2 == 0 and "reused" not in text2 and runs(out) == fixed + 1,
      f"rc={code},{code2} {flat(text2)}")

# a failure in classic mode ends the pass saved before it
code, text = selftest(repo, env)
check("a pass is there to reuse before classic is switched on", code == 0 and "reused" in text,
      f"rc={code} {flat(text)}")
(queue / "run.json").write_text('{"classic": true}', encoding="utf-8")
(out / "fail-t_b").write_text("x")
code, text = selftest(repo, env)
check("a classic run fails as before", code == 2 and "FAIL  t_b" in text and "DCRUN" not in text,
      f"rc={code} {flat(text)}")
(out / "fail-t_b").unlink()
(queue / "run.json").write_text('{"floor_gb": 0}', encoding="utf-8")
before = runs(out)
code, text = selftest(repo, env)
check("a classic failure ends the earlier pass",
      code == 0 and "reused" not in text and runs(out) == before + 1, f"rc={code} {flat(text)}")

# Never got its turn: this process holds the only place, so nothing is started.
repo, out, queue, env = checkout(t_a="")
(queue / "queue").mkdir()
with patch.dict(os.environ, {"DC_QUEUE_DIR": str(queue), "STUB_OUT": str(out)}), \
        dc_run._ticket(queue / "queue", {"project": "holder", "folder": "x", "argv": [], "session": ""}), \
        patch.object(dc_selftest, "suite_dir", return_value=repo / "tests"), \
        patch.object(dc_selftest, "MAX_WAIT", 1, create=True), \
        patch.object(sys, "argv", ["dc_selftest.py"]):
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stdout):
        try:
            code = dc_selftest.main()
        except SystemExit as exc:
            code = exc.code
text = stdout.getvalue()
check("a selftest that never got its turn exits 6 and is no pass",
      code == 6 and "NOT RUN" in text and "DCRUN: exit 6," in text
      and "RESULT: PASS" not in text and runs(out) == 0, f"rc={code} {flat(text)}")

# The place is free again and no pass is stored yet: a passing part must not store one.
code, text = selftest(repo, env, "--only", "t_a")
code2, text2 = selftest(repo, env)
check("--only never saves a full pass",
      code == 0 and code2 == 0 and "reused" not in text2 and runs(out) == 2,
      f"rc={code},{code2} runs={runs(out)} {flat(text2)}")

# classic: no queue and no reuse, even where the queue folder cannot be made.
repo, out, queue, env = checkout(t_a="")
(queue / "queue").write_text("not a folder")
code, text = selftest(repo, env)
check("without classic an unusable queue is NOT RUN", code == 6 and runs(out) == 0,
      f"rc={code} {flat(text)}")
(queue / "run.json").write_text('{"classic": true}', encoding="utf-8")
held = sorted(p.name for p in queue.rglob("*"))
# The second carries the queued child's marker: classic is still read first.
got = [selftest(repo, env), selftest(repo, {**env, "DC_SELFTEST_CHILD": "1"})]
now = sorted(p.name for p in queue.rglob("*"))
check("classic writes nothing beside the queue", now == held, f"{held} -> {now}")
check("classic runs every time with an unusable queue",
      [c for c, _t in got] == [0, 0] and runs(out) == 2
      and not any("reused" in t or "DCRUN" in t for _c, t in got),
      f"runs={runs(out)} {flat(got[-1][1])}")

# An interrupted run: the queued child and every suite go with it.
repo, out, queue, env = checkout(t_a=LONG, t_b=LONG)
log = open(out / "log", "wb")
driver = subprocess.Popen(
    [sys.executable, "-B", str(repo / "skills/drainclamp-build-adhd/scripts/dc_selftest.py"), "--jobs", "2"],
    env=env, stdout=log, stderr=subprocess.STDOUT)
try:
    started = wait_beats(out)
finally:
    driver.kill()
    driver.wait(timeout=10)
    log.close()
left = still_beating(out)
check("an interrupted queued run leaves no child process", started and not left,
      ", ".join(left) or (out / "log").read_text(errors="replace")[-200:])


# Suites get a queue folder of their own, so none of them writes to the caller's.
repo, out, queue, env = checkout(t_a='(out / "queue-seen").write_text(os.environ.get("DC_QUEUE_DIR", ""))\n')
for mode, config in (("queued", '{"floor_gb": 0}'), ("classic", '{"classic": true}')):
    (queue / "run.json").write_text(config, encoding="utf-8")
    code, text = selftest(repo, env)
    seen = (out / "queue-seen").read_text() if (out / "queue-seen").exists() else ""
    check(f"a {mode} run gives a suite a throw-away queue folder",
          code == 0 and bool(seen) and Path(seen).resolve() != queue.resolve() and not Path(seen).exists(),
          f"rc={code} seen={Path(seen).name if seen else '(none)'}")
    (out / "queue-seen").unlink(missing_ok=True)


# A part run skips the queue, so its fail can be saved while a full run is under way.
def full_run(fail_during):
    """run_queued around a run that passes; is there a pass to reuse after it?"""
    def execute(*_args, **_kwargs):
        if fail_during:
            dc_selftest.dc_reuse.save(same, same, passed=False)
        return SimpleNamespace(status=dc_run.PASS, code=0, output="RESULT: PASS (1/1 suites)",
                               waited=0.0, ran=0.0, processes=1)

    with patch.object(dc_run, "execute", execute), contextlib.redirect_stdout(io.StringIO()), \
            patch.object(dc_selftest, "full_run_key", lambda _root: ({}, lambda: same)):
        code = dc_selftest.run_queued(ROOT / "tests", SimpleNamespace(only=None, fix=False, keep=False, final=True))
    return code, bool(dc_selftest.dc_reuse.lookup(same))


same = "a" * 64
with patch.dict(os.environ, {"DC_QUEUE_DIR": tempfile.mkdtemp(prefix="dcseen-")}):
    got = [full_run(True), full_run(False)]
check("a full run's pass does not replace a fail saved since it began", got[0] == (0, False), str(got))
check("a full run begun after that fail does", got[1] == (0, True), str(got))


# A run stopped at the time limit is a fail, even when its child had already printed a pass.
repo, out, queue, env = checkout(t_a="")
(repo / dc_selftest.dc_reuse.SELFTEST).write_text(
    'import time\nprint("the child ran\\nRESULT: PASS (1/1 suites)", flush=True)\ntime.sleep(120)\n', encoding="utf-8")
with patch.dict(os.environ, {"DC_QUEUE_DIR": str(queue)}), \
        patch.object(dc_selftest, "suite_dir", return_value=repo / "tests"), \
        patch.object(dc_selftest, "RUN_TIMEOUT", 10), \
        patch.object(sys, "argv", ["dc_selftest.py", "--final"]):
    same = dc_selftest.full_run_key(repo)[1]()
    dc_selftest.dc_reuse.save(same, same)  # an older pass, which the stopped run has to end
    older = bool(dc_selftest.dc_reuse.lookup(same))
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stdout):
        code = dc_selftest.main()
    kept = bool(dc_selftest.dc_reuse.lookup(same))
text = stdout.getvalue()
check("a run stopped at the time limit says so and gives no pass",
      code not in (0, None) and "the child ran" in text and "RESULT: PASS" not in text
      and "RESULT: FAIL (stopped at the time limit)" in text, f"rc={code} {flat(text)}")
check("a run stopped at the time limit leaves no pass to reuse", older and not kept,
      f"before={older} after={kept}")


# One fixture repository is built per process and copied, byte for byte.
def tree(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes()
            for p in sorted(folder.rglob("*")) if p.is_file()}


one, two = (Path(tempfile.mkdtemp(prefix="dcsame-")) for _ in range(2))
dc_selftest.materialise(one)
with patch.object(dc_selftest, "git", wraps=dc_selftest.git) as called:
    dc_selftest.materialise(two)
check("materialise copies the built repository, with no git call", not called.call_count,
      f"{called.call_count} git calls")
check("copied fixtures are byte-identical", tree(one) == tree(two),
      ", ".join(k for k in tree(one) if tree(one)[k] != tree(two).get(k))[:200])

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
