"""The home guard: suites get a throwaway home, and a change to the real one fails them."""
import home_guard  # noqa: F401  first, before anything can look up the home folder
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TESTS = Path(__file__).resolve().parent
INSTALL = TESTS.parent / "skills" / "drainclamp-build-adhd" / "scripts" / "dc_install.py"
fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + str(detail) if detail else ''}")
    if not cond:
        fails.append(name)


tmp = Path(tempfile.mkdtemp(prefix="dchometest-"))
HOOK = f"import subprocess, sys\nsubprocess.run([sys.executable, '-B', {str(INSTALL)!r}, '--resume-hook', 'on'], check=True)\n"


def suite(name, body, guarded=True):
    """Run a made-up suite against a made-up real home. (exit code, output, that home)."""
    real = tmp / name
    (real / ".claude").mkdir(parents=True)
    (real / ".claude" / "settings.json").write_bytes(b'{"theme": "dark"}\n')
    (real / ".drainclamp").mkdir()
    (real / ".drainclamp" / "config.json").write_bytes(b"{}\n")
    (real / ".drainclamp" / "projects.json").write_bytes(b'{"projects": []}\n')
    script = tmp / f"{name}.py"
    script.write_bytes((("import home_guard\n" if guarded else "") + "import os\nfrom pathlib import Path\n"
                        f"real = Path({str(real)!r})\n" + body + "\nprint('FAILURES: none')\n").encode("utf-8"))
    env = {**os.environ, "PYTHONPATH": str(TESTS), "DC_REAL_HOME": str(real),
           "HOME": str(real), "USERPROFILE": str(real)}
    p = subprocess.run([sys.executable, "-B", str(script)], capture_output=True, text=True, env=env, timeout=60)
    return p.returncode, p.stdout + p.stderr, real


def settings(real):
    return json.loads((real / ".claude" / "settings.json").read_text(encoding="utf-8"))


rc, out, real = suite("unguarded", HOOK, guarded=False)
check("without the guard an installer run changes the home it finds", "hooks" in settings(real), out)
rc, out, real = suite("guarded", HOOK)
check("with the guard the same run leaves the real settings alone", rc == 0 and settings(real) == {"theme": "dark"}, out)
rc, out, real = suite("where", "import subprocess\nprint(Path.home() != real, os.path.expanduser('~') == str(Path.home()),"
                      "\n      subprocess.run(['git', 'config', '--global', 'user.name'], capture_output=True, text=True).stdout.strip())")
check("home, ~ and git's global config are the suite's own", rc == 0 and "True True t" in out, out)


def left(name, names, fixtures=False):
    """Which of `names`, set by the caller, a suite still sees."""
    saved = dict(os.environ)
    os.environ.pop("DC_FIXTURES", None)
    os.environ.update({k: str(tmp / f"{name}-{k}") for k in names})
    if fixtures:
        os.environ["DC_FIXTURES"] = str(tmp / "fixtures")
    try:
        rc, out, _ = suite(name, f"print('left:', [k for k in {names!r} if k in os.environ])")
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return rc, out


OWN = ["DRAINCLAMP_HOME", "DC_QUEUE_DIR"]
rc, out = left("alone", OWN)
check("a suite started alone drops the caller's registry and queue", rc == 0 and "left: []" in out, out)
rc, out = left("runner", OWN, fixtures=True)
check("under the runner its registry and queue stay", rc == 0 and f"left: {OWN}" in out, out)
rc, out = left("config-homes", ["CLAUDE_CONFIG_DIR", "CODEX_HOME", "GIT_CONFIG_GLOBAL", "XDG_CONFIG_HOME",
                              "CLAUDE_PID"])
check("the caller's config folders never reach a suite", rc == 0 and "left: []" in out, out)

TEMP_ROOT = json.dumps(str(tmp / "repo"))
for name, body, bad in (
        ("settings", "(real / '.claude/settings.json').write_bytes(b'{}')", True),
        ("config", "(real / '.drainclamp/config.json').write_bytes(b'{\"x\": 1}')", True),
        ("new-file", "(real / '.drainclamp/git-hooks').mkdir()\n(real / '.drainclamp/git-hooks/pre-push').write_bytes(b'x')", True),
        ("temp-root", f"(real / '.drainclamp/projects.json').write_text({TEMP_ROOT!r})", True),
        ("live-session", "(real / '.drainclamp/projects.json').write_bytes(b'{\"root\": \"D:/work/repo\"}')", False),
        ("live-lock", "(real / '.drainclamp/.dc.lock').write_bytes(b'{\"pid\": 1}')", False),
        ("live-half-write", "(real / '.drainclamp/.projects.json.123.tmp').write_bytes(b'{')", False),
        ("live-swarm", "(real / '.drainclamp/swarm.json').write_bytes(b'{\"root\": \"D:/work/repo\"}')", False),
        ("live-swarm-lock", "(real / '.drainclamp/swarm.lock').write_bytes(b'{\"pid\": 1}')", False),
        ("live-claim-lock", "(real / '.drainclamp/swarm-ab12.lock').write_bytes(b'{\"pid\": 1}')", False),
        ("live-swarm-half", "(real / '.drainclamp/.swarm.json.123.tmp').write_bytes(b'{')", False),
        ("live-settings", "(real / '.drainclamp/run.json').write_bytes(b'{\"places\": 2}')", False),
        ("live-passes", "(real / '.drainclamp/passes.json').write_bytes(b'{}')", False),
        ("live-ticket", "(real / '.drainclamp/queue').mkdir()\n(real / '.drainclamp/queue/1-2').write_bytes(b'{\"folder\": \"D:/work\"}')\n"
                        "(real / '.drainclamp/queue/.gate').write_bytes(b'')", False),
        ("queue-temp", "(real / '.drainclamp/queue').mkdir()\n(real / '.drainclamp/queue/1-2').write_text(str(real), encoding='utf-8')", True),
        ("passes-temp", "(real / '.drainclamp/passes.json').write_text(str(real), encoding='utf-8')", True),
        ("swarm-temp", "(real / '.drainclamp/swarm.json').write_text(str(real), encoding='utf-8')", True),
        ("other-tmp", "(real / '.drainclamp/.config.json.123.tmp').write_bytes(b'{')", True)):
    rc, out, real = suite(name, body)
    if bad:
        check(f"a change to the real home fails the suite: {name}",
              rc == 1 and "the real home changed" in out and out.strip().splitlines()[-1].startswith("FAILURES: ["), (rc, out))
    else:
        check(f"another session's registry write doesn't fail the suite: {name}", rc == 0 and "FAIL " not in out, (rc, out))

late = [p.name for p in sorted(TESTS.glob("t_*.py"))
        if not re.match(r"import home_guard\b", re.sub(r'\A(?:#.*\n)*(?:""".*?"""\n)?\s*', "", p.read_text(encoding="utf-8"), count=1, flags=re.S))]
check("every suite imports the guard first", not late, late)

shutil.rmtree(tmp, ignore_errors=True)
print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
