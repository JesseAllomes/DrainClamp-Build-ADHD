"""The ready-made test repository: one template, a copy per test, and loud failure without it."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
tmp = Path(tempfile.mkdtemp(prefix="dctestrepo-")).resolve()
sys.path.insert(0, str(SCRIPTS))
import dc_testrepo  # noqa: E402

EMAIL = "test@example.invalid"
fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


def section(name, body):
    try:
        body()
    except Exception as exc:  # one broken part must not hide the others
        check(name, False, f"{type(exc).__name__}: {exc}")


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")
           or k.upper().startswith("GIT_CONFIG")}
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60, env=env)


def out(repo, *args):
    return git(repo, *args).stdout.strip()


def refused(call):
    try:
        call()
    except dc_testrepo.RepoError as exc:
        return str(exc)
    return ""


# A global hook that always fails, set before the template is built. git's global config is home_guard's.
hooks = tmp / "globalhooks"
hooks.mkdir()
for name in ("pre-commit", "commit-msg", "post-checkout", "reference-transaction"):
    (hooks / name).write_bytes(b"#!/bin/sh\nexit 1\n")
    (hooks / name).chmod(0o755)
git(tmp, "config", "--global", "core.hooksPath", str(hooks))
git(tmp, "config", "--global", "commit.gpgsign", "true")
git(tmp, "config", "--global", "gpg.program", "no-such-signer")
git(tmp, "config", "--global", "tag.gpgsign", "true")
git(tmp, "config", "--global", "core.autocrlf", "true")
# Nor may the user's templates or default branch reach the build.
theirs = tmp / "theirtemplate"
theirs.mkdir()
(theirs / "marker").write_text("x", encoding="utf-8")
git(tmp, "config", "--global", "init.templateDir", str(theirs))
git(tmp, "config", "--global", "init.defaultBranch", "trunk")

starts = []
real_popen = subprocess.Popen


class Counting(real_popen):
    def __init__(self, args, *more, **kwargs):
        starts.append(args)
        super().__init__(args, *more, **kwargs)


def counted(dest, **kwargs):
    del starts[:]
    subprocess.Popen = Counting
    began = time.perf_counter()
    try:
        dc_testrepo.copy(dest, **kwargs)
    finally:
        subprocess.Popen = real_popen
    return len(starts), time.perf_counter() - began


one, two = tmp / "one", tmp / "two"


def first_and_later():
    os.environ.update(GIT_DIR=str(tmp / "bogus"), GIT_AUTHOR_NAME="Someone Else")
    try:
        first, slow = counted(one)
    finally:
        del os.environ["GIT_DIR"], os.environ["GIT_AUTHOR_NAME"]
    later, fast = counted(two)
    check("the first copy builds with git", first > 0, f"{first} starts, {slow:.3f}s")
    check("the second copy starts no git", later == 0, f"{later} starts, {fast:.3f}s")


def clean():
    check("a copy is clean", git(one, "status", "--porcelain").returncode == 0 and out(one, "status", "--porcelain") == "")
    check("on main", out(one, "symbolic-ref", "--short", "HEAD") == "main")
    check("with one commit", out(one, "rev-list", "--count", "--all") == "1")
    who = out(one, "log", "-1", "--format=%an|%ae|%cn|%ce")
    check("by the made-up identity, not an inherited one",
          who.split("|")[1::2] == [EMAIL, EMAIL] and "Someone" not in who, who)
    check("set in its own config", out(one, "config", "--local", "user.email") == EMAIL)
    check("nothing from the user's git template", not (one / ".git" / "marker").exists())
    check("hooks point nowhere", out(one, "config", "--local", "core.hooksPath") == ".git/nohooks")


def hook():
    control = tmp / "control"
    git(tmp, "init", "-q", str(control))
    ident = ("-c", "user.name=t", "-c", f"user.email={EMAIL}", "-c", "commit.gpgsign=false")
    check("control: the global hook does fail a commit",
          git(control, *ident, "commit", "-q", "--allow-empty", "-m", "x").returncode != 0)
    done = git(one, "commit", "-q", "--allow-empty", "-m", "in the copy")
    check("it does not fire in a copy", done.returncode == 0, done.stderr.strip())


def tags_and_line_ends():
    done = git(one, "-c", "core.editor=false", "tag", "x")  # a signed tag would want a message
    check("a copy signs no tag", done.returncode == 0, done.stderr.strip())
    git(one, "tag", "-d", "x")
    got = out(one, "config", "core.autocrlf")
    check("and keeps line ends as written", got == "false", got)


def independent():
    check("a commit in one copy is not in the other",
          out(one, "rev-list", "--count", "HEAD") == "2" and out(two, "rev-list", "--count", "HEAD") == "1")


def extra_files():
    repo = dc_testrepo.copy(tmp / "files", files={"a.txt": "A\n", "deep/er/b.txt": "B\n"})
    check("files are written, untracked",
          (repo / "deep" / "er" / "b.txt").read_bytes() == b"B\n"
          and out(repo, "status", "--porcelain", "-uall").splitlines() == ["?? a.txt", "?? deep/er/b.txt"])
    for bad in ("../escape.txt", "a/../../escape.txt", str(tmp / "escape.txt"), "/escape.txt", ""):
        why = refused(lambda: dc_testrepo.copy(tmp / "bad", files={"ok.txt": "", bad: "x"}))
        check(f"a path leaving dest is refused: {Path(bad).name or 'empty'}",
              bool(why) and not (tmp / "bad").exists() and not (tmp / "escape.txt").exists(), why)
    (tmp / "full").mkdir()
    (tmp / "full" / "mine").write_text("keep", encoding="utf-8")
    check("a dest that isn't empty is refused",
          bool(refused(lambda: dc_testrepo.copy(tmp / "full"))) and os.listdir(tmp / "full") == ["mine"])
    check("a dest that is a file is refused", bool(refused(lambda: dc_testrepo.copy(tmp / "full" / "mine"))))
    (tmp / "empty").mkdir()
    check("an empty dest is used", (dc_testrepo.copy(tmp / "empty") / ".git").is_dir())


def bare():
    started, _ = counted(tmp / "bare.git", bare=True)
    check("a bare copy starts no git", started == 0, str(started))
    check("bare is bare, on main",
          out(tmp / "bare.git", "rev-parse", "--is-bare-repository") == "true"
          and out(tmp / "bare.git", "symbolic-ref", "--short", "HEAD") == "main"
          and out(tmp / "bare.git", "rev-list", "--count", "main") == "1")
    pushed = git(one, "push", "-q", str(tmp / "bare.git"), "main")
    check("a copy can push to a bare copy", pushed.returncode == 0, pushed.stderr.strip())
    check("bare takes no files", bool(refused(lambda: dc_testrepo.copy(tmp / "b2", files={"a": ""}, bare=True))))


def removable():
    shutil.rmtree(two)  # no error hook: copied objects must not be read-only
    check("a copy is removed by a plain rmtree", not two.exists())


def remover():
    repo = dc_testrepo.copy(tmp / "committed")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "more")  # its objects are read-only
    dc_testrepo.remove(repo)
    check("a repository with commits is removed", not repo.exists())
    dc_testrepo.remove(repo)
    check("removing a missing folder is fine", not repo.exists())


def child(code, path_dirs=None, name="child", cwd=None):
    """Run `code` in a fresh Python with its own temporary folder; -> (rc, output, that folder)."""
    scratch = tmp / f"scratch-{name}"
    scratch.mkdir()
    env = dict(os.environ, TMP=str(scratch), TEMP=str(scratch), TMPDIR=str(scratch))
    if path_dirs is not None:
        env["PATH"] = path_dirs
    head = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import dc_testrepo; dest = {str(tmp / name)!r}\n"
    done = subprocess.run([sys.executable, "-B", "-c", head + code], capture_output=True, text=True,
                          timeout=90, env=env, cwd=str(cwd or tmp))
    return done.returncode, done.stdout + done.stderr, scratch


def no_git():
    rc, text, scratch = child("dc_testrepo.copy(dest)", path_dirs=str(tmp / "nothing"), name="nogit")
    check("no git fails loudly", rc != 0 and "git was not found" in text and not (tmp / "nogit").exists(), text[-200:])
    check("and leaves nothing", os.listdir(scratch) == [], str(os.listdir(scratch)))


def planted_git():
    here = tmp / "planted"
    here.mkdir()
    for name in ("git.exe", "git"):  # stand-ins: nothing may start them
        (here / name).write_bytes(b"not a program\n")
        (here / name).chmod(0o755)
    kept = os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)  # Windows then looks here first
    try:  # "." is how other systems reach the current folder
        rc, text, _ = child("dc_testrepo.copy(dest)", path_dirs=str(tmp / "nothing") + os.pathsep + ".",
                            name="planted-git", cwd=here)
    finally:
        if kept is not None:
            os.environ["NoDefaultCurrentDirectoryInExePath"] = kept
    check("a git in the current folder is never run",
          rc != 0 and "git was not found" in text and not (tmp / "planted-git").exists(), text[-200:])


def half_built():
    code = """
import subprocess
real = subprocess.run
def broken(args, *more, **kwargs):
    if "commit" in args:
        return subprocess.CompletedProcess(args, 1, "", "disk on fire")
    return real(args, *more, **kwargs)
subprocess.run = broken
for attempt in (1, 2):
    try:
        dc_testrepo.copy(dest)
    except dc_testrepo.RepoError as exc:
        print(attempt, exc)
"""
    rc, text, scratch = child(code, name="failed")
    check("a failed build fails loudly, every time",
          rc == 0 and text.count("disk on fire") == 2 and not (tmp / "failed").exists(), text[-300:])
    check("its folder is removed at exit", os.listdir(scratch) == [], str(os.listdir(scratch)))
    code = """
from pathlib import Path
dc_testrepo.copy(dest + "-good")
next(Path(__import__("tempfile").gettempdir()).glob("*/template/.git/refs/heads/main")).unlink()
dc_testrepo.copy(dest)
"""
    rc, text, scratch = child(code, name="damaged")
    check("a damaged template is never copied",
          rc != 0 and "half-built" in text and not (tmp / "damaged").exists(), text[-300:])
    check("and it is removed at exit too", os.listdir(scratch) == [], str(os.listdir(scratch)))


def vendor():
    project = tmp / "project"

    def run(script, *args):
        return subprocess.run([sys.executable, "-I", "-B", str(script), *args], capture_output=True, text=True,
                              timeout=90, cwd=str(tmp))

    source = SCRIPTS / "dc_testrepo.py"
    done = run(source, "vendor", str(project / "tests"))
    written = project / "tests" / "dc_testrepo.py"
    check("vendor writes into a folder", done.returncode == 0 and written.read_bytes() == source.read_bytes(),
          done.stdout + done.stderr)
    check("again is fine", run(source, "vendor", str(written)).returncode == 0)
    other = project / "helper.py"
    other.write_text("mine\n", encoding="utf-8")
    done = run(source, "vendor", str(other))
    check("a different file is not overwritten",
          done.returncode != 0 and other.read_text(encoding="utf-8") == "mine\n", done.stdout + done.stderr)
    check("a file that isn't .py is refused", run(source, "vendor", str(tmp / "full" / "mine")).returncode != 0)
    use = f"import sys; sys.path.insert(0, {str(written.parent)!r}); import dc_testrepo; dc_testrepo.copy('alone')"
    done = subprocess.run([sys.executable, "-I", "-B", "-c", use], capture_output=True, text=True, timeout=90,
                          cwd=str(tmp))
    check("the written copy runs alone",
          done.returncode == 0 and out(tmp / "alone", "rev-list", "--count", "HEAD") == "1", done.stderr)


for part in (first_and_later, clean, hook, tags_and_line_ends, independent, extra_files, bare, removable, remover, no_git, planted_git, half_built, vendor):
    section(part.__name__, part)

try:
    dc_testrepo.remove(tmp)  # commits made in the copies are read-only again
except dc_testrepo.RepoError:  # a file still held open must not hide the result
    pass
print()
print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
