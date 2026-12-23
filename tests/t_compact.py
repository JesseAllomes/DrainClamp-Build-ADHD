"""G8: dc_state --compact-check conditions, agent records, and the opt-in idle hook."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
fails = []
TEST_ENV = dict(os.environ)
TEST_ENV["DRAINCLAMP_HOME"] = tempfile.mkdtemp(prefix="dccompact-registry-")
# m47: in-process mark_resume must never write a session marker into the real home
os.environ.pop("CLAUDE_PID", None)
TEST_ENV.pop("CLAUDE_PID", None)
os.environ["DRAINCLAMP_HOME"] = TEST_ENV["DRAINCLAMP_HOME"]


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


def py(script, *args, stdin=None, env=None):
    return subprocess.run([sys.executable, "-B", str(SCRIPTS / script), *args],
                          capture_output=True, text=True, input=stdin, env=env or TEST_ENV)


def st(root, *args):
    return py("dc_state.py", "--root", str(root), *args)


def verdict(root):
    r = st(root, "--compact-check")
    return r.returncode, r.stdout.strip()


def newrepo():
    d = Path(tempfile.mkdtemp(prefix="dccp-"))
    subprocess.run(["git", "init", "-q"], cwd=d, capture_output=True)
    return d


def touch_future(path, secs=5):
    t = time.time() + secs
    os.utime(path, (t, t))


# --- state file ------------------------------------------------------------
repo = newrepo()
rc, out = verdict(repo)
check("no state file: not safe", rc != 0 and out == "Clear: not yet: state file not saved", out)

st(repo, "--append-log", "first step done")
rc, out = verdict(repo)
check("saved state, clean tree: safe, not required yet",
      rc == 0 and out == "Clear: Safe - Not required yet (overlap unknown: no next milestone)", out)
r = st(repo, "--compact-check", "--context-high")
check("context high: safe, recommended",
      r.returncode == 0 and r.stdout.strip() == "Clear: Safe - Recommended (context high)", r.stdout)
sys.path.insert(0, str(SCRIPTS))
import dc_state  # noqa: E402
check("PURGE verdict: recommended", dc_state.advice_of("PURGE (overlap 12%)") == (True, "overlap 12%"))
check("COMPLETE verdict: recommended",
      dc_state.advice_of("COMPLETE (3/3 milestones done)") == (True, "3/3 milestones done"))
check("HOLD verdict: not required yet",
      dc_state.compact_line(True, "", dc_state.advice_of("HOLD (chunk overlap 80%)"))
      == "Clear: Safe - Not required yet (chunk overlap 80%)")
check("unsafe line ignores advice",
      dc_state.compact_line(False, "lock held", (True, "x")) == "Clear: not yet: lock held")
check("output is exactly one line", len(st(repo, "--compact-check").stdout.splitlines()) == 1)

cap = repo / ".agent" / "drainclamp-resume.md"
good = cap.read_text(encoding="utf-8")
cap.write_text(good.replace("Generation: ", "Generation: 9"), encoding="utf-8")
rc, out = verdict(repo)
check("capsule behind state: not safe", rc != 0 and "generation" in out, out)
cap.write_text(good, encoding="utf-8")

lock = repo / ".agent" / ".dc.lock"
lock.write_text("{}", encoding="utf-8")
rc, out = verdict(repo)
check("lock held: not safe", rc != 0 and "lock held" in out, out)
lock.unlink()

(repo / ".agent" / "drainclamp-state.md").write_text("not a state file\n", encoding="utf-8")
rc, out = verdict(repo)
check("unparseable state: not safe", rc != 0 and "does not parse" in out, out)

# --- edits vs log ------------------------------------------------------------
repo = newrepo()
st(repo, "--append-log", "baseline")
for n in ("a.txt", "b.txt"):
    (repo / n).write_text("x\n", encoding="utf-8")
    touch_future(repo / n)
rc, out = verdict(repo)
check("2 untracked edits after log: not safe",
      rc != 0 and out == "Clear: not yet: 2 edited files not logged", out)
(repo / "b.txt").unlink()
rc, out = verdict(repo)
check("1 edit: singular reason", out == "Clear: not yet: 1 edited file not logged", out)
st(repo, "--append-log", "logged a")
os.utime(repo / "a.txt", (time.time() - 60, time.time() - 60))
rc, out = verdict(repo)
check("edit older than log: safe", rc == 0, out)
(repo / ".agent" / "scratch.txt").write_text("n\n", encoding="utf-8")
touch_future(repo / ".agent" / "scratch.txt")
rc, out = verdict(repo)
check(".agent files ignored", rc == 0, out)

subprocess.run(["git", "add", "a.txt"], cwd=repo, capture_output=True)
subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-qm", "c"],
               cwd=repo, capture_output=True)
touch_future(repo / "a.txt")
rc, out = verdict(repo)
check("committed-since-log edit: not safe", rc != 0 and "not logged" in out, out)

# --- t17: a chunk tick is the save mid-milestone -------------------------------
from datetime import datetime, timezone  # noqa: E402

repo = newrepo()
st(repo, "--append-log", "baseline")
(repo / "a.txt").write_text("x\n", encoding="utf-8")
touch_future(repo / "a.txt", 5)
rc, out = verdict(repo)
check("t17: edit after the log, no tick: not safe", rc != 0 and "not logged" in out, out)
tick = datetime.fromtimestamp(time.time() + 10, timezone.utc).isoformat(timespec="seconds")
(repo / ".agent" / "drainclamp-project.json").write_text(json.dumps(
    {"chunks": {"m1": [{"id": "c1", "done": True, "done_at": tick, "note": "step one"}]}}),
    encoding="utf-8")
rc, out = verdict(repo)
check("t17: chunk ticked after the edit: safe", rc == 0, out)
touch_future(repo / "a.txt", 20)
rc, out = verdict(repo)
check("t17: edit after the tick: not safe", rc != 0 and "not logged" in out, out)

# --- m47: a safe verdict needs a note on the last finished chunk ----------------
repo = newrepo()
st(repo, "--append-log", "baseline")
side = repo / ".agent" / "drainclamp-project.json"
early = datetime.fromtimestamp(time.time() - 60, timezone.utc).isoformat(timespec="seconds")
late = datetime.fromtimestamp(time.time() + 10, timezone.utc).isoformat(timespec="seconds")


def last_note(note):
    side.write_text(json.dumps({"chunks": {"m1": [
        {"id": "c1", "done": True, "done_at": early, "note": "first"},
        {"id": "c2", "done": True, "done_at": late, "note": note},
        {"id": "c3", "done": False, "note": ""}]}}), encoding="utf-8")
    return verdict(repo)


rc, out = last_note("")
check("m47: last finished chunk with no note: not safe",
      rc != 0 and out == "Clear: not yet: last finished chunk m1/c2 has no note", out)
rc, out = last_note("fc06e4f")
check("m47: a commit hash alone is not a note", rc != 0 and "has no note" in out, out)
rc, out = last_note("fc06e4f: ")
check("m47: hash and separator alone is not a note", rc != 0 and "has no note" in out, out)
rc, out = last_note("fc06e4f: parser split")
check("m47: hash plus text is a note: safe", rc == 0, out)
side.write_text(json.dumps({"chunks": {"m1": [{"id": "c1", "done": False}]}}), encoding="utf-8")
rc, out = verdict(repo)
check("m47: no finished chunk: rule skipped", rc == 0, out)

# --- Gate 6 ------------------------------------------------------------------
repo = newrepo()
st(repo, "--append-log", "baseline")
side = repo / ".agent" / "drainclamp-project.json"


def sidecar(review):
    side.write_text(json.dumps({"schema": 1, "review": review}), encoding="utf-8")


sidecar({"rounds": [{"id": "R1", "milestone": "M1"}], "findings": []})
rc, out = verdict(repo)
check("open review round: not safe", rc != 0 and out == "Clear: not yet: Gate 6 round open", out)
sidecar({"rounds": [{"id": "R1", "milestone": "M1", "finished": "2026-01-01T00:00:00+00:00"}],
         "findings": [{"id": "F1", "status": "fixing"}]})
rc, out = verdict(repo)
check("fix in flight: not safe", rc != 0 and "Gate 6 fix" in out, out)
sidecar({"rounds": [{"id": "R1", "milestone": "M1", "finished": "2026-01-01T00:00:00+00:00"},
                    {"id": "R2", "aborted": True}],
         "findings": [{"id": "F1", "status": "fixed"}]})
rc, out = verdict(repo)
check("finished/aborted rounds, fixed finding: safe", rc == 0, out)

# --- agent records -----------------------------------------------------------
r = st(repo, "--running", "add", "build-x")
check("--running add", r.returncode == 0, r.stderr.strip())
rc, out = verdict(repo)
check("background work running: not safe",
      rc != 0 and out == "Clear: not yet: background work running: build-x", out)
st(repo, "--running", "add", "build-x")
st(repo, "--running", "done", "build-x")
rc, out = verdict(repo)
check("running done (add twice is idempotent): safe", rc == 0, out)
st(repo, "--pending-question", "set")
rc, out = verdict(repo)
check("pending question: not safe", rc != 0 and out == "Clear: not yet: question to the user pending", out)
st(repo, "--pending-question", "clear")
rc, out = verdict(repo)
check("question cleared: safe", rc == 0, out)
check("bad --running verb refused", st(repo, "--running", "stop", "x").returncode != 0)

# --- hook install ------------------------------------------------------------
home = Path(tempfile.mkdtemp(prefix="dchome-"))
cfg = home / ".claude" / "settings.json"
env = dict(TEST_ENV)
env.pop("CLAUDE_CONFIG_DIR", None)


def inst(*args):
    return py("dc_install.py", "--home", str(home), *args, env=env)


def ours(data):
    return [g for g in data.get("hooks", {}).get("Notification", [])
            if "--compact-hook" in json.dumps(g)]


r = inst("--compact-reminder", "off")
check("off with no settings file: no-op, no file created",
      r.returncode == 0 and not cfg.exists(), r.stdout + r.stderr)
cfg.parent.mkdir(parents=True)
other = {"model": "x-model", "permissions": {"allow": ["Bash(ls)"]},
         "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}],
                   "Notification": [{"matcher": "permission_prompt",
                                     "hooks": [{"type": "command", "command": "echo perm"}]}]}}
cfg.write_text(json.dumps(other), encoding="utf-8")
r = inst("--compact-reminder")
data = json.loads(cfg.read_text(encoding="utf-8"))
check("on installs one idle_prompt hook", r.returncode == 0 and len(ours(data)) == 1
      and ours(data)[0]["matcher"] == "idle_prompt", r.stdout + r.stderr)
check("on keeps every other key", data["model"] == "x-model" and data["permissions"] == other["permissions"]
      and data["hooks"]["Stop"] == other["hooks"]["Stop"]
      and other["hooks"]["Notification"][0] in data["hooks"]["Notification"])
check("install output states the idle delay", "60 seconds" in r.stdout, r.stdout)
check("hook never runs /compact", "/compact" not in cfg.read_text(encoding="utf-8"))
first = cfg.read_text(encoding="utf-8")
r = inst("--compact-reminder", "on")
check("on twice is idempotent", cfg.read_text(encoding="utf-8") == first and "already on" in r.stdout, r.stdout)
r = inst("--compact-reminder", "off")
data = json.loads(cfg.read_text(encoding="utf-8"))
check("off removes only ours", not ours(data)
      and data["hooks"]["Notification"] == other["hooks"]["Notification"]
      and data["hooks"]["Stop"] == other["hooks"]["Stop"], r.stdout)
r = inst("--compact-reminder", "off")
check("off twice is idempotent",
      "already off" in r.stdout and json.loads(cfg.read_text(encoding="utf-8")) == data)
cfg.write_text(json.dumps({"model": "x-model"}), encoding="utf-8")
inst("--compact-reminder", "on")
inst("--compact-reminder", "off")
check("off prunes the hooks key it created", json.loads(cfg.read_text(encoding="utf-8")) == {"model": "x-model"})
cfg.write_text("{broken", encoding="utf-8")
r = inst("--compact-reminder", "on")
check("invalid settings JSON refused, left as is",
      r.returncode != 0 and cfg.read_text(encoding="utf-8") == "{broken")
for body146, why140 in (("[]", "is not a JSON object"),
                        ('{"hooks": []}', "`hooks` is not an object"),
                        ('{"hooks": {"Notification": {}}}', "`hooks.Notification` is not a list")):
    cfg.write_text(body146, encoding="utf-8")
    r = inst("--compact-reminder", "on")
    check(f"(r140) refused, left as is: {body146}",
          r.returncode != 0 and why140 in (r.stdout + r.stderr)
          and cfg.read_text(encoding="utf-8") == body146, r.stdout + r.stderr)
cfg.write_text("{broken", encoding="utf-8")

# --- hook body ---------------------------------------------------------------
repo = newrepo()
st(repo, "--append-log", "baseline")
r = py("dc_install.py", "--compact-hook", stdin=json.dumps({"cwd": str(repo)}))
seq = json.loads(r.stdout)["terminalSequence"] if r.stdout.strip() else ""
check("hook body notifies when safe", r.returncode == 0 and "safe to compact" in seq, r.stdout + r.stderr)
st(repo, "--pending-question", "set")
r = py("dc_install.py", "--compact-hook", stdin=json.dumps({"cwd": str(repo)}))
check("hook body silent when not safe", r.returncode == 0 and not r.stdout.strip(), r.stdout)
r = py("dc_install.py", "--compact-hook", stdin="")
check("hook body without a project is a quiet no-op", r.returncode == 0 and not r.stdout.strip())

# --- m47: SessionStart(clear) resume hook --------------------------------------
def resume_groups(data):
    return [g for g in data.get("hooks", {}).get("SessionStart", [])
            if "--resume-hook-run" in json.dumps(g)]


foreign_start = {"matcher": "startup", "hooks": [{"type": "command", "command": "echo start"}]}
cfg.write_text(json.dumps({"model": "x-model", "hooks": {"SessionStart": [foreign_start]}}), encoding="utf-8")
inst("--compact-reminder", "on")
r = inst("--resume-hook")
data = json.loads(cfg.read_text(encoding="utf-8"))
check("m47: --resume-hook installs one SessionStart(clear) group", r.returncode == 0
      and len(resume_groups(data)) == 1 and resume_groups(data)[0]["matcher"] == "clear", r.stdout + r.stderr)
check("m47: resume hook keeps foreign SessionStart and our Notification hook",
      foreign_start in data["hooks"]["SessionStart"] and len(ours(data)) == 1)
first = cfg.read_text(encoding="utf-8")
r = inst("--resume-hook", "on")
check("m47: resume hook on twice is idempotent",
      cfg.read_text(encoding="utf-8") == first and "already on" in r.stdout, r.stdout)
r = inst("--resume-hook", "off")
data = json.loads(cfg.read_text(encoding="utf-8"))
check("m47: resume hook off removes only ours", not resume_groups(data)
      and data["hooks"]["SessionStart"] == [foreign_start] and len(ours(data)) == 1, r.stdout)
r = inst("--resume-hook", "off")
check("m47: resume hook off twice is idempotent", "already off" in r.stdout, r.stdout)
r = inst("--resume-hook", "on", "--dry-run")
check("m47: resume hook dry run writes nothing",
      "DRY-RUN" in r.stdout and not resume_groups(json.loads(cfg.read_text(encoding="utf-8"))), r.stdout)

repo = newrepo()
st(repo, "--append-log", "baseline")
hook_env = dict(TEST_ENV)
hook_env.pop("CLAUDE_PROJECT_DIR", None)


def run_hook(stdin):
    return py("dc_install.py", "--resume-hook-run", stdin=stdin, env=hook_env)


r = run_hook(json.dumps({"cwd": str(repo), "source": "clear"}))
check("m47: no marker: hook prints nothing", r.returncode == 0 and not r.stdout.strip(), r.stdout + r.stderr)
dc_state.mark_resume(repo)
r = run_hook(json.dumps({"cwd": str(repo / ".agent"), "source": "clear"}))
check("m47: fresh marker: hook prints the capsule and the resume instruction", r.returncode == 0
      and "DRAINCLAMP NEXT:" in r.stdout and "On the user's first message" in r.stdout
      and "dc_session.py\" --resume" in r.stdout and len(r.stdout) < 10000, r.stdout + r.stderr)
check("m47: the marker is used once", not (repo / ".agent" / "drainclamp-resume.json").exists())
r = run_hook(json.dumps({"cwd": str(repo), "source": "clear"}))
check("m47: second /clear prints nothing", r.returncode == 0 and not r.stdout.strip(), r.stdout)
(repo / ".agent" / "drainclamp-resume.json").write_text(
    json.dumps({"schema": 1, "at": "2020-01-01T00:00:00+00:00", "root": "x"}), encoding="utf-8")
r = run_hook(json.dumps({"cwd": str(repo), "source": "clear"}))
check("m47: stale marker prints nothing", r.returncode == 0 and not r.stdout.strip(), r.stdout)
for bad in ("", "{bad", json.dumps({"cwd": str(Path(tempfile.mkdtemp()))})):
    r = run_hook(bad)
    check(f"m47: hook quiet no-op on {bad[:12]!r}", r.returncode == 0 and not r.stdout.strip(),
          r.stdout + r.stderr)

# --- m47/c6: a session marker resumes a --root project from any folder -----------
sess_home = Path(tempfile.mkdtemp(prefix="dcsess-"))
far = newrepo()
st(far, "--append-log", "baseline")
pid_env = dict(TEST_ENV, DRAINCLAMP_HOME=str(sess_home), CLAUDE_PID="424242")
pid_env.pop("CLAUDE_PROJECT_DIR", None)
r = subprocess.run([sys.executable, "-B", "-c",
                    "import sys, pathlib; sys.path.insert(0, sys.argv[1]); import dc_state; "
                    "dc_state.mark_resume(pathlib.Path(sys.argv[2]))", str(SCRIPTS), str(far)],
                   capture_output=True, text=True, env=pid_env)
smark = sess_home / "resume" / "424242.json"
check("c6: mark_resume under Claude Code also writes the session marker",
      r.returncode == 0 and smark.is_file() and (far / ".agent" / "drainclamp-resume.json").is_file(),
      r.stderr)
elsewhere = Path(tempfile.mkdtemp(prefix="dcelse-"))
other_env = dict(pid_env, CLAUDE_PID="777")
r = py("dc_install.py", "--resume-hook-run", stdin=json.dumps({"cwd": str(elsewhere)}), env=other_env)
check("c6: another Claude process does not pick up the marker",
      r.returncode == 0 and not r.stdout.strip() and smark.is_file(), r.stdout + r.stderr)
r = py("dc_install.py", "--resume-hook-run", stdin=json.dumps({"cwd": str(elsewhere)}), env=pid_env)
check("c6: same Claude process resumes the marked project from another folder",
      r.returncode == 0 and "DRAINCLAMP NEXT: " + far.name in r.stdout
      and far.resolve().as_posix() in r.stdout, r.stdout + r.stderr)
check("c6: both markers are used up", not smark.exists()
      and not (far / ".agent" / "drainclamp-resume.json").exists())
log = json.loads((sess_home / "resume-hook.log").read_text(encoding="utf-8"))
check("c6: the hook logs its last match", log.get("matched") == "session" and "424242" in log.get("pids", []),
      str(log))
r = py("dc_install.py", "--resume-hook-run", stdin=json.dumps({"cwd": str(elsewhere)}), env=pid_env)
check("c6: second /clear prints nothing", r.returncode == 0 and not r.stdout.strip(), r.stdout)

# r146: a symlinked settings.json stays a link; the target gets the hook
saved146 = cfg.read_text(encoding="utf-8") if cfg.exists() else None
real146 = home / "dotfiles-settings.json"
real146.write_text("{}", encoding="utf-8")
if cfg.exists():
    cfg.unlink()
try:
    os.symlink(real146, cfg)
    linked = True
except (OSError, NotImplementedError):
    linked = False
    print("SKIP  (r146) symlinks not available here")
if linked:
    inst("--compact-reminder", "on")
    check("(r146) settings.json is still a symlink", cfg.is_symlink())
    check("(r146) the link target got the hook", "--compact-hook" in real146.read_text(encoding="utf-8"))
    cfg.unlink()
if saved146 is not None:
    cfg.write_text(saved146, encoding="utf-8")

# r156: an unlogged deletion of a tracked file is not safe; a logged one is
repo156 = newrepo()
(repo156 / "sub").mkdir()
(repo156 / "sub" / "gone.txt").write_text("g\n", encoding="utf-8")
subprocess.run(["git", "add", "sub/gone.txt"], cwd=repo156, capture_output=True)
subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "init"],
               cwd=repo156, capture_output=True)
st(repo156, "--append-log", "baseline")
(repo156 / "sub" / "gone.txt").unlink()
touch_future(repo156 / "sub")
rc, out = verdict(repo156)
check("(r156) unlogged tracked deletion: not safe",
      rc != 0 and out == "Clear: not yet: 1 edited file not logged", out)
st(repo156, "--append-log", "logged the deletion")
os.utime(repo156 / "sub", (time.time() - 60, time.time() - 60))
rc, out = verdict(repo156)
check("(r156) deletion older than the log: safe", rc == 0, out)

print("FAILURES: " + (", ".join(fails) if fails else "none"))
sys.exit(1 if fails else 0)
