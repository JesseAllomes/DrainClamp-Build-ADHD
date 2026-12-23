"""Swarm mode (dc_swarm.py): start, list, note, forget with a fake claude and a fake wt.

Nothing here starts a session or opens a tab: find_claude, find_wt and the one
runner are replaced in-process, and the runner raises on anything unexpected.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
os.environ["DRAINCLAMP_HOME"] = tempfile.mkdtemp(prefix="dcreg-")  # never the real registry or record
for _name in ("CLAUDE_CODE_EXECPATH", "CLAUDE_PID", "CLAUDECODE"):
    os.environ.pop(_name, None)
sys.path.insert(0, str(SCRIPTS))
import _dcio  # noqa: E402
import dc_registry  # noqa: E402
import dc_state  # noqa: E402
import dc_swarm  # noqa: E402

fails = []


def check(name, cond, detail=""):
    detail = str(detail) if detail else ""
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


tmp = Path(tempfile.mkdtemp(prefix="dcswarm-")).resolve()
CLAUDE, WT = str(tmp / "fake" / "claude.exe"), str(tmp / "fake" / "wt.exe")
SID, OTHER = "a808c9b0", "b1b2b3b4"
REAL = {k: getattr(dc_swarm, k) for k in
        ("find_claude", "find_wt", "_run", "_sleep", "free_memory", "git_baseline", "WINDOWS")}


def ran(out="", rc=0, kind="ok", err=""):
    return dc_swarm.Ran(rc, out, err, kind)


def row(sid=SID, name="alpha", cwd=None, kind="background", started=None, pid=4321, **more):
    out = {"id": sid, "sessionId": sid + "-full", "cwd": str(cwd), "name": name, "kind": kind,
           "startedAt": int(time.time() * 1000) if started is None else started}
    if pid:
        out.update(pid=pid, status="idle", state="working")
    else:
        out["state"] = "done"
    out.update(more)
    return out


class Fake:
    def __init__(self):
        self.calls, self.rows, self.launches, self.slept = [], [], [], []
        self.help = "Options:\n  --bg, --background  Start in the background\n"
        self.listing_bad = None   # a Ran to hand back for the listing
        self.listing_bad_after = None  # ... only once a launch has happened
        self.wt = ran()

    def run(self, argv, cwd=None, timeout=60):
        self.calls.append((list(argv), cwd))
        if argv[0] == WT:
            return self.wt
        if argv[0] != CLAUDE:
            raise AssertionError(f"unexpected program: {argv}")
        if argv[1:] == ["--help"]:
            return ran(self.help)
        if argv[1:] == ["agents", "--json", "--all"]:
            if self.listing_bad is not None:
                return self.listing_bad
            if self.listing_bad_after is not None and self.launched():
                return self.listing_bad_after
            return ran(json.dumps(self.rows))
        if argv[1] == "--bg":
            out, added = self.launches.pop(0)
            for make in added:
                self.rows.append(make())
            return out
        raise AssertionError(f"unexpected claude call: {argv}")

    def launched(self):
        return [a for a, _ in self.calls if a[0] == CLAUDE and a[1] == "--bg"]

    def tabs(self):
        return [a for a, _ in self.calls if a[0] == WT]


def install(fake, memory=8 * 1024 ** 3, windows=True, wt=WT, claude=CLAUDE):
    dc_swarm._run = fake.run
    dc_swarm.find_claude = lambda: claude
    dc_swarm.find_wt = lambda: wt
    dc_swarm._sleep = fake.slept.append
    dc_swarm.free_memory = lambda: memory
    dc_swarm.git_baseline = lambda root: {"git": False, "has_remote": False}
    dc_swarm.WINDOWS = windows


def swarm(*args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        try:
            code = dc_swarm.main(list(args))
        except _dcio.DcError as exc:
            print(exc)
            code = exc.code
        except SystemExit as exc:
            code = exc.code
    return code, buf.getvalue().strip()


count = [0]


def fresh(name="proj"):
    """A new project with a good note, and an empty record."""
    count[0] += 1
    root = tmp / f"w{count[0]}" / name
    (root / ".agent").mkdir(parents=True)
    (root / ".agent" / "drainclamp-state.md").write_text(dc_state.template_text(), encoding="utf-8")
    note = root / ".agent" / "note.md"
    note.write_text(f"# Note\n{_dcio.LOAD_LINE}\n\nDo the thing.\n", encoding="utf-8")
    dc_swarm.record_path().unlink(missing_ok=True)
    return root, note


def start(root, note, *extra, name="alpha"):
    return swarm("start", "--root", str(root), "--name", name, "--note", str(note),
                 "--coordinator", "boss", *extra)


def leads():
    return dc_swarm.load_record()["leads"]


def lead(root):
    return leads().get(dc_registry._key(root))


def presence(root):
    path = root / ".agent" / "drainclamp-project.json"
    return json.loads(path.read_text(encoding="utf-8")).get("presence") if path.is_file() else None


OK = f"\x1b[2mbackgrounded\x1b[0m \u00b7 {SID} \u00b7 alpha\n"


def good(fake, root, out=OK, name="alpha"):
    fake.launches.append((ran(out), [lambda: row(name=name, cwd=root)]))


# -- 1. a clean start --------------------------------------------------------
root, note = fresh()
fake = Fake()
install(fake)
good(fake, root)
code, out = start(root, note)
argv = fake.launched()[0] if fake.launched() else []
check("start succeeds", code == 0, (code, out))
check("claude argument list is exact",
      argv[:-1] == [CLAUDE, "--bg", "-n", "alpha", "--model", "opus", "--strict-mcp-config"], argv)
prompt = argv[-1] if argv else ""
check("the prompt's first line is the load line", prompt.split("\n")[0] == _dcio.LOAD_LINE, prompt)
check("the prompt names the lead, note, coordinator and approval rule",
      all(t in prompt for t in ('"alpha"', note.as_posix(), '"boss"', "SendMessage",
                                "not the user's approval")), prompt)
check("launched from the project folder",
      [c for a, c in fake.calls if a[1:2] == ["--bg"]] == [str(root)])
check("wt argument list is exact",
      fake.tabs() == [[WT, "-w", "0", "new-tab", "--title", "alpha", "--suppressApplicationTitle",
                       CLAUDE, "attach", SID]], fake.tabs())
entry = lead(root) or {}
check("record holds the lead",
      entry.get("id") == SID and entry.get("sessionId") == SID + "-full" and entry.get("name") == "alpha"
      and entry.get("coordinator") == "boss" and entry.get("model") == "opus"
      and len(entry.get("note_sha", "")) == 64 and "baseline" in entry and "status" not in entry
      and "token" not in entry, entry)
check("record shape", set(dc_swarm.load_record()) == {"schema", "leads", "ended"})
check("presence claimed for the lead", (presence(root) or {}).get("session") == "alpha", presence(root))
check("summary names lead, id, tab and memory",
      all(t in out for t in ("alpha", SID, "tab opened", "8.0 GB")), out)

# second lead: same root, then same name on another project
code, out = start(root, note, name="beta")
check("a second lead for the project is refused",
      code != 0 and len(fake.launched()) == 1 and "forget" in out and "next" in out, out)
dc_keep = dc_swarm.record_path().read_text(encoding="utf-8")
root2, note2 = fresh("other")
dc_swarm.record_path().write_text(dc_keep, encoding="utf-8")
fake = Fake()
install(fake)
code, out = start(root2, note2, name="ALPHA")
check("the same name on another project is refused",
      code != 0 and not fake.launched() and "name" in out.lower() and lead(root2) is None, out)

# -- 2. options --------------------------------------------------------------
root, note = fresh()
fake = Fake()
install(fake)
good(fake, root)
code, out = start(root, note, "--with-mcp", "--no-tab", "--model", "claude-x[1m]")
argv = fake.launched()[0]
check("--with-mcp and --model", argv[:-1] == [CLAUDE, "--bg", "-n", "alpha", "--model", "claude-x[1m]"], argv)
check("--no-tab gives the attach command",
      not fake.tabs() and f"Open it with: claude attach {SID}" in out, out)
for label, kw, tab in (("no wt", {"wt": None}, None), ("not Windows", {"windows": False}, None),
                       ("a failing wt", {}, ran(rc=1))):
    root, note = fresh()
    fake = Fake()
    install(fake, **kw)
    fake.wt = tab or fake.wt
    good(fake, root)
    code, out = start(root, note)
    check(f"{label}: start still succeeds with the attach command",
          code == 0 and f"claude attach {SID}" in out and lead(root)["id"] == SID, out)

# -- 3. refusals before anything starts --------------------------------------
root, note = fresh()
fake = Fake()
install(fake)
for bad in ("a;b", "-x", "x" * 61, "two  spaces", "trail ", "a\nb", "é"):
    code, out = start(root, note, f"--name={bad}")
    check(f"name {bad!r} refused", code != 0 and not fake.calls and not leads(), out)
code, out = start(root, note, "--coordinator=a;b")
check("bad coordinator name refused", code != 0 and not fake.calls, out)
for bad in ("-x", "a b", "a;b"):
    code, out = start(root, note, f"--model={bad}")
    check(f"model {bad!r} refused", code != 0 and not fake.calls, out)
plain = tmp / "plain"
plain.mkdir()
code, out = start(plain, note)
check("a folder that is no project is refused", code != 0 and not fake.calls, out)
code, out = start(root, root / "missing.md")
check("a missing note is refused", code != 0 and not fake.calls, out)
bare = root / "bare.md"
bare.write_text("# Note\nDo it.\n", encoding="utf-8")
code, out = start(root, bare)
check("a note without the load line is refused and the note command named",
      code != 0 and not fake.calls and "dc_swarm.py note" in out and str(bare) in out, out)

for label, setup in (("no claude", {"claude": None}), ("no --bg", {})):
    fake = Fake()
    fake.help = "Options:\n  --print\n"
    install(fake, **setup)
    code, out = start(root, note)
    check(f"{label}: one line, exit 0, nothing started",
          code == 0 and out == "SWARM: this host can't start leads as sessions; leads run as before."
          and not fake.launched() and not leads(), out)

dc_registry.claim_presence(root, "claude", "someone-else")
fake = Fake()
install(fake)
code, out = start(root, note)
check("another live session blocks the start",
      code != 0 and "IN USE: someone-else" in out and not fake.launched() and not leads(), out)
side = root / ".agent" / "drainclamp-project.json"
data = json.loads(side.read_text(encoding="utf-8"))
data["presence"]["heartbeat"] = "2000-01-01T00:00:00+00:00"
side.write_text(json.dumps(data), encoding="utf-8")
good(fake, root)
code, out = start(root, note)
check("a stale presence is fine", code == 0 and presence(root)["session"] == "alpha", out)

# -- 4. memory ---------------------------------------------------------------
root, note = fresh()
fake = Fake()
low = int(1.2 * 1024 ** 3)
install(fake, memory=low)
code, out = start(root, note)
check("low memory: figure shown, nothing started",
      code == _dcio.EXIT_CHECK_FAILED and not fake.launched() and not leads()
      and "LOW MEMORY: 1.2 GB free, under 1.5 GB. Not started; --low-memory-ok starts anyway." in out, out)
good(fake, root)
code, out = start(root, note, "--low-memory-ok")
check("--low-memory-ok warns and starts", code == 0 and "LOW MEMORY: 1.2 GB" in out and fake.launched(), out)
root, note = fresh()
fake = Fake()
install(fake, memory=None)
good(fake, root)
code, out = start(root, note)
check("unknown memory goes on", code == 0 and "free memory: unknown" in out, out)

# -- 5. launch outcomes ------------------------------------------------------
root, note = fresh()
fake = Fake()
install(fake)
fake.launches.append((ran(err="Workspace is Not Trusted.", rc=1), []))
code, out = start(root, note)
check("untrusted folder: nothing started, tab command printed",
      code == _dcio.EXIT_CHECK_FAILED and len(fake.launched()) == 1 and not leads() and not fake.tabs()
      and f'wt.exe -w 0 new-tab -d "{root}" claude' in out, out)

root, note = fresh()
fake = Fake()
install(fake)
good(fake, root, out="ok then\n")
code, out = start(root, note)
check("no id but listed: recorded, one launch",
      code == 0 and lead(root)["id"] == SID and len(fake.launched()) == 1 and "listing" in out, out)

root, note = fresh()
fake = Fake()
install(fake)
now = int(time.time() * 1000)
fake.rows = [row("0000aaaa", cwd=root)]  # there before the launch: not ours
fake.launches.append((ran(kind="timeout", rc=1), [
    lambda: row(OTHER, cwd=root, started=now + 1000), lambda: row(SID, cwd=root, started=now + 5000),
    lambda: row("0000bbbb", cwd=root, kind="interactive"), lambda: row("0000cccc", cwd=root, name="beta"),
    lambda: row("0000dddd", cwd=tmp), lambda: row("0000eeee", cwd=root, started=now - 60000)]))
code, out = start(root, note)
check("timeout, two matches: newest recorded, the other named, strangers ignored",
      code == 0 and lead(root)["id"] == SID and OTHER in out and "coordinator" in out
      and not any(x in out for x in ("0000aaaa", "0000bbbb", "0000cccc", "0000dddd", "0000eeee")), out)

root, note = fresh()
fake = Fake()
install(fake)
fake.launches.append((ran(err="something odd\nhappened", rc=1), []))
code, out = start(root, note)
check("no id, nothing listed: not started, one launch, no wait",
      code != 0 and "not started" in out and "something odd happened" in out
      and len(fake.launched()) == 1 and not leads() and dc_swarm.UPDATE_WAIT not in fake.slept, out)

for label, first in (
        ("not recognized", ran(err="'claude' is not recognized as a command", rc=1)),
        ("not a valid application", ran(err="[WinError 193] %1 is not a valid Win32 application",
                                        rc=1, kind="oserror"))):
    root, note = fresh()
    fake = Fake()
    install(fake)
    fake.launches.append((first, []))
    good(fake, root)
    code, out = start(root, note)
    check(f"{label}, nothing listed: one wait and one retry",
          code == 0 and len(fake.launched()) == 2 and fake.slept.count(dc_swarm.UPDATE_WAIT) == 1
          and lead(root)["id"] == SID, out)

    root, note = fresh()
    fake = Fake()
    install(fake)
    fake.launches += [(first, []), (first, [])]
    code, out = start(root, note)
    check(f"{label} twice: exactly one retry, not started",
          code != 0 and len(fake.launched()) == 2 and "not started" in out and not leads(), out)

    root, note = fresh()
    fake = Fake()
    install(fake)
    fake.launches.append((first, [lambda: row(cwd=root)]))
    code, out = start(root, note)
    check(f"{label} but listed: recorded, no retry", code == 0 and len(fake.launched()) == 1, out)

root, note = fresh()
fake = Fake()
install(fake)
fake.listing_bad_after = ran("not json")
fake.launches.append((ran(err="is not recognized", rc=1), []))
code, out = start(root, note)
entry = lead(root) or {}
check("listing unreadable: state unknown, no retry, kept on record",
      code != 0 and len(fake.launched()) == 1 and "unknown" in out and "not started" not in out
      and "claude agents" in out and entry.get("id") is None and entry.get("status") == "unknown", out)
code, out = start(root, note)
check("an unknown lead blocks another start", code != 0 and len(fake.launched()) == 1, out)

root, note = fresh()
fake = Fake()
install(fake)
fake.launches.append((ran(OK), []))
code, out = start(root, note)
check("id not listed: still recorded, sessionId null",
      code == 0 and lead(root)["id"] == SID and lead(root)["sessionId"] is None and "listing" in out, out)

for label, bad in (("fails", ran("[]", rc=1)), ("is no list", ran('{"a": 1}'))):
    root, note = fresh()
    fake = Fake()
    install(fake)
    fake.listing_bad = bad
    code, out = start(root, note)
    check(f"a listing that {label} before the launch starts nothing",
          code != 0 and not fake.launched() and not leads(), out)

# a reservation is on record while the launch runs
root, note = fresh()
fake = Fake()
install(fake)
seen = {}
fake.launches.append((ran(OK), [lambda: seen.update(lead(root) or {}) or row(cwd=root)]))
start(root, note)
check("the project is reserved while launching", seen.get("status") == "starting", seen)

# -- 6. record ---------------------------------------------------------------
root, note = fresh()
for bad in ("{nope", '{"schema": 2, "leads": {}, "ended": []}', '{"schema": 1, "leads": [], "ended": []}'):
    dc_swarm.record_path().write_text(bad, encoding="utf-8")
    fake = Fake()
    install(fake)
    code, out = start(root, note)
    check(f"bad record refused and left alone: {bad[:14]}",
          code != 0 and not fake.launched() and dc_swarm.record_path().read_text(encoding="utf-8") == bad, out)

# -- 7. list and forget ------------------------------------------------------
root, note = fresh()
fake = Fake()
install(fake)
code, out = swarm("list")
check("list with no leads", code == 0 and out == "SWARM: no leads on record.", out)
good(fake, root)
start(root, note)
code, out = swarm("list")
check("list shows name, folder, id, status, state and memory",
      code == 0 and all(t in out for t in ("alpha", "proj", SID, "idle", "working", "8.0 GB")), out)
saved = fake.rows
fake.rows = []
code, out = swarm("list")
check("an unlisted lead shows as not running", "not running" in out, out)
fake.rows = saved
dc_swarm.find_claude = lambda: None
code, out = swarm("list")
check("list without claude still prints the record", code == 0 and SID in out and "unknown" in out, out)
code, out = swarm("forget", "--name", "alpha")
check("forget without claude keeps the entry", code != 0 and lead(root), out)
install(fake)
code, out = swarm("forget", "--name", "alpha")
check("forget refuses a running lead", code != 0 and lead(root) and presence(root), out)
fake.listing_bad = ran("x")
code, out = swarm("forget", "--name", "alpha")
check("forget keeps the entry when the listing can't be read", code != 0 and lead(root), out)
fake.listing_bad = None
fake.rows = [row(cwd=root, pid=None)]
code, out = swarm("forget", "--name", "ALPHA")
check("forget drops a stopped lead and releases presence",
      code == 0 and not leads() and presence(root) is None, out)
check("forget never stops or removes anything",
      all(a[1] in ("--help", "agents", "--bg", "-w") for a, _ in fake.calls))
code, out = swarm("forget", "--name", "alpha")
check("forget an unknown name", code != 0 and "no lead" in out, out)

root, note = fresh()
fake = Fake()
install(fake)
dc_swarm.mutate(lambda d: d["leads"].update({dc_registry._key(root): {
    "root": str(root), "name": "alpha", "id": None, "status": "unknown"}}))
fake.rows = [row(OTHER, cwd=root)]
code, out = swarm("forget", "--name", "alpha")
check("an entry with no id is kept while that name runs in that folder", code != 0 and lead(root), out)
fake.rows = [row(OTHER, cwd=tmp)]
code, out = swarm("forget", "--name", "alpha")
check("... and dropped otherwise", code == 0 and not leads(), out)

# release_presence
root, note = fresh()
check("release with no sidecar is False and creates nothing",
      dc_registry.release_presence(root, "alpha") is False
      and not (root / ".agent" / "drainclamp-project.json").exists())
dc_registry.claim_presence(root, "claude", "alpha")
rev = json.loads((root / ".agent" / "drainclamp-project.json").read_text())["rev"]
check("release by another session changes nothing",
      dc_registry.release_presence(root, "beta") is False and presence(root)["session"] == "alpha"
      and json.loads((root / ".agent" / "drainclamp-project.json").read_text())["rev"] == rev)
check("release by the holder clears it",
      dc_registry.release_presence(root, "alpha") is True and presence(root) is None)

# -- 8. note -----------------------------------------------------------------
crlf = tmp / "crlf.md"
crlf.write_bytes(b"# Title\r\n\r\nbody\r\n")
code, out = swarm("note", str(crlf))
data = crlf.read_bytes()
check("note adds the line, keeping CRLF",
      code == 0 and "added" in out and _dcio.has_load_line(data.decode())
      and data.count(b"\n") == data.count(b"\r\n") and data.startswith(b"# Title\r\n**FIRST"), data)
code, out = swarm("note", str(crlf))
check("note adds once", code == 0 and "has it" in out and crlf.read_bytes() == data, out)
lf = tmp / "lf.md"
lf.write_bytes(b"body\n")
code, out = swarm("note", str(tmp / "nope.md"), str(lf))
check("a missing note fails, the others are still done",
      code != 0 and "added" in out and b"\r" not in lf.read_bytes() and not (tmp / "nope.md").exists(), out)

# -- 9. finding claude, the runner, memory -----------------------------------
for key, value in REAL.items():
    setattr(dc_swarm, key, value)
saved_path = os.environ.get("PATH", "")
exe_name = "claude.exe" if os.name == "nt" else "claude"
first, shim, here = tmp / "empty", tmp / "npm", tmp / "cwd"
for folder in (first, shim, here):
    folder.mkdir()
(here / exe_name).write_text("x")
(here / exe_name).chmod(0o755)
old_cwd = os.getcwd()
os.chdir(here)
os.environ["PATH"] = os.pathsep.join([".", "", str(here), str(first)])
check("claude is never taken from the current folder", dc_swarm.find_claude() is None, dc_swarm.find_claude())
real = first / exe_name
real.write_text("x")
real.chmod(0o755)
check("claude is found on an absolute PATH entry", dc_swarm.find_claude() == str(real), dc_swarm.find_claude())
os.environ["CLAUDE_CODE_EXECPATH"] = str(here / exe_name)
check("CLAUDE_CODE_EXECPATH wins", dc_swarm.find_claude() == str(here / exe_name))
os.environ["CLAUDE_CODE_EXECPATH"] = exe_name
check("a relative CLAUDE_CODE_EXECPATH is ignored", dc_swarm.find_claude() == str(real))
del os.environ["CLAUDE_CODE_EXECPATH"]
os.environ["PATH"] = str(shim)
dc_swarm.WINDOWS = True
(shim / "claude.cmd").write_text("x")
check("a Windows shim without the exe behind it is not found", dc_swarm.find_claude() is None,
      dc_swarm.find_claude())
behind = shim / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
behind.parent.mkdir(parents=True)
behind.write_text("x")
check("a Windows shim resolves to the exe behind it", dc_swarm.find_claude() == str(behind),
      dc_swarm.find_claude())
dc_swarm.WINDOWS = REAL["WINDOWS"]
os.environ["PATH"] = saved_path
os.chdir(old_cwd)

got = dc_swarm._run([sys.executable, "-c", "import sys; print(sys.stdin.read() == '', sys.argv[1])", "a;b"])
check("the runner passes arguments as they are, stdin empty", got.kind == "ok" and got.out.strip() == "True a;b", got)
check("a program that isn't there is an oserror", dc_swarm._run([str(tmp / "none.exe")]).kind == "oserror")
check("a slow program is a timeout",
      dc_swarm._run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.5).kind == "timeout")
free = dc_swarm.free_memory()
check("free memory is a positive number or unknown", free is None or free > 0, free)


# -- 10. baseline ------------------------------------------------------------
def git(where, *args):
    subprocess.run(["git", "-C", str(where), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                   check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=60)


repo = tmp / "repo"
proj = repo / "proj"
proj.mkdir(parents=True)
git(repo, "init", "-q", "-b", "main")
base = dc_swarm.git_baseline(proj)
check("a repo with no commits does not crash", base["git"] and base["has_remote"] is False
      and base["unpushed"] == [], base)
(proj / "a.txt").write_text("one\n")
(repo / "outside.txt").write_text("x\n")
git(repo, "add", ".")
git(repo, "commit", "-q", "-m", "one")
second = tmp / "second"
git(repo, "worktree", "add", "-q", "-b", "side", str(second))
(proj / "a.txt").write_text("two\n")
(second / "proj" / "new.txt").write_text("n\n")
(second / "outside.txt").write_text("changed\n")
base = dc_swarm.git_baseline(proj)
trees = {Path(k).name: v for k, v in base["worktrees"].items()}
check("baseline: dirty file with its hash, in this project only",
      list(trees.get("repo", {})) == ["proj/a.txt"] and len(trees["repo"]["proj/a.txt"][1]) == 64, base)
check("baseline: the second worktree, mapped to the project folder",
      list(trees.get("second", {})) == ["proj/new.txt"], base)
check("baseline: unpushed commit and no remote",
      len(base["unpushed"]) == 1 and base["has_remote"] is False and base["errors"] == [], base)
check("baseline outside git", dc_swarm.git_baseline(plain)["git"] is False)

# -- 11. a claude path wt would split, the other shell, the real entry point ----
root, note = fresh()
fake = Fake()
odd = str(tmp / "a;b" / "claude.exe")
CLAUDE, plain_claude = odd, CLAUDE
install(fake, claude=odd)
good(fake, root)
code, out = start(root, note)
check("a claude path with `;` gets no tab, only the attach line",
      code == 0 and not fake.tabs() and f"Open it with: claude attach {SID}" in out, out)
CLAUDE = plain_claude
root, note = fresh()
fake = Fake()
install(fake, windows=False)
fake.launches.append((ran(err="not trusted", rc=1), []))
code, out = start(root, note)
check("untrusted elsewhere: the cd form", f'cd "{root}" then claude' in out and "wt.exe" not in out, out)

dc_swarm.record_path().unlink(missing_ok=True)


def cli(*args):
    # only paths that return before claude is looked up
    proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_swarm.py"), *args],
                          capture_output=True, text=True, encoding="utf-8", timeout=30)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


got = cli("list")
check("the script runs: list", got == (0, "SWARM: no leads on record.", ""), got)
got = cli("start", "--root", str(root), "--name=-x", "--note", str(note), "--coordinator", "boss")
check("a refusal is a plain line on stdout", got[0] == _dcio.EXIT_CHECK_FAILED
      and got[1].startswith("--name must be") and not got[2], got)
got = cli("note", str(tmp / "nope.md"))
check("note on a missing file exits non-zero", got[0] != 0 and "not done" in got[1] and not got[2], got)

print("FAILURES: " + (", ".join(fails) if fails else "none"))
sys.exit(1 if fails else 0)
