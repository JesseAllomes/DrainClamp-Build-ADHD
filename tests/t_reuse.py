"""Pass reuse: what makes a new key, what gets none, and what the store gives back."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
tmp = Path(tempfile.mkdtemp(prefix="dcreuse-")).resolve()
os.environ["DC_QUEUE_DIR"] = str(tmp / "queue")  # never the real ~/.drainclamp
sys.path.insert(0, str(SCRIPTS))
import _dcio  # noqa: E402
import dc_reuse  # noqa: E402

# pytest passes are switched off as shipped: section 7 checks that, the rest checks what is kept for later.
SHIPPED, dc_reuse.PYTEST_REUSE = dc_reuse.PYTEST_REUSE, True

fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


BASE = tmp / "base-python"  # what the venvs say they are built on


def fake_venv(folder):
    """A virtual environment as far as `key` looks: it is never started."""
    nt = os.name == "nt"
    python = folder / ("Scripts/python.exe" if nt else "bin/python")
    site = folder / ("Lib/site-packages" if nt else "lib/python3.12/site-packages")
    home = BASE if nt else BASE / "bin"
    put(home / ("python.exe" if nt else "python"), "#!/bin/sh\n")
    put(folder / "pyvenv.cfg", f"home = {home}\ninclude-system-site-packages = false\n")
    put(python, "#!/bin/sh\n")
    python.chmod(0o755)
    (site / "demo-1.0.dist-info").mkdir(parents=True)
    return python, site


python, site = fake_venv(tmp / "venv")
repo = tmp / "outer" / "repo"
repo.mkdir(parents=True)
ENV = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PYTHON", "PYTEST"))}
GIT = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
       "-c", "core.autocrlf=false"]


def git(*args):
    subprocess.run(GIT + list(args), capture_output=True, timeout=60, check=True)


ARGV = [str(python), "-m", "pytest", "-q"]


def key(argv=ARGV, cwd=repo, root=repo, env=ENV):
    return dc_reuse.key(list(argv), cwd, root, env=env)


# 1. no repository
k, why = key()
check("outside git there is no key", k is None and "git" in why, why)

git("init", "-q")
put(repo / ".gitignore", ".env\n*.log\n__pycache__/\n.pytest_cache/\n.agent/\ndata/\n.venv/\n")
put(repo / "app.py", "x = 1\n")
put(repo / "other.py", "y = 1\n")
put(repo / "sub" / "test_app.py", "def test(): pass\n")
put(repo / ".env", "SECRET=aaa\n")
git("add", ".gitignore", "app.py", "other.py", "sub")
git("commit", "-qm", "base")

starts = []


class Counting(subprocess.Popen):
    def __init__(self, args, *rest, **kw):
        starts.append(list(args)[0])
        super().__init__(args, *rest, **kw)


# 2. the same tree gives the same key, and costs two git starts
real_popen, subprocess.Popen = subprocess.Popen, Counting
base, why = key()
first = len(starts)
starts.clear()
again, _ = key()
second = len(starts)
subprocess.Popen = real_popen
check("a plain pytest run has a key", bool(base) and why == "", why)
check("the same tree, the same key", again == base)
check("git starts: three at first, then two, and nothing else is started",
      first <= 3 and second == 2 and set(starts) == {"git"}, f"{first} then {second} {set(starts)}")

# 3. what a run writes itself changes nothing
put(repo / "__pycache__" / "app.pyc", "z")
put(repo / "sub" / "__pycache__" / "t.pyc", "z")
put(repo / ".pytest_cache" / "v", "z")
put(repo / ".agent" / "state.md", "z")
got, why = key()
check("caches and .agent/ leave the key alone", got == base, why)


def misses(name, change, undo, **kw):
    """One change gives another key (not a refusal to make one)."""
    before = key(**kw)[0]
    change()
    after, why = key(**kw)
    undo()
    check(f"{name} misses", bool(before) and bool(after) and after != before, why)


# 4. any one change
misses("a tracked edit", lambda: put(repo / "app.py", "x = 2\n"), lambda: put(repo / "app.py", "x = 1\n"))
misses("an untracked file", lambda: put(repo / "new.py", "n\n"), lambda: (repo / "new.py").unlink())
misses("an ignored .env", lambda: put(repo / ".env", "SECRET=bbb\n"),
       lambda: put(repo / ".env", "SECRET=aaa\n"))
misses("a mode change in the index", lambda: git("update-index", "--chmod=+x", "app.py"),
       lambda: git("update-index", "--chmod=-x", "app.py"))
stamp = (repo / "other.py").stat().st_mtime_ns
misses("a file written again with the same text", lambda: os.utime(repo / "other.py", ns=(1, 1)),
       lambda: os.utime(repo / "other.py", ns=(stamp, stamp)))
misses("another branch", lambda: git("checkout", "-qb", "two"), lambda: git("checkout", "-q", "-"))
misses("a new HEAD", lambda: git("commit", "-qm", "empty", "--allow-empty"), lambda: None)
misses("a package version", lambda: (site / "demo-1.0.dist-info").rename(site / "demo-1.1.dist-info"),
       lambda: (site / "demo-1.1.dist-info").rename(site / "demo-1.0.dist-info"))
misses("another interpreter file", lambda: put(python, "#!/bin/sh\n#\n"), lambda: None)
put(tmp / "outer" / "pytest.ini", "[pytest]\n")
misses("pytest settings above the root", lambda: put(tmp / "outer" / "pytest.ini", "[pytest]\nx=1\n"),
       lambda: (tmp / "outer" / "pytest.ini").unlink())
base = key()[0]
check("an env variable misses", key(env={**ENV, "DEMO_FLAG": "1"})[0] not in (None, base))
check("session variables do not", key(env={**ENV, "DC_SLOT": "t", "CLAUDE_PID": "7"})[0] == base)
check("another argument misses", key(argv=ARGV + ["-x"])[0] not in (None, base))
check("another folder misses", key(cwd=repo / "sub")[0] not in (None, base))


def rewrite(path, text):
    """New text of the same size and the old time: only the content can tell."""
    info = path.stat()
    put(path, text)
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))


put(repo / "new.py", "n = 1\n")
misses("new text in an untracked file", lambda: rewrite(repo / "new.py", "n = 2\n"),
       lambda: (repo / "new.py").unlink())
put(repo / "app.py", "x = 5\n")
misses("new text in an edited file", lambda: rewrite(repo / "app.py", "x = 6\n"),
       lambda: put(repo / "app.py", "x = 1\n"))

# two processes with their own environment, as two runs have
CHILD = ("import sys; sys.path.insert(0, sys.argv[1]); import dc_reuse; "
         "dc_reuse.PYTEST_REUSE = True; print(dc_reuse.key(sys.argv[3:], sys.argv[2], sys.argv[2])[0])")
keys = [subprocess.run([sys.executable, "-B", "-c", CHILD, str(SCRIPTS), str(repo), *ARGV],
                       capture_output=True, text=True, timeout=60,
                       env={**ENV, "CLAUDE_CODE_SESSION_ID": run, "CLAUDE_JOB_DIR": run,
                            "INVOCATION_ID": run}).stdout.strip() for run in ("one", "two")]
check("two runs in two sessions get the same key", keys[0] == keys[1] and len(keys[0]) == 64, str(keys))


# 5. any doubt: no key, and the reason names it
def doubt(name, word, change=lambda: None, undo=lambda: None, **kw):
    change()
    got, why = key(**kw)
    undo()
    check(f"{name}: no key, and says why", got is None and word in why, repr(why))
    return why


doubt("another command", "only pytest", argv=["npm", "test"])
doubt("python running something else", "only pytest", argv=[str(python), "-c", "pass"])
doubt("a runner that is not there", "not found", argv=["pytest-nowhere/pytest"])
bare = tmp / "bare" / ("python.exe" if os.name == "nt" else "python")
put(bare, "#!/bin/sh\n")
bare.chmod(0o755)
doubt("a Python with no packages folder", "packages", argv=[str(bare), "-m", "pytest"])
doubt("the py launcher", "launcher", argv=["py", "-m", "pytest"])
doubt("a test path outside the root", "outside", argv=ARGV + [str(tmp / "venv")])
doubt("a settings file outside the root", "outside", argv=ARGV + ["--rootdir=.."])
doubt("last-failed selection", "--lf", argv=ARGV + ["--lf"])
doubt("a report file to write", "--junitxml", argv=ARGV + ["--junitxml=r.xml"])
doubt("a folder outside the root", "folder", cwd=tmp)
doubt("a project below the repository top", "below", root=repo / "sub", cwd=repo / "sub")
why = doubt("PYTHONPATH outside the root", "PYTHONPATH", env={**ENV, "PYTHONPATH": str(tmp / "venv")})
check("and does not print its value", str(tmp) not in why, why)
check("PYTHONPATH inside the root is fine", bool(key(env={**ENV, "PYTHONPATH": str(repo / "sub")})[0]))
doubt("PYTEST_ADDOPTS naming a report", "--junitxml", env={**ENV, "PYTEST_ADDOPTS": "--junitxml=r"})
# pytest splits the variable the POSIX way on every system, quotes and backslashes included
far = (tmp / "far tests").as_posix()
for label, text, word in (("a quoted path outside", f'"{far}"', "outside"), ("a quoted -c", '"-c" x.ini', "-c picks"),
                          ("a quoted flag", "'--lf'", "--lf"), ("an escaped flag", "\\--lf", "--lf"),
                          ("a value with quotes", f'--rootdir="{far}"', "outside"),
                          ("an open quote", '-q "sub', "be split"), ("a backslash at the end", "-q sub\\", "be split")):
    doubt(f"PYTEST_ADDOPTS with {label}", word, env={**ENV, "PYTEST_ADDOPTS": text})
for text in ("-q -k 'one or two'", '"sub"'):
    got, why = key(env={**ENV, "PYTEST_ADDOPTS": text})
    check(f"PYTEST_ADDOPTS {text} keeps a key", bool(got), why)
doubt("settings pointing outside", "outside",
      lambda: put(repo / "pytest.ini", "[pytest]\npythonpath = ../lib\n"),
      lambda: (repo / "pytest.ini").unlink())
direct = site / "demo-1.0.dist-info" / "direct_url.json"
doubt("an editable install outside the root", "editable",
      lambda: put(direct, json.dumps({"url": (tmp / "venv").as_uri(), "dir_info": {"editable": True}})),
      lambda: direct.unlink())
put(direct, json.dumps({"url": repo.as_uri(), "dir_info": {"editable": True}}))
check("an editable install of the repository is fine", bool(key()[0]), key()[1])
direct.unlink()
doubt("a .pth path outside the root", "outside", lambda: put(site / "x.pth", str(tmp / "outer") + "\n"),
      lambda: (site / "x.pth").unlink())
doubt("an unknown ignored folder", "data/", lambda: put(repo / "data" / "a", "1"),
      lambda: shutil.rmtree(repo / "data"))
limit, dc_reuse.MAX_IGNORED = dc_reuse.MAX_IGNORED, 1
doubt("too many ignored files", "too many ignored files to compare", lambda: put(repo / "a.log", "1"),
      lambda: (repo / "a.log").unlink())
dc_reuse.MAX_IGNORED = limit
doubt("assume-unchanged", "assume-unchanged",
      lambda: git("update-index", "--assume-unchanged", "app.py"),
      lambda: git("update-index", "--no-assume-unchanged", "app.py"))
doubt("skip-worktree", "skip-worktree",
      lambda: git("update-index", "--skip-worktree", "app.py"),
      lambda: git("update-index", "--no-skip-worktree", "app.py"))
doubt("submodules", "submodules", lambda: put(repo / ".gitmodules", ""),
      lambda: (repo / ".gitmodules").unlink())
doubt("a changed path that is not a file", "not a regular file",
      lambda: subprocess.run(["git", "init", "-q", str(repo / "nested")], capture_output=True, timeout=60),
      lambda: _dcio._rmtree(repo / "nested"))
real_read = Path.read_bytes


def refused(path):
    if path.name == "new.py":
        raise PermissionError("locked")
    return real_read(path)


put(repo / "new.py", "n\n")
Path.read_bytes = refused
doubt("a changed file that cannot be read", "cannot be read: new.py")
Path.read_bytes = real_read
(repo / "new.py").unlink()
real_status, _dcio.tree_status = _dcio.tree_status, lambda top: None
doubt("git not answering", "git")
_dcio.tree_status = real_status

# 6. a venv inside the repository is known only when it is the one that runs
inner, _ = fake_venv(repo / ".venv")
check("its own ignored venv is fine", bool(key(argv=[str(inner), "-m", "pytest"])[0]),
      key(argv=[str(inner), "-m", "pytest"])[1])
doubt("an ignored venv that does not run", ".venv/")
shutil.rmtree(repo / ".venv")

# 7. the DrainClamp selftest is the other command with a key
selftest = "skills/drainclamp-build-adhd/scripts/dc_selftest.py"
put(repo / selftest, "pass\n")
got, why = key(argv=[str(python), "-B", selftest, "--only", "x", "--jobs", "1"])
check("the selftest has a key", bool(got), why)
doubt("an option that only looks like the selftest's path", "only pytest",
      argv=[str(python), "-mpytest/../" + selftest])
doubt("materialising fixtures", "--materialise", argv=[str(python), selftest, "--materialise"])

# as shipped no pytest command has a key, wherever its settings are; the selftest keeps its own
launcher = python.with_name("pytest.exe" if os.name == "nt" else "pytest")
put(launcher, f"#!{python}\n")
launcher.chmod(0o755)
put(repo / "sub" / "pytest.ini", f"[pytest]\npythonpath = {(tmp / 'far').as_posix()}\n")
dc_reuse.PYTEST_REUSE = SHIPPED
for label, argv in (("python -m pytest", ARGV), ("the pytest launcher", [str(launcher)]),
                    ("a folder with its own settings", ARGV + ["sub"])):
    doubt(f"as shipped, {label}", "not reused in this version", argv=argv)
doubt("as shipped, a variable does not switch it on", "not reused in this version",
      env={**ENV, "PYTEST_REUSE": "1", "PYTEST_ADDOPTS": "sub"})
got, why = key(argv=[str(python), "-B", selftest])
check("as shipped, the selftest has a key", bool(got), why)
mine = [str(python), "-B", selftest]
for name in ("PYTHONHOME", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
    doubt(f"{name} in the environment", f"{name} is set", argv=mine, env={**ENV, name: "x"})


def broken(root):
    raise RuntimeError("secret-value")


real_above, dc_reuse._above = dc_reuse._above, broken
why = doubt("an unexpected error", "could not compare this run with an earlier one (RuntimeError)",
            argv=mine)
dc_reuse._above = real_above
check("and its own text is not passed on", "secret-value" not in why, why)
doubt("a settings file that asks for an earlier run", "pytest.ini asks for --lf",
      lambda: put(repo / "pytest.ini", "[pytest]\naddopts = --lf\n"), (repo / "pytest.ini").unlink,
      argv=mine)
doubt("PYTEST_ADDOPTS reading a file of arguments", "arguments read from a file", argv=mine,
      env={**ENV, "PYTEST_ADDOPTS": "@args.txt"})


def folder_in_place():
    (repo / "other.py").unlink()
    (repo / "other.py").mkdir()


def file_again():
    (repo / "other.py").rmdir()
    git("checkout", "--", "other.py")


doubt("a tracked file replaced by a folder", "a tracked path is not a regular file", folder_in_place,
      file_again, argv=mine)

# git is found on the run's PATH; the files are still read with the real one
tools = tmp / "tools"
stand_in = tools / ("git.exe" if os.name == "nt" else "git")
put(stand_in, "#!/bin/sh\n")
stand_in.chmod(0o755)
swapped = {**ENV, "PATH": str(tools)}
misses("another git program in the same place", lambda: put(stand_in, "#!/bin/sh\n#\n"), lambda: None,
       argv=mine, env=swapped)
(tmp / "no-tools").mkdir()
why = doubt("no git on the PATH", "git was not found", argv=mine, env={**ENV, "PATH": str(tmp / "no-tools")})
dc_reuse.PYTEST_REUSE = True
(repo / "sub" / "pytest.ini").unlink()
launcher.unlink()
shutil.rmtree(repo / "skills")

# what only the size and time of a file can show: changed during a run, then put back
for label, name, text in (("an untracked file", "new.py", "n\n"), ("an ignored file", ".env", "SECRET=aaa\n")):
    put(repo / name, text)
    misses(f"{label} written again with the same text", lambda: os.utime(repo / name, ns=(1, 1)), lambda: None)
(repo / "new.py").unlink()
misses("a tracked file deleted", lambda: (repo / "other.py").unlink(), lambda: git("checkout", "--", "other.py"))

limit, dc_reuse.MAX_HASHED_BYTES = dc_reuse.MAX_HASHED_BYTES, 1
doubt("too many bytes to compare", "too many changed or ignored files to compare")
dc_reuse.MAX_HASHED_BYTES = limit

blob = subprocess.run(GIT + ["rev-parse", "HEAD:app.py"], capture_output=True, text=True, timeout=60,
                      check=True).stdout.strip()
stages = f"0 {'0' * 40}\tapp.py\n" + "".join(f"100644 {blob} {n}\tapp.py\n" for n in (1, 2, 3))
doubt("a merge conflict", "a merge conflict is open: app.py",
      lambda: subprocess.run(GIT + ["update-index", "--index-info"], input=stages.encode(),
                             capture_output=True, timeout=60, check=True),
      lambda: git("reset", "-q", "--", "app.py"))


def link_out():
    put(repo / "link.py", "x\n")
    git("add", "link.py")
    (repo / "link.py").unlink()
    os.symlink(tmp / "outer" / "elsewhere.py", repo / "link.py")


def unlink_out():
    (repo / "link.py").unlink()
    git("rm", "-q", "--cached", "link.py")


try:  # tried outside the repository first, so a refusal leaves nothing to undo
    os.symlink(tmp / "outer" / "elsewhere.py", tmp / "probe-link")
    (tmp / "probe-link").unlink()
    no_links = ""
except (OSError, NotImplementedError) as exc:
    no_links = f"this computer can't make links ({type(exc).__name__})"
if no_links:
    print(f"SKIP  a tracked link out of the repository: {no_links}")
else:
    doubt("a tracked link out of the repository", "a tracked link points outside the repository: link.py",
          link_out, unlink_out)

# settings that reach outside by a full path, or pick another settings file
ini = repo / "pytest.ini"


def settings(text):
    return lambda: put(ini, "[pytest]\n" + text + "\n")


for label, value in (("a POSIX path", "/srv/lib"), ("a drive path", "Q:\\lib"), ("a drive path, forward", "Q:/lib"),
                     ("a network path", "\\\\host\\share"), ("a home path", "~/lib"),
                     ("a quoted list", '["/srv/lib"]'), ("a one-part drive-rooted path", "\\lib")):
    doubt(f"settings naming {label}", "outside", settings(f"pythonpath = {value}"), ini.unlink)

for label, text in (("a path inside the repository", f"pythonpath = {(repo / 'sub').as_posix()}"),
                    ("versions, addresses and patterns", "minversion = ~=7.0\n# https://example.invalid/a\n"
                     "python_files = tests/*.py\nx = \\.pyc$ \\d \\w+\n    https://example.invalid/b"),
                    ("long flags that start like --config", "addopts = -q --color=yes --co")):
    put(ini, "[pytest]\n" + text + "\n")
    got, why = key()
    ini.unlink()
    check(f"settings with {label} keep a key", bool(got), why)
doubt("settings naming a path after a key colon", "outside", settings("pythonpath:/srv/lib"), ini.unlink)
put(repo / "pyproject.toml", '[project.urls]\nHome = "https://example.invalid/a"\nurls = [\n"https://example.invalid/b",\n]\n')
got, why = key()
(repo / "pyproject.toml").unlink()
check("web addresses in pyproject.toml keep a key", bool(got), why)
for spelling in (["-c", "x.ini"], ["-cx.ini"], ["-qc", "x.ini"], ["-lc", "x.ini"], ["-dc", "x.ini"],
                 ["--config-file", "x.ini"], ["--config-file=x.ini"]):
    doubt(f"pytest {' '.join(spelling)}", "-c picks", argv=ARGV + spelling)
    doubt(f"PYTEST_ADDOPTS {' '.join(spelling)}", "-c picks",
          env={**ENV, "PYTEST_ADDOPTS": " ".join(spelling)})
for text in ("addopts = -c x.ini", "addopts: -c x.ini", "addopts =\n    -q\n    --config-file=x.ini"):
    doubt(f"settings {text!r}", "with -c", settings(text), ini.unlink)
doubt("a TOML addopts list with -c", "with -c",
      lambda: put(repo / "pyproject.toml", '[tool.pytest.ini_options]\naddopts = [\n"-c",\n"x.ini",\n]\n'),
      (repo / "pyproject.toml").unlink)

# installed code and the interpreter under the venv
record = site / "demo-1.0.dist-info" / "RECORD"
put(record, "demo.py,sha256=a,1\n")
misses("the same version installed again", lambda: put(record, "demo.py,sha256=bb,12\n"), lambda: None)
cfg = tmp / "venv" / "pyvenv.cfg"
plain = cfg.read_text(encoding="utf-8")
base_python = next(p for p in BASE.rglob("python*") if p.is_file())
misses("a venv setting", lambda: put(cfg, plain + "version = 3.12.5\n"), lambda: put(cfg, plain))
misses("the interpreter under the venv upgraded in place", lambda: put(base_python, "#!/bin/sh\n#\n"),
       lambda: None)
doubt("a venv on a Python that is gone", "built on", lambda: put(cfg, "home = /nowhere\n"),
      lambda: put(cfg, plain))
system = plain.replace("= false", "= true")
doubt("system packages asked for, and none there", "installed packages", lambda: put(cfg, system),
      lambda: put(cfg, plain))
base_site = BASE / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")
base_site.mkdir(parents=True)
put(cfg, system)
misses("a package of the base Python, where the venv sees it",
       lambda: (base_site / "extra-1.0.dist-info").mkdir(), lambda: None)
put(cfg, plain)

# 8. the store
base = key()[0]
store = Path(os.environ["DC_QUEUE_DIR"]) / "passes.json"
check("nothing saved: no pass, and says so",
      dc_reuse.lookup(base) is None and "no earlier pass" in dc_reuse.why_not(base))
check("no key: no pass", dc_reuse.lookup(None) is None)
before = key()[0]
put(repo / "app.py", "x = 3\n")  # edited while the tests ran
saved = dc_reuse.save(key()[0], before)
check("a file edited during the run saves nothing", not saved and not store.exists())
put(repo / "app.py", "x = 1\n")
check("a run with no key saves nothing", not dc_reuse.save(None, None) and not store.exists())
base = key()[0]
check("a pass is saved", dc_reuse.save(base, base) and bool(dc_reuse.lookup(base)), str(dc_reuse.lookup(base)))
text = store.read_text(encoding="utf-8")
check("the store holds hashes and times only",
      "SECRET" not in text and "app.py" not in text and "repo" not in text, text)
dc_reuse.save(base, base, passed=False)
check("a later failure ends it", dc_reuse.lookup(base) is None and "failed" in dc_reuse.why_not(base))
dc_reuse.save(base, base)
dc_reuse.save(None, base, passed=False)
check("a failure with no key afterwards still counts against the one before", dc_reuse.lookup(base) is None)
for age, word in ((25 * 3600, "24 h"), (-3600, "24 h")):
    store.write_text(json.dumps({"v": 1, "runs": {base: {"at": time.time() - age, "ok": True}}}),
                     encoding="utf-8")
    check(f"a record {age // 3600} h old is not used",
          dc_reuse.lookup(base) is None and word in dc_reuse.why_not(base), dc_reuse.why_not(base))
for torn in ('{"v": 1, "runs": {"', "[]", '{"v": 1, "runs": {"%s": 5}}' % base):
    store.write_text(torn, encoding="utf-8")
    check("a torn store means run", dc_reuse.lookup(base) is None and "unreadable" in dc_reuse.why_not(base),
          dc_reuse.why_not(base))
check("and the next pass replaces it", dc_reuse.save(base, base) and bool(dc_reuse.lookup(base)))
store.write_text("[" * 100000, encoding="utf-8")
check("a store nested too deeply is unreadable, not a crash",
      dc_reuse.lookup(base) is None and "the store of passes is unreadable" in dc_reuse.why_not(base),
      dc_reuse.why_not(base))
check("and a pass still replaces it", dc_reuse.save(base, base) and bool(dc_reuse.lookup(base)))


def unwritable(*args, **kwargs):
    raise OSError("disk full")


real_write, _dcio.atomic_write = _dcio.atomic_write, unwritable
check("a pass that cannot be written says so and leaves the older one",
      dc_reuse.save(base, base) is False and bool(dc_reuse.lookup(base)))
check("a failure that cannot be written takes the older pass with it",
      dc_reuse.save(base, base, passed=False) is False and not store.exists())
_dcio.atomic_write = real_write
del os.environ["DC_QUEUE_DIR"]
os.environ["DRAINCLAMP_HOME"] = str(tmp / "home")
dc_reuse.save(base, base)
check("without DC_QUEUE_DIR the store is in the DrainClamp home", (tmp / "home" / "passes.json").is_file())

print()
print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
