"""Swarm mode (dc_swarm.py): start, next, end, list, note, forget with a fake claude and a fake wt.

Nothing here starts a session or opens a tab: find_claude, find_wt and the one
runner are replaced in-process, and the runner raises on anything unexpected.
"""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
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
        self.stop_works = True
        self.listing_bad_after_stop = None
        self.on_listing = {}  # nth listing -> something that happens just before it
        self.listings = 0

    def run(self, argv, cwd=None, timeout=60):
        self.calls.append((list(argv), cwd))
        if argv[0] == WT:
            return self.wt
        if argv[0] != CLAUDE:
            raise AssertionError(f"unexpected program: {argv}")
        if argv[1:] == ["--help"]:
            return ran(self.help)
        if argv[1] == "stop":
            for r in self.rows:
                if r.get("id") == argv[2] and self.stop_works:
                    r.pop("pid", None)
                    r.pop("status", None)
                    r["state"] = "done"
            return ran()  # exit 0 whatever happened
        if argv[1:] == ["agents", "--json", "--all"]:
            self.listings += 1
            self.on_listing.get(self.listings, lambda: None)()
            if self.listing_bad_after_stop is not None and self.stops():
                return self.listing_bad_after_stop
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

    def stops(self):
        return [a for a, _ in self.calls if a[0] == CLAUDE and a[1] == "stop"]

    def tabs(self):
        return [a for a, _ in self.calls if a[0] == WT]


every = []  # every fake installed, for the last check


def install(fake, memory=8 * 1024 ** 3, windows=True, wt=WT, claude=CLAUDE):
    every.append(fake)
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


def by_hand(out):
    """Whether the text says how to clear a running lead that has no id."""
    return all(t in out for t in ("claude agents", "check its work is saved", "stop it by hand",
                                  'then `forget --name "alpha"`'))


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

root, note = fresh()
fake = Fake()
install(fake)
dc_swarm.free_memory = lambda: dc_registry.claim_presence(root, "claude", "someone-else")  # after the check
code, out = start(root, note)
check("a session that takes the project during the checks blocks the launch",
      code != 0 and "IN USE: someone-else" in out and not fake.launched() and not leads()
      and presence(root)["session"] == "someone-else", out)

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
check("a start that did not happen lets the project go", presence(root) is None, presence(root))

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
fake.rows = [row("0000aaaa", cwd=root, pid=None)]  # there before the launch: not ours
fake.launches.append((ran(kind="timeout", rc=1), [
    lambda: row(OTHER, cwd=root, started=now + 1000), lambda: row(SID, cwd=root, started=now + 5000),
    lambda: row("0000bbbb", cwd=root, kind="interactive"), lambda: row("0000cccc", cwd=root, name="beta"),
    lambda: row("0000dddd", cwd=tmp), lambda: row("0000eeee", cwd=root, started=now - 60000)]))
code, out = start(root, note)
check("timeout, two matches: neither recorded as ours, both named, strangers ignored",
      code != 0 and lead(root)["id"] is None and lead(root)["status"] == "unknown"
      and SID in out and OTHER in out and not fake.tabs()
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
check("an unknown start says how to clear a lead that did start", by_hand(out), out)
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
          code != 0 and not fake.launched() and not leads() and presence(root) is None, out)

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
check("... and one with an id is ended with end, not by hand",
      'end --name "alpha"' in out and "by hand" not in out and not fake.stops(), out)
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
kept = lead(root)
code, out = swarm("forget", "--name", "alpha")
check("an entry with no id is kept while that name runs in that folder", code != 0 and lead(root), out)
check("... and says to check, stop it by hand, then forget; it stops nothing",
      by_hand(out) and "end --name" not in out and not fake.stops() and lead(root) == kept, out)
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
    subprocess.run(["git", "-C", str(where), "-c", f"core.hooksPath={tmp / 'no-hooks'}",
                    "-c", "user.name=t", "-c", "user.email=t@example.invalid",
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

# -- 12. next and end --------------------------------------------------------
from datetime import datetime, timedelta, timezone  # noqa: E402
import shutil  # noqa: E402

import functools  # noqa: E402

# Where a folder's repository is doesn't change from here on; asking git each time
# is most of this section's run time.
real_where = _dcio.repo_root, _dcio.git_prefix
_dcio.repo_root, _dcio.git_prefix = map(functools.lru_cache(maxsize=None), real_where)
real_compact = dc_state.compact_check
dc_state.compact_check = lambda root: (True, "")
dc_swarm.CLAIM_WAIT = 0.1
NEW = "c0ffee00"
OK_NEW = f"backgrounded \u00b7 {NEW} \u00b7 alpha\n"


def idle(root, **more):
    return row(**{"cwd": root, "state": "done", **more})


def seeded(root, note, **over):
    """A lead on record that started a minute ago, and a hand-over note written since."""
    entry = {"root": str(root), "name": "alpha", "id": SID, "sessionId": SID + "-full",
             "cwd": str(root), "coordinator": "boss", "model": "opus",
             "started": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(timespec="seconds"),
             "note": str(note), "note_sha": dc_swarm.check_note(str(note))[1],
             "baseline": {"git": False, "has_remote": False}}
    entry.update(over)
    dc_swarm.mutate(lambda d: d["leads"].__setitem__(dc_registry._key(root), entry))
    hand = root / ".agent" / "hand.md"
    hand.write_text(f"# Hand-over\n{_dcio.LOAD_LINE}\n\nNext stage.\n", encoding="utf-8")
    return hand


def setup(real_git=False, **over):
    """A project with a seeded lead that is idle: (root, hand-over note, fake)."""
    root, note = fresh()
    hand = seeded(root, note, **over)
    fake = Fake()
    install(fake)
    fake.rows = [idle(root)]
    dc_registry.claim_presence(root, "claude", "alpha")
    return root, hand, fake


def end(hand, *extra, name="alpha"):
    return swarm("end", "--name", name, "--note", str(hand), *extra)


def nxt(hand, *extra):
    return swarm("next", "--name", "alpha", "--note", str(hand), *extra)


def refused(label, fake, call, *needles):
    before = dc_swarm.record_path().read_text(encoding="utf-8")
    code, out = call()
    check(label, code == _dcio.EXIT_CHECK_FAILED and not fake.stops() and not fake.launched()
          and dc_swarm.record_path().read_text(encoding="utf-8") == before
          and all(n in out for n in needles), (code, out))
    return out


# a clean end and a clean next
root, hand, fake = setup()
code, out = end(hand)
done = dc_swarm.load_record()["ended"]
check("end: exact stop call", fake.stops() == [[CLAUDE, "stop", SID]] and not fake.launched(), fake.calls)
check("end: no lead left, presence released, entry in ended",
      code == 0 and not leads() and presence(root) is None and len(done) == 1 and done[0]["id"] == SID
      and done[0]["ended"] and done[0]["handover"] == str(hand) and done[0]["accepted_unpushed"] == [], (code, out, done))

root, hand, fake = setup()
seen = {}
fake.launches.append((ran(OK_NEW), [
    lambda: seen.update(lead(root), presence=presence(root)) or row(NEW, cwd=root, sessionId="new-full")]))
code, out = nxt(hand)
entry = lead(root) or {}
check("next: stopped, then a new id under the same name",
      code == 0 and fake.stops() == [[CLAUDE, "stop", SID]] and entry.get("id") == NEW
      and entry.get("name") == "alpha" and entry.get("coordinator") == "boss" and entry.get("model") == "opus"
      and entry.get("note") == str(hand) and "status" not in entry, (code, out, entry))
check("next: the place is reserved and the project held while starting",
      seen.get("status") == "starting" and (seen.get("presence") or {}).get("session") == "alpha", seen)
check("next: old entry in ended, presence with the new lead",
      dc_swarm.load_record()["ended"][-1]["id"] == SID and presence(root)["session"] == "alpha", out)

root, hand, fake = setup()
fake.launches.append((ran(OK_NEW), [lambda: row(NEW, cwd=root)]))
code, out = nxt(hand, "--model", "sonnet", "--coordinator", "chief", "--no-tab")
check("next: changed model and coordinator are said and used",
      code == 0 and "model changed: opus -> sonnet" in out and "coordinator changed: boss -> chief" in out
      and lead(root)["model"] == "sonnet" and lead(root)["coordinator"] == "chief", out)

root, hand, fake = setup()
dc_swarm.mutate(lambda d: d["ended"].extend({"n": i} for i in range(60)))
end(hand)
check("only the newest 50 ended are kept",
      len(dc_swarm.load_record()["ended"]) == 50 and dc_swarm.load_record()["ended"][-1]["id"] == SID)

# 1: the lead on record
root, hand, fake = setup()
refused("no such lead", fake, lambda: end(hand, name="beta"), "no lead named beta")
for label, over in (("starting", {"status": "starting", "id": None}), ("unknown", {"status": "unknown"}),
                    ("without an id", {"id": None})):
    root, hand, fake = setup(**over)
    refused(f"a lead {label} is refused", fake, lambda: end(hand), "forget", "list", "nothing was stopped")

# 2: identity
root, hand, fake = setup()
fake.rows = [idle(root, sessionId="someone-elses")]
refused("another sessionId under that id", fake, lambda: end(hand), "not the recorded lead")
root, hand, fake = setup()
fake.rows = [idle(root, id=OTHER, sessionId=SID + "-full")]
refused("the session running under another id", fake, lambda: end(hand), "another id")
root, hand, fake = setup()
fake.rows = [idle(tmp)]
code, out = end(hand)
check("with a sessionId the listed folder doesn't matter", code == 0 and fake.stops(), out)
for label, more in (("another name", {"name": "beta"}), ("not background", {"kind": "interactive"}),
                    ("another folder", {"cwd": str(tmp)})):
    root, hand, fake = setup(sessionId=None)
    fake.rows = [idle(root, **more)]
    refused(f"no sessionId recorded, {label}", fake, lambda: end(hand), "not the recorded lead")
root, hand, fake = setup(sessionId=None)
code, out = end(hand)
check("no sessionId recorded: name, kind and folder decide", code == 0 and fake.stops(), out)
for label, rows in (("not listed", []), ("listed without a process", None)):
    root, hand, fake = setup()
    fake.rows = [idle(root, pid=None)] if rows is None else rows
    code, out = end(hand)
    check(f"already ended ({label}): no stop sent", code == 0 and not fake.stops() and not leads(), out)

# 3: not working
for label, more, needle in (
        ("busy", {"status": "busy"}, "still working"), ("starting up", {"status": None, "state": "working"}, "still working"),
        ("blocked", {"state": "blocked"}, "waiting for: an answer"),
        ("blocked without a process", {"pid": None, "state": "blocked"}, "waiting for: an answer"),
        ("waiting", {"status": "waiting", "waitingFor": "permission\nprompt"},
         "waiting for: permission prompt"),
        ("new status", {"status": "dreaming"}, "unknown session state"),
        ("new state", {"state": "paused"}, "unknown session state")):
    root, hand, fake = setup()
    fake.rows = [idle(root, **more)]
    refused(f"{label} is refused", fake, lambda: end(hand), needle)
    fake.calls.clear()
    refused(f"{label} is refused by next", fake, lambda: nxt(hand), needle)
root, hand, fake = setup()
fake.rows = [idle(root, state="failed")]
code, out = end(hand)
check("a failed session is left to the save checks", code == 0 and fake.stops(), out)
# measured: `status` stays busy while a helper runs; an idle lead can keep the label `working`
root, hand, fake = setup()
fake.rows = [idle(root, state="working")]
code, out = end(hand)
check("idle with the label working: looked at again after a wait, then ended",
      code == 0 and fake.stops() and dc_swarm.SETTLE_WAIT in fake.slept, (out, fake.slept))
root, hand, fake = setup()
fake.rows = [idle(root, state="working")]
fake.on_listing[2] = lambda: fake.rows[0].update(status="busy")
refused("idle with the label working, then busy", fake, lambda: end(hand), "still working")
root, hand, fake = setup()
code, out = end(hand)
check("idle and done: no extra wait", code == 0 and dc_swarm.SETTLE_WAIT not in fake.slept, fake.slept)
root, hand, fake = setup()
fake.on_listing[2] = lambda: fake.rows[0].update(status="busy")
refused("busy between the first and the second listing", fake, lambda: end(hand), "still working")
root, hand, fake = setup()
fake.listing_bad = ran("junk")
refused("an unreadable listing", fake, lambda: end(hand), "session list")

# 4: saved
root, hand, fake = setup()
dc_state.compact_check = lambda r: (False, "question to the user pending")
refused("not safe to compact", fake, lambda: end(hand), "not saved: question to the user pending")


def broken(r):
    raise ValueError("boom")


dc_state.compact_check = broken
refused("a save check that raises is a failed check", fake, lambda: end(hand), "boom")
dc_state.compact_check = lambda root: (True, "")

# 7: the hand-over note
root, hand, fake = setup()
refused("the unchanged start note", fake, lambda: end(root / ".agent" / "note.md"), "unchanged")
(root / ".agent" / "note.md").write_text(f"# Note\n{_dcio.LOAD_LINE}\n\nDone; next.\n", encoding="utf-8")
code, out = end(root / ".agent" / "note.md")
check("the start note, rewritten, passes", code == 0, out)
root, hand, fake = setup()
hand.write_text("# Hand-over\nno line\n", encoding="utf-8")
refused("a note without the load line", fake, lambda: end(hand), "no load line")
root, hand, fake = setup()
os.utime(hand, (time.time() - 3600,) * 2)
refused("another note written before the start", fake, lambda: end(hand), "before this lead started")

# all failures together
root, hand, fake = setup()
fake.rows = [idle(root, status="busy")]
dc_state.compact_check = lambda r: (False, "state file not saved")
refused("every failure is printed", fake, lambda: end(root / ".agent" / "note.md"),
        "still working", "state file not saved", "unchanged", "nothing was stopped")
dc_state.compact_check = lambda root: (True, "")

# 8: what next needs
root, hand, fake = setup()
dc_registry.release_presence(root, "alpha")
dc_registry.claim_presence(root, "claude", "someone-else")
refused("another live session blocks next", fake, lambda: nxt(hand), "IN USE: someone-else")
root, hand, fake = setup()
refused("a bad model", fake, lambda: nxt(hand, "--model=-x"), "--model")
refused("a bad coordinator", fake, lambda: nxt(hand, "--coordinator=a;b"), "--coordinator")
fake.help = "Options:\n  --print\n"
refused("no --bg stops nothing", fake, lambda: nxt(hand), dc_swarm.NO_HOST, "nothing was stopped")
code, out = end(hand)
check("end works without --bg", code == 0 and fake.stops(), out)
root, hand, fake = setup()
install(fake, memory=1024 ** 3)
refused("low memory stops nothing", fake, lambda: nxt(hand), "LOW MEMORY")
root, hand, fake = setup()
dc_swarm.find_claude = lambda: None
refused("end without claude", fake, lambda: end(hand), "claude not found")

# the stop itself
for label, attr, value, needle in (
        ("a stop that doesn't take effect", "stop_works", False, "still listed as running"),
        ("a listing unreadable after the stop", "listing_bad_after_stop", ran("junk"), "session list")):
    root, hand, fake = setup()
    setattr(fake, attr, value)
    before = dc_swarm.record_path().read_text(encoding="utf-8")
    code, out = nxt(hand)
    check(f"{label}: said, record and presence kept, nothing started",
          code == _dcio.EXIT_CHECK_FAILED and len(fake.stops()) == 1 and not fake.launched() and needle in out
          and dc_swarm.record_path().read_text(encoding="utf-8") == before
          and presence(root)["session"] == "alpha", out)
    check(f"{label}: waits 15 s", sum(fake.slept) == dc_swarm.STOP_WAIT, fake.slept)

# the start fails after the stop
for label, result, needle in (("plain failure", ran(err="boom", rc=1), "boom"),
                              ("untrusted", ran(err="not trusted", rc=1), "trust")):
    root, hand, fake = setup()
    fake.launches.append((result, []))
    code, out = nxt(hand, "--with-mcp")
    check(f"start fails after the stop ({label}): said, command given, no reservation",
          code != 0 and not leads() and needle in out
          and "the old lead is ended and no new one was started" in out
          and f'dc_swarm.py start --root "{root}" --name "alpha" --note "{hand}" --coordinator "boss" '
              f'--model "opus" --with-mcp' in out, out)
root, hand, fake = setup()
fake.on_listing[4] = lambda: setattr(fake, "listing_bad", ran("junk"))  # the one before the launch
code, out = nxt(hand)
check("listing unreadable before the launch: nothing started, no reservation",
      code != 0 and not fake.launched() and not leads() and "no new one was started" in out, out)
root, hand, fake = setup()
fake.launches.append((ran(kind="timeout", rc=1), []))
code, out = nxt(hand)
entry = lead(root) or {}
check("a timed-out start: unknown, kept, one launch",
      code != 0 and entry.get("status") == "unknown" and len(fake.launched()) == 1
      and "no new one was started" not in out and "the old lead is ended" in out, out)

# one next or end at a time
root, hand, fake = setup()
with dc_swarm.lead_lock("ALPHA"):
    refused("a claimed lead: next", fake, lambda: nxt(hand), "another start, next, end or forget")
    refused("a claimed lead: end", fake, lambda: end(hand), "another start, next, end or forget")
    refused("a claimed lead: forget", fake, lambda: swarm("forget", "--name", "alpha"), "another")
code, out = end(hand)
check("the claim is gone afterwards", code == 0, out)

# list: waiting first
root, hand, fake = setup()
base = dict(lead(root))
for i, (who, sid) in enumerate((("busy-one", "11111111"), ("idle-one", "22222222"),
                                ("wait-one", "33333333"), ("blocked-one", "44444444"))):
    dc_swarm.mutate(lambda d: d["leads"].__setitem__(f"k{i}", {**base, "name": who, "id": sid}))
dc_swarm.mutate(lambda d: d["leads"].pop(dc_registry._key(root)))
fake.rows = [row("11111111", cwd=root, status="busy"), row("22222222", cwd=root, state="done"),
             row("33333333", cwd=root, status="waiting", waitingFor="permission\n" + "x" * 200),
             row("44444444", cwd=root, state="blocked")]
code, out = swarm("list")
lines = out.split("\n")
check("list: waiting leads come first",
      [ln.split(" |")[0] for ln in lines[:4]] == ["WAITING: wait-one", "WAITING: blocked-one",
                                                  "busy-one", "idle-one"], out)
check("list: what it waits for, one short line, and how to get there",
      "waiting for: permission x" in lines[0] and len(lines[0].split(" | ")[3]) <= 95
      and lines[1] == "WAITING: blocked-one | proj | 44444444 | waiting for: an answer | "
                      "open its tab, or: claude attach 44444444", out)

# -- 13. next and end with real git ------------------------------------------
dc_swarm.git_baseline = REAL["git_baseline"]
origin, work = tmp / "origin.git", tmp / "work" / "proj"
work.mkdir(parents=True)
subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, capture_output=True, timeout=60)
git(work, "init", "-q", "-b", "main")
(work / "a.txt").write_text("one\n")
git(work, "add", "a.txt")
git(work, "commit", "-q", "-m", "one")
git(work, "remote", "add", "origin", str(origin))
git(work, "push", "-q", "origin", "main")
(work / ".agent").mkdir()
(work / ".agent" / "drainclamp-state.md").write_text(dc_state.template_text(), encoding="utf-8")
trees = tmp / "trees"


pristine = tmp / "pristine"
shutil.copytree(work, pristine)


def writable(function, path, _):
    os.chmod(path, 0o700)  # git's objects are read-only
    function(path)


def clean():
    """The repo as it was built, by copying: far quicker than resetting it with git."""
    if trees.exists():
        shutil.rmtree(trees, onerror=writable)
    shutil.rmtree(work, onerror=writable)
    shutil.copytree(pristine, work)


def at_start(prepare=lambda: None, **over):
    """A lead on the real repo, its baseline taken after `prepare`."""
    clean()
    prepare()
    note = work / ".agent" / "note.md"
    note.write_text(f"# Note\n{_dcio.LOAD_LINE}\n\nDo it.\n", encoding="utf-8")
    dc_swarm.record_path().unlink(missing_ok=True)
    hand = seeded(work, note, baseline=dc_swarm.git_baseline(work), **over)
    fake = Fake()
    install(fake)
    dc_swarm.git_baseline = REAL["git_baseline"]
    fake.rows = [idle(work)]
    return hand, fake


def commit(where, name):
    (where / name).write_text(name)
    git(where, "add", name)
    git(where, "commit", "-q", "-m", name)


def tree(name, *args):
    git(work, "worktree", "add", "-q", *args, str(trees / name))
    return trees / name


hand, fake = at_start()
(work / "new.txt").write_text("x")
refused("a dirty file", fake, lambda: end(hand), "uncommitted since the start: proj/new.txt")
refused("a dirty file, even with --accept-unpushed", fake,
        lambda: end(hand, "--accept-unpushed", "main"), "proj/new.txt", "main: nothing unpushed")
(work / "new.txt").unlink()
code, out = end(hand)
check("a clean, pushed repo ends", code == 0 and "not checked" not in out, out)


def before_start():
    commit(work, "old.txt")  # unpushed
    (work / "a.txt").write_text("mine\n")  # uncommitted


hand, fake = at_start(before_start)
(work / "a.txt").write_text("changed\n")
refused("dirt from before the start, changed", fake, lambda: end(hand), "proj/a.txt")
(work / "a.txt").write_text("mine\n")
code, out = end(hand)
check("dirt and unpushed commits from before the start are allowed", code == 0, out)

hand, fake = at_start()
commit(work, "b.txt")
side = tree("side", "-b", "feature")
git(work, "reset", "-q", "--hard", "origin/main")
commit(side, "c.txt")
refused("unpushed commits", fake, lambda: end(hand), "unpushed since the start", "feature (2)")
refused("an unknown branch name", fake, lambda: end(hand, "--accept-unpushed", "nope"), "nope: no local branch")
refused("a name starting with a dash", fake, lambda: end(hand, "--accept-unpushed=-x"), "no local branch")
commit(work, "d.txt")
refused("accepting one branch leaves the other refused", fake,
        lambda: end(hand, "--accept-unpushed", "feature"), "main (1)")
fake.launches.append((ran(OK_NEW), [lambda: row(NEW, cwd=work)]))
code, out = nxt(hand, "--accept-unpushed", "feature", "--accept-unpushed", "main")
kept = dc_swarm.load_record()["ended"][-1]["accepted_unpushed"] if code == 0 else []
check("accepted by name: said, kept on the ended entry",
      code == 0 and "accepted unpushed: feature (2 commits)" in out and "accepted unpushed: main (1 commits)" in out
      and [k["branch"] for k in kept] == ["feature", "main"] and len(kept[0]["head"]) == 40, (out, kept))
check("the next lead's baseline holds them", len((lead(work) or {}).get("baseline", {}).get("unpushed", [])) == 3)

hand, fake = at_start()
loose = tree("loose", "--detach")
commit(loose, "e.txt")
refused("a commit on a detached HEAD", fake, lambda: end(hand), "detached HEAD in loose (1)")
refused("a detached HEAD isn't covered by another branch", fake,
        lambda: end(hand, "--accept-unpushed", "main"), "detached HEAD in loose")
git(loose, "branch", "keep")
code, out = end(hand, "--accept-unpushed", "keep")
check("... but is by a branch that holds it", code == 0, out)

hand, fake = at_start(lambda: tree("side", "-b", "feature"))
shutil.rmtree(trees / "side", onerror=writable)
check("a missing worktree folder is recorded",
      [Path(p).name for p in dc_swarm.git_baseline(work)["missing"]] == ["side"])
refused("a worktree folder deleted since the start", fake, lambda: end(hand), "worktree side")
git(work, "worktree", "prune")
code, out = end(hand)
check("a worktree removed since the start is fine", code == 0, out)

hand, fake = at_start(sessionId=None)
git(work, "worktree", "add", "-q", "-b", "inner", str(work / ".worktrees" / "x"))
fake.rows = [idle(work / ".worktrees" / "x")]
(work / ".worktrees" / "stray.txt").write_text("x")
refused("other files beside a nested worktree are uncommitted", fake, lambda: end(hand),
        "proj/.worktrees/stray.txt")
(work / ".worktrees" / "stray.txt").unlink()
code, out = end(hand)
check("a worktree made inside the repo is no uncommitted file; a listed folder in it is accepted",
      code == 0 and fake.stops(), out)

hand, fake = at_start()
commit(work, "f.txt")
real_git = _dcio._git
_dcio._git = lambda top, *a, **k: (1, "", "boom") if a[0] == "rev-list" else real_git(top, *a, **k)
refused("a failing git rev-list is a failed check", fake, lambda: end(hand), "git rev-list: boom")
_dcio._git = real_git

hand, fake = at_start()
commit(work, "f.txt")
real_git = _dcio._git
_dcio._git = lambda top, *a, **k: (1, "", "boom") if a[0] == "for-each-ref" else real_git(top, *a, **k)
refused("a failing git for-each-ref is a failed check", fake, lambda: end(hand), "git for-each-ref: boom")
_dcio._git = real_git

hand, fake = at_start()
side = tree("side", "-b", "feature")
shutil.copytree(work / ".agent", side / ".agent")
code, out = start(side, side / ".agent" / "note.md", name="beta")
check("a second lead from another worktree of the project is refused",
      code != 0 and "already a lead on record for this project: alpha" in out
      and not fake.launched() and len(leads()) == 1, out)
(side / "part").mkdir()
check("one project in every worktree, another in a sub-folder",
      dc_swarm.project_id(side) == dc_swarm.project_id(work) != dc_swarm.project_id(side / "part"))

side_state = trees / "side" / ".agent" / "drainclamp-state.md"


def state_copy():
    tree("side", "-b", "feature")
    side_state.parent.mkdir()
    side_state.write_text("old")


dc_state.compact_check = lambda where: (where.name != "side", "Gate 6 round open")
hand, fake = at_start(state_copy)
side_state.write_text("new")
refused("an unsaved .agent copy in a worktree", fake, lambda: end(hand),
        "worktree side: not saved: Gate 6 round open")
side_state.write_text("old")
code, out = end(hand)
check("a copy untouched since the start is not checked", code == 0, out)
dc_state.compact_check = lambda where: (True, "")

inner = work / "tools" / "x"


def nested_repo():
    inner.mkdir(parents=True)
    git(inner, "init", "-q", "-b", "main")
    commit(inner, "in.txt")
    (inner / "in.txt").write_text("mine")


hand, fake = at_start(nested_repo)
(inner / "in.txt").write_text("more")
refused("more edits in a nested repository that was dirty", fake, lambda: end(hand), "proj/tools/x")
(inner / "in.txt").write_text("mine")
commit(inner, "c.txt")
refused("a new commit in a nested repository that was dirty", fake, lambda: end(hand), "proj/tools/x")
git(inner, "reset", "-q", "--hard", "HEAD~1")
(inner / "in.txt").write_text("mine")
code, out = end(hand)
check("a nested repository as it was at the start is allowed", code == 0, out)


def file_to_folder():
    (work / "a.txt").unlink()
    (work / "a.txt").mkdir()
    (work / "a.txt" / "one.txt").write_text("1")


hand, fake = at_start(file_to_folder)
(work / "a.txt" / "one.txt").write_text("2")
refused("a file in a folder that took a tracked file's place, changed", fake, lambda: end(hand),
        "uncommitted since the start: proj/a.txt/one.txt")
(work / "a.txt" / "one.txt").write_text("1")
code, out = end(hand)
check("a folder in a tracked file's place, as it was at the start, is allowed", code == 0, out)

hand, fake = at_start(id=None, sessionId=None, status="unknown")
fake.rows = [row(OTHER, cwd=tree("side", "-b", "feature"))]
code, out = swarm("forget", "--name", "alpha")
check("an entry with no id is kept while that name runs in another worktree",
      code != 0 and lead(work) and "is running" in out, out)

clean()
broken = work / "tools" / "y"
(broken / ".git").mkdir(parents=True)
try:
    said = dc_swarm._seen(broken)
except _dcio.DcError as exc:
    said = str(exc)
check("a nested repository that can't be read is an error, not an answer",
      said == "can't read the nested repository y", said)

def stash(text="before"):
    (work / "a.txt").write_text(text)
    git(work, "stash", "push", "-q")


hand, fake = at_start(stash)
stash("half done")
refused("work stashed since the start", fake, lambda: end(hand), "stashed since the start: 1")
check("a stash belongs to the folder it touches",
      len(dc_swarm._stashes(work, "")) == 2 and dc_swarm._stashes(work, "other/") == [])
git(work, "stash", "drop", "-q")
code, out = end(hand)
check("a stash from before the start is allowed", code == 0, out)

# `next` refuses what `end` does, and so does work left in a second worktree
hand, fake = at_start(lambda: tree("side", "-b", "feature"))
side = trees / "side"
fake.launches.append((ran(OK_NEW), [lambda: row(NEW, cwd=work)]))
spare = tmp / "spare.git"  # the pushes below stay out of `origin`
shutil.copytree(origin, spare)
git(work, "remote", "set-url", "origin", str(spare))


def next_refused(label, needle):
    refused(f"next: {label}", fake, lambda: nxt(hand), needle, "nothing was stopped")


def both_refused(label, needle):
    refused(f"end: {label}", fake, lambda: end(hand), needle, "nothing was stopped")
    next_refused(label, needle)


(work / "n.txt").write_text("x")
next_refused("an uncommitted file", "uncommitted since the start: proj/n.txt")
git(work, "add", "n.txt")
git(work, "commit", "-q", "-m", "n")
next_refused("an unpushed commit", "unpushed since the start: main (1)")
git(work, "push", "-q", "origin", "main")
stash("main stash")
next_refused("a stash", "stashed since the start: 1")
git(work, "stash", "drop", "-q")

(side / "s.txt").write_text("x")
both_refused("an uncommitted file in a second worktree", "uncommitted since the start: side/s.txt")
git(side, "add", "s.txt")
git(side, "commit", "-q", "-m", "s")
git(side, "push", "-q", "origin", "feature")
(side / "a.txt").write_text("side stash")
git(side, "stash", "push", "-q")
both_refused("a stash made from a second worktree", "stashed since the start: 1")
git(side, "stash", "drop", "-q")
code, out = end(hand)
check("committed, pushed and the stashes dropped: end succeeds",
      code == 0 and fake.stops() == [[CLAUDE, "stop", SID]] and not fake.launched() and not leads(), out)

root, hand, fake = setup()
dc_swarm.git_baseline = lambda r: {"git": True, "errors": ["git status failed: x"], "has_remote": False}
refused("a git read error is a failed check", fake, lambda: end(hand), "git status failed", "no remote")
root, hand, fake = setup(baseline={"git": True})
refused("git gone since the start", fake, lambda: end(hand), "git can't read")

root, hand, fake = setup()
code, out = end(hand)
check("no git: said, and goes on", code == 0 and "no git: the push was not checked" in out, out)

for started in (None, "nonsense"):
    root, hand, fake = setup(started=started)
    refused(f"a record that starts at {started}", fake, lambda: end(hand), "doesn't say when this lead started")

root, hand, fake = setup()
refused("--accept-unpushed with no git", fake, lambda: end(hand, "--accept-unpushed", "main"), "main: no git here")

def no_disk(*_):
    raise OSError("disk full")


real_save = dc_swarm.save_lead
root, hand, fake = setup()
fake.launches.append((ran(OK_NEW), [lambda: row(NEW, cwd=root)]))
dc_swarm.save_lead = no_disk
code, out = nxt(hand)
check("next: a new lead that can't be recorded is said, and its place is kept",
      code != 0 and fake.stops() and f"lead {NEW} is running but could not be recorded" in out
      and "kept on record as starting" in out and lead(root)["status"] == "starting", out)
dc_swarm.save_lead = real_save

root, note = fresh()
fake = Fake()
install(fake)
good(fake, root)
dc_swarm.save_lead = no_disk
code, out = start(root, note)
dc_swarm.save_lead = real_save
check("start: a lead that can't be recorded is said, and its place is kept",
      code != 0 and f"lead {SID} is running but could not be recorded" in out
      and lead(root)["status"] == "starting", out)

root, note = fresh()
fake = Fake()
install(fake)
said = []
fake.launches.append((ran(OK), [lambda: said.extend(swarm("forget", "--name", "alpha")) or row(cwd=root)]))
code, out = start(root, note)
check("forget leaves a start that is under way alone",
      code == 0 and said[0] != 0 and "is working on alpha" in said[1] and lead(root)["id"] == SID, (said, out))

root, note = fresh()
dc_registry.claim_presence(root, "claude", "alpha")
fake = Fake()
install(fake)
fake.rows = [row(OTHER, name="Alpha", cwd=root, kind="interactive")]
code, out = start(root, note)
check("a running session of that name in the project, not started here, blocks the start",
      code != 0 and "already running" in out and not fake.launched() and not leads()
      and presence(root)["session"] == "alpha", out)

check("no call anywhere ever removes a session",
      not any(a[0] == CLAUDE and a[1] == "rm" for f in every for a, _ in f.calls))
dc_state.compact_check = real_compact
_dcio.repo_root, _dcio.git_prefix = real_where

print("FAILURES: " + (", ".join(fails) if fails else "none"))
sys.exit(1 if fails else 0)
