"""Schema v1 conformance + purge calculus for dc_state.py (skeleton step 3)."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
sys.path.insert(0, str(SCRIPTS))
# m47: in-process mark_resume must never write a session marker into the real home
os.environ.pop("CLAUDE_PID", None)
import _dcio  # noqa: E402
import dc_state  # noqa: E402

fails = []
TEST_ENV = dict(os.environ)
TEST_ENV.setdefault(
    "DRAINCLAMP_HOME",
    str(Path(tempfile.mkdtemp(prefix="dcstate-registry-"))),
)


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


def run(root, *args):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "dc_state.py"), "--root", str(root), *args],
        capture_output=True, text=True, env=TEST_ENV,
    )


def newrepo():
    d = Path(tempfile.mkdtemp(prefix="dcst-"))
    subprocess.run(["git", "init", "-q"], cwd=d, capture_output=True)
    return d


def roadmap(root, rows):
    body = ["| id | goal | files | status |", "|---|---|---|---|"]
    body += [f"| {i} | {g} | {f} | {s} |" for i, g, f, s in rows]
    p = root / "rm.md"
    p.write_text("\n".join(body), encoding="utf-8")
    return p


# --- section writes -------------------------------------------------------
repo = newrepo()
arch = repo / "arch.md"
arch.write_text("core -> does things -> main()\n", encoding="utf-8")
r1 = run(repo, "--set", "ARCH", "--file", str(arch))
r2 = run(repo, "--set", "ARCH", "--file", str(arch))
state = (repo / ".agent/drainclamp-state.md").read_text(encoding="utf-8")
check("--set ARCH twice succeeds", r1.returncode == 0 and r2.returncode == 0, r2.stderr.strip())
check("exactly one ARCH block", state.count("<!-- DC:ARCH -->") == 1)
check("generation advanced to 3", "generation=3" in state.splitlines()[0], state.splitlines()[0])
check("AGENTS.md not created", not (repo / "AGENTS.md").exists())
check("CLAUDE.md not created", not (repo / "CLAUDE.md").exists())
check(".gitignore not created", not (repo / ".gitignore").exists())
check("unignored .agent warning emitted once",
      "not ignored" in r1.stdout and "not ignored" not in r2.stdout)
capsule = repo / ".agent" / dc_state.RESUME_NAME
check("resume capsule emitted", capsule.exists())
check("resume capsule is bounded", capsule.stat().st_size < 1024)
check("m54: capsule loads the skill, directly under its title",
      _dcio.has_load_line(capsule.read_text(encoding="utf-8"))
      and capsule.read_text(encoding="utf-8").splitlines()[1] == _dcio.LOAD_LINE)
check("resume capsule carries generation", "Generation: 3" in capsule.read_text(encoding="utf-8"))

# --- --mark / --close ------------------------------------------------------
mk = newrepo()
run(mk, "--set", "ROADMAP", "--file", str(roadmap(mk, [("m1", "first", "a.py", "pending"),
                                                       ("m2", "second", "b.py", "pending"),
                                                       ("m3", "third", "c.py", "pending")])))
state_file = mk / ".agent" / "drainclamp-state.md"
before = state_file.read_text(encoding="utf-8")
r = run(mk, "--mark", "m1=active")
after = state_file.read_text(encoding="utf-8")
check("--mark flips one status cell", r.returncode == 0 and "| m1 | first | a.py | active |" in after, r.stdout + r.stderr)
check("--mark changes nothing but that cell",
      before.replace("| m1 | first | a.py | pending |", "| m1 | first | a.py | active |")
      == after.replace("generation=3", "generation=2"), after)
r = run(mk, "--mark", "m1=done,m2=active", "--log", "m1 done by mark")
after = state_file.read_text(encoding="utf-8")
check("--mark takes a comma list and appends --log",
      r.returncode == 0 and "| m1 | first | a.py | done |" in after and "| m2 | second | b.py | active |" in after
      and "m1 done by mark" in after and "LOG +=" in r.stdout, r.stdout + r.stderr)
r = run(mk, "--mark", "m3=pending", "--mark", "m2=done")
check("--mark is repeatable", r.returncode == 0 and "| m2 | second | b.py | done |" in
      state_file.read_text(encoding="utf-8"), r.stdout + r.stderr)
snap = state_file.read_text(encoding="utf-8")
r = run(mk, "--mark", "m3=active", "--mark", "m9=done")
check("an unknown id is an error and writes nothing",
      r.returncode != 0 and "m9" in r.stderr and state_file.read_text(encoding="utf-8") == snap, r.stdout + r.stderr)
r = run(mk, "--mark", "m3=bogus")
check("a bad status is refused and writes nothing",
      r.returncode != 0 and state_file.read_text(encoding="utf-8") == snap, r.stdout + r.stderr)
r = run(mk, "--mark", "m3=active", "--expect-generation", "1")
check("--mark honours --expect-generation", r.returncode != 0 and state_file.read_text(encoding="utf-8") == snap,
      r.stdout + r.stderr)
r = run(mk, "--log", "stray")
check("--log alone is refused", r.returncode != 0 and state_file.read_text(encoding="utf-8") == snap, r.stdout + r.stderr)
r = run(mk, "--close", "m3", "--log", "closed the last one")
check("--close marks done, logs, and prints the purge verdict",
      r.returncode == 0 and "| m3 | third | c.py | done |" in state_file.read_text(encoding="utf-8")
      and ("COMPLETE" in r.stdout or "PURGE" in r.stdout or "HOLD" in r.stdout)
      and "DRAINCLAMP:" in r.stdout, r.stdout + r.stderr)

# --- schema conformance ---------------------------------------------------
def parse_fails(text, fragment):
    try:
        dc_state.State.parse(text)
        return False
    except _dcio.DcError as exc:
        return fragment in str(exc)


good = dc_state.template_text()
check("duplicated marker is a hard error",
      parse_fails(good.replace("<!-- DC:ARCH -->", "<!-- DC:ARCH -->\n<!-- DC:ARCH -->"),
                  "exactly once"))
check("unmatched marker is a hard error",
      parse_fails(good.replace("<!-- /DC:LOG -->", ""), "exactly once"))
check("out-of-order sections are a hard error",
      parse_fails(
          good.replace("<!-- DC:ARCH -->\n<!-- /DC:ARCH -->", "")
              .replace("<!-- DC:LOG -->", "<!-- DC:ARCH -->\n<!-- /DC:ARCH -->\n<!-- DC:LOG -->"),
          "out of order"))
check("missing header is a hard error", parse_fails("no header\n", "header missing"))
check("future schema refuses rewrite",
      parse_fails(good.replace("schema=1", "schema=2"), "not supported"))

# --- DC:VERIFY schema -----------------------------------------------------
def verify_fails(payload, fragment):
    try:
        dc_state.validate_verify_block("```json\n" + payload + "\n```")
        return False
    except _dcio.DcError as exc:
        return fragment in str(exc)


ok = '[{"id":"t","argv":["pytest","tests/"],"cwd":".","tier":"milestone"}]'
check("valid entry accepted", len(dc_state.validate_verify_block("```json\n" + ok + "\n```")) == 1)
check("unknown key 'source' rejected",
      verify_fails('[{"id":"t","argv":["pytest"],"cwd":".","tier":"fast","source":"user-approved"}]',
                   "unknown key"))
check("argv as string rejected",
      verify_fails('[{"id":"t","argv":"pytest tests/","cwd":".","tier":"fast"}]', "non-empty array"))
check("missing required key rejected",
      verify_fails('[{"id":"t","argv":["pytest"],"cwd":"."}]', "missing required"))
check("bad tier rejected",
      verify_fails('[{"id":"t","argv":["pytest"],"cwd":".","tier":"someday"}]', "'tier' must be"))
check("duplicate id rejected",
      verify_fails('[{"id":"t","argv":["a"],"cwd":".","tier":"fast"},'
                   '{"id":"t","argv":["b"],"cwd":".","tier":"fast"}]', "duplicate id"))
bad = repo / "bad.json"
bad.write_text('[{"id":"t","argv":["pytest"],"cwd":".","tier":"fast","source":"repo"}]',
               encoding="utf-8")
rc = run(repo, "--set", "VERIFY", "--file", str(bad))
check("CLI rejects forged trust field", rc.returncode != 0 and "unknown key" in rc.stderr)

# --- generation guard -----------------------------------------------------
sp = repo / ".agent/drainclamp-state.md"
raced = {"n": 0}
orig = _dcio.read_text


def racing(path):
    text = orig(path)
    if Path(path) == sp and raced["n"] == 0 and text:
        raced["n"] = 1
        gen = int(text.splitlines()[0].split("generation=")[1].split()[0].rstrip("-> "))
        _dcio.atomic_write(sp, text.replace(f"generation={gen}", f"generation={gen + 9}"))
    return text


_dcio.read_text = racing
try:
    dc_state.mutate(sp, repo / ".agent", lambda s: s.sections.__setitem__("ARCH", "x"))
    guarded = False
    why = "no exception"
except _dcio.GenerationMismatch as exc:
    guarded, why = True, str(exc)
finally:
    _dcio.read_text = orig
check("stale generation aborts the transaction", guarded, why)

# --- append-log -----------------------------------------------------------
repo2 = newrepo()
for i in range(25):
    run(repo2, "--append-log", f"did thing {i}")
log = (repo2 / ".agent/drainclamp-state.md").read_text(encoding="utf-8")
entries = [ln for ln in log.splitlines() if ln.startswith("- 2")]
check("DC:LOG capped at 20", len(entries) == 20, f"{len(entries)}")
check("log entries carry an 8-char id",
      all(dc_state.LOG_ENTRY_RE.match(e) for e in entries))

# --- purge calculus -------------------------------------------------------
def verdict(rows, root=None, extra=()):
    r = root or newrepo()
    rm = roadmap(r, rows)
    run(r, "--set", "ROADMAP", "--file", str(rm))
    out = run(r, "--purge-check", *extra)
    return out.stdout.splitlines()[0] if out.stdout else out.stderr.strip()


check("identical sets -> HOLD 100%",
      verdict([("m1", "a", "src/a.py;src/b.py", "done"),
               ("m2", "b", "src/a.py;src/b.py", "active")]).startswith("HOLD (overlap 100%)"))
check("disjoint sets -> PURGE",
      verdict([("m1", "a", "src/a.py", "done"),
               ("m2", "b", "src/z.py", "active")]).startswith("PURGE"))
# 1 of 5 shared = 0.20 exactly -> HOLD (boundary)
check("overlap exactly 0.20 -> HOLD",
      verdict([("m1", "a", "s/1.py", "done"),
               ("m2", "b", "s/1.py;s/2.py;s/3.py;s/4.py;s/5.py", "active")]
              ).startswith("HOLD (overlap 20%)"))
# 1 of 6 shared = 0.166 -> PURGE
check("overlap 0.17 -> PURGE",
      verdict([("m1", "a", "s/1.py", "done"),
               ("m2", "b", "s/1.py;s/2.py;s/3.py;s/4.py;s/5.py;s/6.py", "active")]
              ).startswith("PURGE (overlap 17%)"))
# An all-done roadmap is a terminator, not an overlap question: there is no
# next milestone to compare against, so it used to file as HOLD and leave a
# finished project sitting in a context it no longer needed.
check("every milestone done -> COMPLETE",
      verdict([("m1", "a", "s/1.py", "done")]) == "COMPLETE (1/1 milestones done)")
check("every milestone done counts them all",
      verdict([("m1", "a", "s/1.py", "done"),
               ("m2", "b", "s/2.py", "done")]) == "COMPLETE (2/2 milestones done)")
check("one row short of done is not COMPLETE",
      not verdict([("m1", "a", "s/1.py", "done"),
                   ("m2", "b", "s/2.py", "pending")]).startswith("COMPLETE"))
check("no next milestone -> HOLD unknown",
      verdict([]) == "HOLD (overlap unknown: no next milestone)")
check("empty next file set -> HOLD unknown",
      "next milestone empty" in verdict([("m1", "a", "s/1.py", "done"),
                                         ("m2", "b", "", "active")]))
check("two pending candidates -> HOLD unknown",
      "multiple eligible" in verdict([("m1", "a", "s/1.py", "done"),
                                      ("m2", "b", "s/2.py", "pending"),
                                      ("m3", "c", "s/3.py", "pending")]))

# named-but-nonexistent files still count
r = newrepo()
(r / "src").mkdir()
(r / "src/a.py").write_text("x", encoding="utf-8")
v = verdict([("m1", "a", "src/a.py;src/new1.py", "done"),
             ("m2", "b", "src/a.py;src/new1.py;src/new2.py;src/new3.py", "active")], root=r)
check("named future files count as members", v.startswith("HOLD (overlap 50%)"), v)

# unresolved glob forces unknown
r = newrepo()
v = verdict([("m1", "a", "src/a.py", "done"), ("m2", "b", "nothing/*.rs", "active")], root=r)
check("unresolved glob -> HOLD unknown", "unresolved path pattern" in v, v)

# context-high never manufactures a figure
r = newrepo()
(r / "s").mkdir()
for n in ("1", "2", "3", "4"):
    (r / f"s/{n}.py").write_text("x", encoding="utf-8")
v = verdict([("m1", "a", "s/1.py", "done"), ("m2", "b", "s/1.py;s/2.py;s/3.py;s/4.py", "active")],
            root=r, extra=("--context-high",))
check("context-high keeps the real overlap", v == "PURGE (context-high; overlap 25%)", v)
v = verdict([("m1", "a", "s/1.py", "done"), ("m2", "b", "nope/*.rs", "active")],
            root=newrepo(), extra=("--context-high",))
check("context-high with unknown overlap says unknown",
      v == "PURGE (context-high; overlap unknown)", v)

# --- chunk read-size calculus ---------------------------------------------
small = newrepo()
(small / "a.py").write_text("x\n" * 119, encoding="utf-8")
(small / "b.py").write_text("x\n" * 120, encoding="utf-8")
(small / "next.py").write_text("x\n", encoding="utf-8")
v, human = dc_state.chunk_purge_check(["a.py::f", "a.py::g", "b.py"], ["next.py"], small, False)
check("small disjoint chunk holds and deduplicates paths",
      v.startswith("HOLD (chunk small") and "239" in v and "Context retained" in human, v)
v, _ = dc_state.chunk_purge_check(["a.py", "b.py"], ["next.py"], small, True)
check("context-high overrides small chunk hold", v.startswith("PURGE (chunk context-high"), v)
(small / "a.py").write_text("x\n" * 120, encoding="utf-8")
v, _ = dc_state.chunk_purge_check(["a.py", "b.py"], ["next.py"], small, False)
check("exactly 240 lines still purges", v.startswith("PURGE (chunk overlap 0%)"), v)
v, _ = dc_state.chunk_purge_check(["missing.py"], ["next.py"], small, False)
check("unreadable size never implies small chunk", v.startswith("PURGE"), v)
v, _ = dc_state.chunk_purge_check(["next.py"], ["next.py"], small, False)
check("small rule preserves existing overlap hold", v == "HOLD (chunk overlap 100%)", v)
v, _ = dc_state.chunk_purge_check(["next.py"], ["missing/*.py"], small, False)
check("small rule preserves unknown hold", "overlap unknown" in v, v)

# --- bounded authoritative-state view ------------------------------------
view_repo = newrepo()
view_state = dc_state.State.parse(dc_state.template_text())
view_state.sections["ARCH"] = "core -> responsibility -> entrypoint"
view_state.sections["DECISIONS"] = "- preserve this decision"
view_state.sections["VERIFY"] = ok
view_state.sections["ROADMAP"] = "| id | goal | files | status | deps |\n|---|---|---|---|---|\n" + "\n".join(
    [f"| m{i} | old goal {i} | old{i}.py | done | |" for i in range(1, 5)] +
    ["| m5 | current | current.py | active | m4 |", "| m6 | later | later.py | pending | m5 |"])
view_state.sections["LOG"] = "\n".join(f"- log entry {i}" for i in range(8))
view_path = view_repo / ".agent/drainclamp-state.md"
view_path.parent.mkdir()
view_path.write_text(view_state.render(7), encoding="utf-8")
before = view_path.read_bytes()
rv = run(view_repo, "--resume-view")
check("resume-view CLI succeeds", rv.returncode == 0, rv.stderr.strip())
check("resume-view declares roadmap and log coverage", "SHOWING 3/6" in rv.stdout and "SHOWING 5/8" in rv.stdout, rv.stdout[:150])
check("resume-view preserves ARCH DECISIONS VERIFY", all(x in rv.stdout for x in ("core -> responsibility", "preserve this decision", ok)))
check("resume-view keeps last done and every open row with files and deps",
      all(x in rv.stdout for x in ("old4.py", "current.py", "later.py", "| m5 |")) and "old1.py" not in rv.stdout)
check("resume-view summarizes all done ids", "Done: m1, m2, m3, m4" in rv.stdout)
check("resume-view trims logs to last five", "- log entry 3" in rv.stdout and "- log entry 7" in rv.stdout and "- log entry 2" not in rv.stdout)
check("resume-view leaves state bytes and directory untouched", view_path.read_bytes() == before and set(view_path.parent.iterdir()) == {view_path})
check("(t32) no stale line when ARCH names no file", "ARCH STALE" not in rv.stdout, rv.stdout[:300])

# t32 (i28): ARCH lines naming files no longer on disk are flagged, never edited
st_repo = newrepo()
(st_repo / "pkg" / "scripts").mkdir(parents=True)
(st_repo / "pkg" / "scripts" / "dc_live.py").write_text("x = 1\n", encoding="utf-8")
(st_repo / "README.md").write_text("r\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], cwd=st_repo, capture_output=True)
arch = "\n".join([
    "- scripts/dc_live.py -> lives under pkg/ (suffix match on git ls-files)",
    "- NEW scripts/dc_board.py -> localhost server",
    "- NEW scripts/board.html -> single-file UI",
    "- tests/t_*.py -> glob, skipped",
    "- docs: README.md scripts table, ~/.drainclamp/projects.json and .agent/charter.json are runtime paths",
])
stale = dc_state.arch_stale(arch, st_repo)
check("(t32) stale ARCH paths named once, live ones, globs, home and dot paths skipped",
      stale == "ARCH STALE: scripts/dc_board.py, scripts/board.html not on disk: prune these DC:ARCH lines", stale)
check("(t32) nothing stale: no line", dc_state.arch_stale("- scripts/dc_live.py -> x", st_repo) is None)
st_state = dc_state.State.parse(dc_state.template_text())
st_state.sections["ARCH"] = arch
(st_repo / ".agent").mkdir()
st_path = st_repo / ".agent/drainclamp-state.md"
st_path.write_text(st_state.render(3), encoding="utf-8")
st_before = st_path.read_bytes()
rv = run(st_repo, "--resume-view")
check("(t32) resume-view prints the stale line after DC:ARCH, state untouched",
      rv.returncode == 0 and "<!-- /DC:ARCH -->\n" + stale + "\n" in rv.stdout and st_path.read_bytes() == st_before,
      rv.stdout[:600] + rv.stderr)
check("(r174) product names and Windows paths are not repo paths",
      dc_state.arch_stale("- runs on Node.js 20; config in C:\\Users\\x\\.claude\\settings.json and C:\\a\\b/c.py", st_repo) is None)
import inspect  # noqa: E402
check("(r175) arch_stale decodes git output as UTF-8 with replacement, never the locale codepage",
      'encoding="utf-8", errors="replace"' in inspect.getsource(dc_state.arch_stale))
(st_repo / "pkg" / "scripts" / "dc_gone.py").write_text("x = 1\n", encoding="utf-8")
subprocess.run(["git", "add", "-A"], cwd=st_repo, capture_output=True)
(st_repo / "pkg" / "scripts" / "dc_gone.py").unlink()
check("(r177) a tracked file deleted but not staged is stale",
      dc_state.arch_stale("- scripts/dc_gone.py -> deleted, deletion not staged", st_repo)
      == "ARCH STALE: scripts/dc_gone.py not on disk: prune these DC:ARCH lines")
absent = newrepo()
rv = run(absent, "--resume-view")
check("resume-view absent state is explicit and read-only", rv.returncode == 0 and "ABSENT" in rv.stdout and not (absent / ".agent").exists())
rv = run(view_repo, "--resume-view", "--append-log", "must not write")
check("resume-view cannot be combined with a mutation", rv.returncode != 0 and view_path.read_bytes() == before)

# --- concurrent appends ---------------------------------------------------
# Separate processes, not threads: the lock guards against other interpreters,
# so a purely threaded test would share one process and never exercise it.
conc = newrepo()
run(conc, "--append-log", "seed")
results: list = []


def _appender(n: int) -> None:
    results.append(run(conc, "--append-log", f"concurrent {n}"))


threads = [threading.Thread(target=_appender, args=(i,)) for i in range(3)]
for t in threads:
    t.start()
for t in threads:
    t.join(timeout=90)

bad = [(r.returncode, (r.stderr or r.stdout)[:120]) for r in results if r.returncode != 0]
check("concurrent appends all exit 0", len(results) == 3 and not bad, str(bad)[:200])

log = _dcio.read_text(conc / ".agent" / _dcio.STATE_NAME) or ""
check("every concurrent append survives the race",
      all(f"concurrent {n}" in log for n in range(3)),
      f"{log.count('concurrent ')} of 3 present")

# --- r86: --mark with --append-log is refused ------------------------------
cmb = newrepo()
run(cmb, "--set", "ROADMAP", "--file", str(roadmap(cmb, [("m1", "first", "a.py", "pending")])))
cmb_file = cmb / ".agent" / "drainclamp-state.md"
cmb_before = cmb_file.read_text(encoding="utf-8")
r = run(cmb, "--mark", "m1=done", "--append-log", "x")
check("--mark with --append-log is refused and writes nothing",
      r.returncode != 0 and "cannot be combined" in (r.stdout + r.stderr)
      and "| m1 | first | a.py | pending |" in cmb_file.read_text(encoding="utf-8")
      and cmb_file.read_text(encoding="utf-8") == cmb_before, r.stdout + r.stderr)

# --- r87: a roadmap row without a closing pipe is marked --------------------
npp = newrepo()
npp_rm = npp / "rm.md"
npp_rm.write_text("| id | goal | files | status |\n|---|---|---|---|\n| m1 | goal | a.py | active",
                  encoding="utf-8")
run(npp, "--set", "ROADMAP", "--file", str(npp_rm))
npp_file = npp / ".agent" / "drainclamp-state.md"
r = run(npp, "--mark", "m1=done")
m1_rows = [ln for ln in npp_file.read_text(encoding="utf-8").splitlines() if ln.startswith("| m1 |")]
check("--mark changes a row that has no closing pipe",
      r.returncode == 0 and m1_rows == ["| m1 | goal | a.py | done"], repr((r.stdout + r.stderr, m1_rows)))

# --- i16a: --supersede marks a decision replaced, one guarded edit ------------
sup = newrepo()
sup_dec = sup / "dec.md"
sup_dec.write_text("- Host? -> board (user)\n\n- Rate? -> 90 (user)\n- Host? -> none, board dropped (user)\n",
                   encoding="utf-8")
run(sup, "--set", "DECISIONS", "--file", str(sup_dec))
sup_file = sup / ".agent" / "drainclamp-state.md"
gen = dc_state.State.parse(sup_file.read_text(encoding="utf-8")).generation
r = run(sup, "--supersede", "1", "--by", "3", "--expect-generation", str(gen))
body = dc_state.State.parse(sup_file.read_text(encoding="utf-8")).sections["DECISIONS"]
check("--supersede marks D1 by D3 (blank lines not counted)",
      r.returncode == 0 and "- Host? -> board (user) [superseded by D3]" in body
      and body.count("superseded") == 1 and "D1 superseded by D3" in r.stdout, r.stdout + r.stderr + body)
check("--supersede refuses a stale generation",
      run(sup, "--supersede", "2", "--by", "3", "--expect-generation", str(gen)).returncode != 0)
check("--supersede refuses twice", run(sup, "--supersede", "1", "--by", "2").returncode != 0)
check("--supersede refuses itself", run(sup, "--supersede", "2", "--by", "2").returncode != 0)
check("--supersede refuses a number out of range", run(sup, "--supersede", "4", "--by", "2").returncode != 0)
check("--supersede refuses a superseded replacement", run(sup, "--supersede", "2", "--by", "1").returncode != 0)
check("--by needs --supersede", run(sup, "--by", "2").returncode != 0)

# --- i16b: the resume view leaves superseded decisions out, and says so -------
rv = run(sup, "--resume-view")
check("resume-view drops the superseded decision", rv.returncode == 0
      and "- Host? -> board (user)" not in rv.stdout and "- Host? -> none, board dropped (user)" in rv.stdout
      and "- Rate? -> 90 (user)" in rv.stdout, rv.stdout)
check("resume-view declares decision coverage", "DECISIONS: SHOWING 2/3 (1 superseded)" in rv.stdout, rv.stdout[:300])
check("the full file keeps the superseded line",
      "[superseded by D3]" in sup_file.read_text(encoding="utf-8"))

# --- t21: the purge message is printed whole, by host -----------------------
pg = newrepo()
(pg / "a.py").write_text("a\n", encoding="utf-8")
(pg / "b.py").write_text("b\n", encoding="utf-8")
run(pg, "--set", "ROADMAP", "--file", str(roadmap(pg, [("m1", "one", "a.py", "done"), ("m2", "two", "b.py", "active")])))
pg_posix = str(pg.resolve()).replace("\\", "/")
r = run(pg, "--purge-check", "--host", "claude")
lines = r.stdout.splitlines()
SESSION_PY = (SCRIPTS / "dc_session.py").resolve().as_posix()
LOAD_PROMPT = (f"First load the skill `{_dcio.SKILL_ID}` with the Skill tool. "
               "Then resume DrainClamp: run python ")
check("m54: resume_command is the bare command the hook prints",
      dc_state.resume_command(pg) == f'run python "{SESSION_PY}" --resume {pg_posix}')
check("t21: PURGE prints the /clear prompt for Claude Code", len(lines) == 3 and lines[0].startswith("PURGE")
      and lines[2] == f'Run /clear now, then paste: {LOAD_PROMPT}"{SESSION_PY}" --resume {pg_posix}',
      r.stdout + r.stderr)
marker = pg / ".agent" / "drainclamp-resume.json"
check("m47: a Claude PURGE line leaves a resume marker",
      marker.is_file() and json.loads(marker.read_text(encoding="utf-8")).get("schema") == 1, str(marker))
marker.unlink(missing_ok=True)
r = run(pg, "--purge-check", "--host", "other")
check("t21: another host gets the fresh-session line",
      r.stdout.splitlines()[-1] == f"Start a fresh session, load the drainclamp-build-adhd skill first, then resume with dc_session.py --resume {pg_posix}.", r.stdout)
check("m47: a non-Claude PURGE leaves no resume marker", not marker.exists(), str(marker))
run(pg, "--set", "ROADMAP", "--file", str(roadmap(pg, [("m1", "one", "a.py", "done"), ("m2", "two", "a.py", "active")])))
r = run(pg, "--purge-check", "--host", "claude")
check("t21: HOLD prints no resume line", r.stdout.splitlines()[0].startswith("HOLD")
      and len(r.stdout.splitlines()) == 2, r.stdout)
sp_root = newrepo() / "with space"
sp_root.mkdir()
subprocess.run(["git", "init", "-q"], cwd=sp_root, capture_output=True)
(sp_root / "a.py").write_text("a\n", encoding="utf-8")
(sp_root / "b.py").write_text("b\n", encoding="utf-8")
run(sp_root, "--set", "ROADMAP", "--file",
    str(roadmap(sp_root, [("m1", "one", "a.py", "done"), ("m2", "two", "b.py", "active")])))
r = run(sp_root, "--purge-check", "--host", "claude")
sp_posix = str(sp_root.resolve()).replace("\\", "/")
check("r116: a path with spaces is quoted in the resume line",
      r.stdout.splitlines()[-1]
      == f'Run /clear now, then paste: {LOAD_PROMPT}"{SESSION_PY}" --resume "{sp_posix}"',
      r.stdout + r.stderr)


tk = newrepo()
(tk / ".agent").mkdir(exist_ok=True)
check("m47: take_resume without a marker is False", dc_state.take_resume(tk) is False)
dc_state.mark_resume(tk)
check("m47: take_resume consumes a fresh marker", dc_state.take_resume(tk) is True
      and not (tk / ".agent" / "drainclamp-resume.json").exists())
(tk / ".agent" / "drainclamp-resume.json").write_text(
    json.dumps({"schema": 1, "at": "2020-01-01T00:00:00+00:00", "root": "x"}), encoding="utf-8")
check("m47: a stale marker is dropped, not resumed", dc_state.take_resume(tk) is False
      and not (tk / ".agent" / "drainclamp-resume.json").exists())
(tk / ".agent" / "drainclamp-resume.json").write_text("{bad", encoding="utf-8")
check("m47: an unreadable marker is dropped", dc_state.take_resume(tk) is False
      and not (tk / ".agent" / "drainclamp-resume.json").exists())

# --- t23/i20: --close ticks the to-dos the row names, lists the rest ----------
import dc_project  # noqa: E402
td = newrepo()
run(td, "--set", "ROADMAP", "--file", str(roadmap(td, [
    ("m1", "build it (t1, t3) and t2/i9", "a.py", "active"), ("m2", "later t4 and t7", "b.py", "pending")])))
for text in ("one", "two", "three", "four"):
    dc_project.mutate(td / ".agent", lambda d, t=text: (dc_project.apply_op(d, td, "todo.add", {"text": t}), d)[1])
dc_project.mutate(td / ".agent", lambda d: (dc_project.apply_op(d, td, "todo.done", {"id": "t3"}), d)[1])
r = run(td, "--close", "m1")
todos = {t["id"]: t["done"] for t in dc_project.load(td / ".agent")["todos"]}
check("t23: --close ticks the open to-dos the row names, skips one already done",
      r.returncode == 0 and "TODOS ticked: t1, t2" in r.stdout and todos == {"t1": True, "t2": True, "t3": True, "t4": False},
      r.stdout + r.stderr)
check("t23: --close lists the to-dos still open for a done check",
      "TODOS still open: SHOWING 1/1" in r.stdout and "  t4: four" in r.stdout, r.stdout)
r = run(td, "--close", "m2")
check("t23: a named id with no sidecar to-do is reported, the close still lands",
      r.returncode == 0 and "TODOS ticked: t4" in r.stdout and "TODOS named but not in the sidecar: t7" in r.stdout and "DC:ROADMAP marked m2=done" in r.stdout, r.stdout + r.stderr)

# --- r158: the resume view keeps each standing decision's original D number ----
rv = run(sup, "--resume-view")
check("(r158) resume-view numbers standing decisions as Gate 6 does",
      "D2: - Rate? -> 90 (user)" in rv.stdout and "D3: - Host? -> none, board dropped (user)" in rv.stdout
      and "D1:" not in rv.stdout, rv.stdout)

# --- r150: a sidecar error during --close is reported, never raised ---------
_orig_mutate = dc_project.mutate


def _fail150(*a, **k):
    raise _dcio.DcError("sidecar locked")
dc_project.mutate = _fail150
try:
    st150 = dc_state.State.parse((td / ".agent" / "drainclamp-state.md").read_text(encoding="utf-8"))
    got150 = dc_state.close_todos(td, td / ".agent", st150, ["m1"])
finally:
    dc_project.mutate = _orig_mutate
check("(r150) sidecar error: one not-ticked line",
      len(got150) == 1 and got150[0].startswith("TODOS: not ticked (") and "sidecar locked" in got150[0]
      and "dc_project.py todo done" in got150[0], str(got150))

# --- 1.21.4: a glob walks only the folder it names, never worktrees, modules or build caches ---
walk = newrepo()
for rel in ("src/a.py", "src/deep/b.py", "src/c.txt", "other/d.py", "top.py", ".worktrees/w/src/a.py",
            "node_modules/m/x.py", "crate/target/debug/y.py", "crate/target/CACHEDIR.TAG", "crate/z.py"):
    (walk / rel).parent.mkdir(parents=True, exist_ok=True)
    (walk / rel).write_text("x", encoding="utf-8")


def got_of(*entries):
    members, unresolved, escaped = dc_state.expand(list(entries), walk)
    return sorted(members), unresolved, escaped


check("(1.21.4) glob in a folder, any depth", got_of("src/**")[0] == ["src/a.py", "src/c.txt", "src/deep/b.py"], str(got_of("src/**")))
check("(1.21.4) glob below a wildcard folder", got_of("src/*/b.py")[0] == ["src/deep/b.py"], str(got_of("src/*/b.py")))
check("(1.21.4) root glob leaves out worktrees, modules and caches",
      got_of("*.py")[0] == ["crate/z.py", "other/d.py", "src/a.py", "src/deep/b.py", "top.py"], str(got_of("*.py")))
check("(1.21.4) a folder target leaves out the cache below it", got_of("crate")[0] == ["crate/z.py"], str(got_of("crate")))
check("(1.21.4) a cache named itself is still read", "crate/target/debug/y.py" in got_of("crate/target")[0], str(got_of("crate/target")))
check("(1.21.4) nothing there is unresolved", got_of("nothing/**") == ([], ["nothing/**"], []), str(got_of("nothing/**")))
check("(1.21.4) outside stays outside", got_of("../x") == ([], [], ["../x"]) and got_of("../*.py")[1] == ["../*.py"], str(got_of("../x", "../*.py")))

# --- m57: a state write can't break an open fix window -------------------------
import dc_verify  # noqa: E402


def script(root, name, *args, stdin=None):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / name), *args], capture_output=True,
        text=True, env=TEST_ENV, input=stdin, cwd=root, timeout=60,
    )


def rv(root, *args, stdin=None):
    return script(root, "dc_review.py", "--root", str(root), *args, stdin=stdin)


def fix_window():
    """A repository with one confirmed finding, ticketed; no fixer registered yet."""
    d = newrepo()
    (d / ".gitignore").write_text(".agent/\n", encoding="utf-8")
    (d / "tool.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8", newline="\n")
    rows = roadmap(Path(tempfile.mkdtemp(prefix="dcrm-")), [("m1", "add", "tool.py", "active")])
    run(d, "--set", "ROADMAP", "--file", str(rows))
    finding = json.dumps({"severity": "high", "category": "correctness", "file": "tool.py",
                          "line": 2, "symbol": "add", "claim": "add subtracts",
                          "scenario": "add(1, 2) returns -1", "evidence": "    return a - b",
                          "confidence": 0.9, "decision": ""})
    dc_verify.save_record(d / ".agent", dc_verify.TIER_RECORD_PREFIX + "milestone",
                          dc_verify.verify_digest(d), "pass", "v.log", dc_verify.tree_fingerprint(d))
    steps = [rv(d, "config", "--mode", "milestone"),
             rv(d, "packet", "--milestone", "m1", "--depth", "final"),
             rv(d, "run", "--round", "R1", "--role", "critic-a", "--model", "x"),
             rv(d, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin=finding)]
    found = dc_project.load(d / ".agent")["review"]["findings"]
    if not found:
        raise SystemExit("m57 fixture: " + " | ".join(p.stdout + p.stderr for p in steps))
    fid = found[0]["id"]
    steps += [rv(d, "run", "--round", "R1", "--role", "refuter", "--model", "x"),
              rv(d, "adjudicate", "--round", "R1", "--file", "-", stdin=json.dumps(
                  {"id": fid, "verdict": "CONFIRMED", "note": "tool.py:2 subtracts"})),
              rv(d, "decide", "--set", f"{fid}=fix"),
              rv(d, "ticket", "--round", "R1", "--id", fid, "--allow", "tool.py", "--file", "-",
                 stdin="TICKET\n")]
    bad = [p.stdout + p.stderr for p in steps if p.returncode != 0]
    check("(m57) fix window fixture built", not bad, str(bad[:2]))
    return d


def fixer(d):
    return rv(d, "run", "--round", "R1", "--role", "fixer", "--model", "x")


def state_bytes(d):
    return (d / ".agent" / "drainclamp-state.md").read_bytes()


fw = fix_window()
check("(m57) a write works before the fixer", run(fw, "--append-log", "before").returncode == 0)
fixer(fw)
held = state_bytes(fw)
for name, args in (("--append-log", ["--append-log", "during"]), ("--mark", ["--mark", "m1=pending"]),
                   ("--set", ["--set", "ARCH", "--file", str(fw / "tool.py")])):
    w = run(fw, *args)
    check(f"(m57) {name} refused in the fix window, state unchanged",
          w.returncode == 2 and state_bytes(fw) == held, f"rc={w.returncode} {w.stderr.strip()}")
text = run(fw, "--append-log", "during").stderr
check("(m57) refusal names the round, both ways out and where to save",
      "R1" in text and "dc_review.py" in text and "finish --round R1" in text
      and 'abort --round R1 --reason' in text and ".agent/next-steps.md" in text, text)

# DrainClamp's own writes do not go through the state write, so they still run.
(fw / ".agent" / "next-steps.md").write_text("saved\n", encoding="utf-8")
own = [run(fw, "--compact-check", "--host", "claude"), run(fw, "--running", "add", "job"),
       run(fw, "--running", "done", "job"), run(fw, "--pending-question", "set"),
       run(fw, "--pending-question", "clear"),
       script(fw, "dc_session.py", "--resume", str(fw), "--host", "claude", "--session", "s1"),
       script(fw, "dc_install.py", "--compact-hook", stdin=json.dumps({"cwd": str(fw)}))]
# The hook body is --resume-hook-run; plain --resume-hook would install it into the real home.
dc_state.mark_resume(fw)
own.append(script(fw, "dc_install.py", "--resume-hook-run", stdin=json.dumps({"cwd": str(fw)})))
check("(m57) the resume hook prints its capsule in the fix window",
      "DrainClamp resume after /clear" in own[-1].stdout, own[-1].stdout + own[-1].stderr)
# --compact-check answers 2 for "not yet"; that is its verdict, not a failure.
check("(m57) automatic writes run in the fix window",
      own[0].returncode in (0, 2) and all(p.returncode == 0 for p in own[1:])
      and not any("Traceback" in p.stderr for p in own) and state_bytes(fw) == held,
      str([(p.returncode, p.stderr.strip()[:200]) for p in own]))
scoped = rv(fw, "scope", "--round", "R1")
check("(m57) scope is ok after all of that", scoped.returncode == 0, scoped.stdout + scoped.stderr)
check("(m57) still refused after scope, until the round closes",
      run(fw, "--append-log", "after scope").returncode == 2)
ab = rv(fw, "abort", "--round", "R1", "--reason", "test abort")
w = run(fw, "--append-log", "after abort")
check("(m57) a write works after abort", "aborted" in ab.stdout and w.returncode == 0,
      ab.stdout + ab.stderr + w.stderr)

# Shapes the sidecar can take, edited by hand.
fw = fix_window()
fixer(fw)
side = fw / ".agent" / "drainclamp-project.json"
good = side.read_text(encoding="utf-8")


def writes_with(change):
    data = json.loads(good)
    change(data["review"]["rounds"][0])
    side.write_text(json.dumps(data), encoding="utf-8")
    return run(fw, "--append-log", "shape").returncode


check("(m57) a finished round does not block", writes_with(lambda r: r.update(finished="2026-01-01")) == 0)
check("(m57) a new fix batch with no fixer yet does not block",
      writes_with(lambda r: r["fix"].update(runs_at=len(r["runs"]))) == 0)
check("(m57) a ticket with no guard does not block", writes_with(lambda r: r["fix"].pop("guard")) == 0)
for name, raw in (("garbage", b"{not json"), ("not text", b"\xff\xfe\x00"), ("a list", b"[]"),
                  ("review a number", b'{"review": 5}'), ("rounds a string", b'{"review": {"rounds": "x"}}'),
                  ("odd round", b'{"review": {"rounds": [1, {"fix": {"guard": "g", "runs_at": 0}, "runs": [1]}]}}')):
    side.write_bytes(raw)
    w = run(fw, "--append-log", "unreadable")
    check(f"(m57) sidecar {name}: the write is not blocked", w.returncode == 0, w.stderr.strip()[-300:])
side.unlink()
check("(m57) no sidecar: the write is not blocked", run(fw, "--append-log", "none").returncode == 0)

# -- m57 c2: --set never drops roadmap rows or decisions silently ------------
def decisions_file(root, lines):
    p = root / "dec.md"
    p.write_bytes("".join(ln + "\n" for ln in lines).encode("utf-8"))
    return p


def set_dec(root, lines, *extra):
    return run(root, "--set", "DECISIONS", "--file", str(decisions_file(root, lines)), *extra)


def refused(name, root, proc, held, *texts):
    check(name, proc.returncode == 2 and state_bytes(root) == held
          and all(t in proc.stderr for t in texts), f"rc={proc.returncode} {proc.stdout}{proc.stderr.strip()}")


keep = newrepo()
many = [f"- choice d{n:03d} -> yes (user)" for n in range(1, 110)]
check("(m57 c2) 109 decisions saved", set_dec(keep, many).returncode == 0)
held = state_bytes(keep)
stale = ["- choice from an old session -> no (user)"]
refused("(m57 c2) a stale file with none of the 109 is refused, state unchanged", keep, set_dec(keep, stale), held,
        "109", "SHOWING 5/109", "d001", "d005", "stale", "--allow-drop 109")
check("(m57 c2) the list stops after the first few", "d006" not in set_dec(keep, stale).stderr)
refused("(m57 c2) a stale file with some of them is refused", keep, set_dec(keep, many[:100]), held,
        "lose 9 ", "d101", "--allow-drop 9")
check("(m57 c2) a kept line is not listed as lost", "d100" not in set_dec(keep, many[:100]).stderr)
for wrong in ("8", "10", "0"):
    refused(f"(m57 c2) --allow-drop {wrong} when 9 would be lost is refused with the real number", keep,
            set_dec(keep, many[:100], "--allow-drop", wrong), held, "lose 9 ", "--allow-drop 9")
edited = ["- choice d001 -> yes, always (user)"] + many[1:]
refused("(m57 c2) an edited line counts as one dropped", keep, set_dec(keep, edited), held,
        "lose 1 ", "d001", "edited line counts", "--allow-drop 1")
refused("(m57 c2) --allow-drop when nothing is lost is refused", keep,
        set_dec(keep, many, "--allow-drop", "2"), held, "lose 0 ")
for name, args in (("ARCH", ["--set", "ARCH", "--file", str(keep / "dec.md")]),
                   ("VERIFY", ["--set", "VERIFY", "--file", str(keep / "dec.md")]),
                   ("--append-log", ["--append-log", "x"]), ("--mark", ["--mark", "m1=done"]),
                   ("--supersede", ["--supersede", "1", "--by", "2"]), ("no write", ["--show"])):
    w = run(keep, *args, "--allow-drop", "1")
    check(f"(m57 c2) --allow-drop with {name} is an error",
          w.returncode == 2 and "--allow-drop goes with" in w.stderr and state_bytes(keep) == held, w.stderr.strip())
w = run(keep, "--supersede", "1", "--by", "2")
check("(m57 c2) --supersede needs no flag", w.returncode == 0, w.stderr)
w = set_dec(keep, many + ["- added -> yes (user)"])
check("(m57 c2) a file from before the --supersede loses that line", w.returncode == 2 and "lose 1 " in w.stderr,
      w.stderr)
now = dc_state.State.parse(state_bytes(keep).decode("utf-8")).sections["DECISIONS"].split("\n")
w = set_dec(keep, now[:100], "--allow-drop", "9")
check("(m57 c2) the exact number lets it through", w.returncode == 0 and "d101" not in
      state_bytes(keep).decode("utf-8"), w.stderr)
w = set_dec(keep, now[:100] + ["- added -> yes (user)"])
check("(m57 c2) adding lines needs no flag", w.returncode == 0, w.stderr)

twice = newrepo()
long_line = "- " + "long " * 30 + "tail (user)"
set_dec(twice, [many[0], many[0], long_line])
held = state_bytes(twice)
refused("(m57 c2) a line twice on disk and once in the file is one dropped", twice,
        set_dec(twice, [many[0], long_line]), held, "lose 1 ", "d001")
w = set_dec(twice, [many[0], many[0]])
check("(m57 c2) a long lost line is cut to 80 characters",
      w.returncode == 2 and long_line[:77] + "..." in w.stderr and "tail" not in w.stderr, w.stderr)

blank = newrepo()
set_dec(blank, ["no open questions"])
w = set_dec(blank, many[:2])
check("(m57 c2) replacing the 'no open questions' line needs no flag", w.returncode == 0, w.stderr)

rows_all = [("m1", "one", "a.py", "done"), ("m2", "two", "b.py", "active"), ("m3", "three", "c.py", "pending")]
kr = newrepo()


def set_rows(rows, *extra):
    return run(kr, "--set", "ROADMAP", "--file", str(roadmap(kr, rows)), *extra)


check("(m57 c2) roadmap saved", set_rows(rows_all).returncode == 0)
held = state_bytes(kr)
refused("(m57 c2) a roadmap file with none of the rows is refused", kr,
        set_rows([("m9", "old", "z.py", "pending")]), held, "lose 3 ", "m1, m2, m3", "stale", "--allow-drop 3")
refused("(m57 c2) a roadmap file with some of the rows is refused", kr, set_rows(rows_all[:1]), held,
        "lose 2 ", "m2, m3", "--allow-drop 2")
refused("(m57 c2) a wrong N for rows is refused with the real number", kr,
        set_rows(rows_all[:1], "--allow-drop", "3"), held, "lose 2 ", "--allow-drop 2")
w = set_rows([("m3", "three", "c.py", "pending"), ("m1", "renamed goal", "a.py", "done"), rows_all[1],
              ("m4", "four", "d.py", "pending")])
check("(m57 c2) adding, reordering and rewording rows needs no flag", w.returncode == 0, w.stderr)
check("(m57 c2) --mark and --close need no flag",
      run(kr, "--mark", "m3=active").returncode == 0 and run(kr, "--close", "m2").returncode == 0)
w = set_rows(rows_all[:2], "--allow-drop", "2")
check("(m57 c2) the exact number of rows lets it through",
      w.returncode == 0 and "| m4 |" not in state_bytes(kr).decode("utf-8"), w.stderr)

# --- a check that never ran, or a damaged records file, is never a pass ------
import dc_review  # noqa: E402

nr_rows = [("m1", "one", "tool.py", "active"), ("m2", "two", "b.py", "pending"),
           ("m3", "three", "c.py", "done")]


def nr_file(rows):
    return str(roadmap(Path(tempfile.mkdtemp(prefix="dcrm-")), rows))  # outside the tree


def nr_repo():
    d = newrepo()
    (d / ".gitignore").write_text(".agent/\n", encoding="utf-8")
    (d / "tool.py").write_text("x = 1\n", encoding="utf-8")
    run(d, "--set", "ROADMAP", "--file", nr_file(nr_rows))
    return d


def put(d, **found):
    """Tier records for the current tree: name=(status, step), the steps 2 s apart."""
    tree, cfg = dc_verify.tree_fingerprint(d), dc_verify.verify_digest(d)
    data = {f"tier:{t}": {"status": status, "digest": cfg, "tree": None if status == "not-run" else tree,
                          "when": f"2026-01-01T00:00:{step * 2:02d}+00:00"}
            for t, (status, step) in found.items()}
    (d / ".agent" / dc_verify.RECORDS_NAME).write_text(json.dumps(data), encoding="utf-8")


def writes(d):
    done = [("m1", "one", "tool.py", "done"), *nr_rows[1:]]
    return (("--mark", ("--mark", "m1=done")), ("--close", ("--close", "m1")),
            ("--set ROADMAP", ("--set", "ROADMAP", "--file", nr_file(done))))


def all_hold(label, d, line):
    for tiers in (("final", "milestone", "fast"), ("final", "milestone")):
        try:
            got = dc_review.tier_record(d, tiers)
        except OSError as exc:
            got = repr(exc)
        check(f"{label}: no tier record vouches ({len(tiers)} tiers)", got == (None, line), str(got))
    p = rv(d, "packet", "--milestone", "m1")
    check(f"{label}: the packet refuses and says why",
          p.returncode != 0 and f"REVIEW GATE3-RED: {line}. Nothing reviewed." in p.stdout,
          p.stdout[-300:] + p.stderr[-300:])
    for name, args in writes(d):
        before = state_bytes(d)
        w = run(d, *args)
        check(f"{label}: {name} to done is refused and writes nothing",
              w.returncode != 0 and line in w.stdout + w.stderr and state_bytes(d) == before,
              (w.stdout + w.stderr)[-300:])


damaged = f"DAMAGED RECORDS: .agent/{dc_verify.RECORDS_NAME} "
way_out = "; move that file away, then run the tier again"
final_line = "NOT RUN: the final check never ran; run dc_verify.py --tier final again"
ms_line = "NOT RUN: the milestone check never ran; run dc_verify.py --tier milestone again"

nh = nr_repo()
(nh / "tool.py").write_text("x = 2\n", encoding="utf-8")
put(nh, milestone=("pass", 1), final=("not-run", 2))
all_hold("older pass, then not run", nh, final_line)
put(nh, milestone=("not-run", 1), fast=("pass", 2))
all_hold("a lower tier passes later", nh, ms_line)

w = run(nh, "--mark", "m2=active")
check("under a hold a row may still move to active", w.returncode == 0, w.stderr)
w = run(nh, "--mark", "m2=pending")
check("under a hold a row may still move to pending", w.returncode == 0, w.stderr)
w = run(nh, "--set", "ROADMAP", "--file", nr_file(nr_rows))
check("under a hold a row already done stays free", w.returncode == 0, w.stderr)

check("review mode on for the hold", rv(nh, "config", "--mode", "milestone").returncode == 0)
all_hold("review mode on", nh, ms_line)
check("review mode off again", rv(nh, "config", "--mode", "off").returncode == 0)

records_file = nh / ".agent" / dc_verify.RECORDS_NAME
records_file.write_text("{", encoding="utf-8")
all_hold("damaged records file", nh, f"{damaged}is not JSON or UTF-8{way_out}")
records_file.unlink()
records_file.mkdir()
all_hold("unopenable records file", nh, f"{damaged}can't be opened{way_out}")
records_file.rmdir()

put(nh, milestone=("not-run", 1), final=("not-run", 2))
sk = rv(nh, "skip", "--milestone", "m1", "--reason", "small")
rounds = json.loads((nh / ".agent" / "drainclamp-project.json").read_text(encoding="utf-8"))["review"]["rounds"]
check("a skip under a hold is recorded as not checked",
      sk.returncode == 0 and rounds[-1]["gate3"] == "not checked", sk.stdout + sk.stderr)
p = rv(nh, "packet", "--milestone", "m1", "--no-gate3", "the user's reason")
check("--no-gate3 still builds the packet, marked skipped",
      p.returncode == 0 and "GATE3-RED" not in p.stdout, p.stdout[-300:] + p.stderr[-300:])

# after a real pass every reader goes on; with no records file they behave as before
for label, recs in (("after a real pass", {"milestone": ("not-run", 1), "final": ("pass", 2)}),
                    ("no records file", None)):
    for name, args in (("--mark", 0), ("--close", 1), ("--set ROADMAP", 2)):
        d = nr_repo()
        (d / "tool.py").write_text("x = 2\n", encoding="utf-8")
        if recs:
            put(d, **recs)
        w = run(d, *writes(d)[args][1])
        check(f"{label}: {name} to done goes on",
              w.returncode == 0 and "| m1 | one | tool.py | done |" in state_bytes(d).decode("utf-8"),
              (w.stdout + w.stderr)[-300:])
    got = dc_review.tier_record(d)
    p = rv(d, "packet", "--milestone", "m1")
    if recs:
        check(f"{label}: the final record vouches", (got[0] or "").startswith("final PASS "), str(got))
        check(f"{label}: the packet goes on", p.returncode == 0 and "GATE3-RED" not in p.stdout,
              p.stdout[-300:] + p.stderr[-300:])
    else:
        check(f"{label}: tier_record says no record", got == (None, "no record"), str(got))
        check(f"{label}: the packet says what it said before",
              "REVIEW GATE3-RED: no passing `dc_verify.py --tier milestone`" in p.stdout,
              p.stdout[-300:] + p.stderr[-300:])

suites = len(list(Path(__file__).parent.glob("t_*.py")))
check("the README counts the test suites",
      f"{suites} test suites" in (SCRIPTS.parents[2] / "README.md").read_text(encoding="utf-8"), str(suites))

print()
print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
