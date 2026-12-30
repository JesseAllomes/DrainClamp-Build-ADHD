"""Machine-wide push gate (dc_pushgate.py): real `git push` through the installed hook.

Global git config is redirected to a temp file (GIT_CONFIG_GLOBAL) and DRAINCLAMP_HOME
to a temp folder, so the machine's own hooksPath is never touched.
"""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
tmp = Path(tempfile.mkdtemp(prefix="dcgate-"))
home = tmp / "dchome"
home.mkdir()
(tmp / "none.txt").write_text("", encoding="utf-8")
(home / "config.json").write_text(json.dumps({"pii_names_file": str(tmp / "none.txt")}),
                                  encoding="utf-8")
os.environ["DRAINCLAMP_HOME"] = str(home)
os.environ["GIT_CONFIG_GLOBAL"] = str(tmp / "gitconfig")
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
(tmp / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@t\n", encoding="utf-8")
sys.path.insert(0, str(SCRIPTS))
import _dcio  # noqa: E402
import dc_pushgate  # noqa: E402
import dc_verify  # noqa: E402

fails = []


def check(name, cond, detail=""):
    detail = str(detail) if detail else ""
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


def J(*parts):
    return "".join(parts)


def gate(*args, root=None):
    cmd = [sys.executable, "-B", str(SCRIPTS / "dc_pushgate.py")]
    if root:
        cmd += ["--root", str(root)]
    proc = subprocess.run(cmd + list(args), capture_output=True, text=True, encoding="utf-8")
    return proc.returncode, proc.stdout + proc.stderr


def says_where(line):
    """A differing copy is replaced from the installed plugin, never from an ahead checkout."""
    return all(part in line for part in (
        "differs from this plugin", "run dc_pushgate.py install from the installed plugin",
        "source checkout ahead of the release", "don't install from it",
        "installed plugin's dc_pushgate.py --root <repo> check"))


def git(repo, *args, check_rc=True):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          encoding="utf-8")
    if check_rc and proc.returncode != 0:
        raise RuntimeError(f"git -C {repo} {' '.join(args)}: exit {proc.returncode}\n{proc.stdout}{proc.stderr}")
    return proc.returncode, proc.stdout + proc.stderr


def commit(repo, rel, text, msg="change"):
    (repo / rel).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


remote = tmp / "remote.git"
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
repo = tmp / "repo"
git(tmp, "clone", "-q", str(remote), str(repo))
commit(repo, "README.md", "hello\n", "start")

# 1. not installed: status says so, and Gate P holds
rc, out = gate("status")
check("status before install says not installed", rc != 0 and "not installed" in out, out)
rc, out = gate("check", root=repo)
check("check holds a clean push when the hook is not installed", rc != 0
      and "PUSH: hold (push gate not installed" in out, out)

# 2. a foreign global hooksPath is never replaced without --force
git(repo, "config", "--global", "core.hooksPath", str(tmp / "theirs"))
rc, out = gate("install")
check("install refuses to replace another global hooksPath", rc != 0 and "refusing" in out, out)
git(repo, "config", "--global", "--unset", "core.hooksPath")

# 3. install: hooksPath set, scanner copied, status active
rc, out = gate("install")
hooks = home / "git-hooks"
check("install sets the global hooksPath", rc == 0 and
      dc_pushgate._same(git(repo, "config", "--global", "core.hooksPath")[1].strip(), hooks), out)
check("install copies the scanner and its word list",
      (home / "pii-gate" / "scripts" / "dc_pii.py").is_file()
      and (home / "pii-gate" / "assets" / "given-names.txt").is_file())
check("no dispatcher for the hooks git fires on every command",
      not (hooks / "reference-transaction").exists() and (hooks / "post-commit").is_file())
rc, out = gate("status", root=repo)
check("status is active in a repository", rc == 0 and "active" in out, out)

# 4. a real push: clean goes, PII is refused, the value is never printed
rc, out = git(repo, "push", "-q", "origin", "HEAD:main", check_rc=False)
check("a clean push goes through the hook", rc == 0, out)
email = J("jane", "@", "acme.com")
commit(repo, "owner.txt", J("owner ", email, "\n"), "owner")
rc, out = git(repo, "push", "-q", "origin", "HEAD:main", check_rc=False)
check("a push carrying PII is refused", rc != 0 and "push refused" in out and "EMAIL" in out, out)
check("the refusal never prints the value", email not in out, out)
rc, _ = git(repo, "ls-remote", "origin", "main")
remote_head = _.split()[0] if _.strip() else ""
check("the remote did not move", remote_head != git(repo, "rev-parse", "HEAD")[1].strip())
git(repo, "reset", "-q", "--hard", "HEAD~1")

# 5. the repository's own hooks still run: pre-push after the scan, others through dispatchers
hookdir = repo / ".git" / "hooks"
(hookdir / "pre-push").write_text("#!/bin/sh\ncat > \"$(git rev-parse --git-dir)/prepush-in\"\n"
                                  "exit 3\n", encoding="utf-8")
(hookdir / "post-commit").write_text("#!/bin/sh\ntouch \"$(git rev-parse --git-dir)/post-ran\"\n",
                                     encoding="utf-8")
for h in ("pre-push", "post-commit"):
    (hookdir / h).chmod(0o755)
commit(repo, "b.txt", "fine\n", "fine")
check("a repository post-commit hook still runs", (repo / ".git" / "post-ran").exists())
rc, out = git(repo, "push", "-q", "origin", "HEAD:main", check_rc=False)
seen = (repo / ".git" / "prepush-in").read_text(encoding="utf-8") if \
    (repo / ".git" / "prepush-in").exists() else ""
check("the repository pre-push runs after a clean scan and can still block",
      rc != 0 and "refs/heads/main" in seen, (rc, out, seen))
(hookdir / "pre-push").unlink()

# 6. fail closed: no scanner, no push
(home / "pii-gate" / "scripts" / "dc_pii.py").unlink()
rc, out = git(repo, "push", "-q", "origin", "HEAD:main", check_rc=False)
check("a missing scanner refuses the push", rc != 0, out)
rc, out = gate("status", root=repo)
said = next((ln for ln in out.splitlines() if ln.startswith("PUSH GATE: installed scanner")), "")
check("status reports the stale install and where to install from", rc != 0 and says_where(said),
      out)
gate("install")

# 7. a local hooksPath bypasses the global gate, and status says so
git(repo, "config", "core.hooksPath", ".husky")
rc, out = gate("status", root=repo)
check("status flags a repository that bypasses the gate", rc != 0 and "INACTIVE" in out, out)
git(repo, "config", "--unset", "core.hooksPath")

# 8. Gate P check: scans the outgoing commits with the source scanner
commit(repo, "c.txt", J("ring 0412", " 345", " 678\n"), "phone")
rc, out = gate("check", root=repo)
check("check refuses outgoing PII and reports the hook", rc != 0 and "PHONE" in out
      and "PUSH GATE: active" in out and out.strip().endswith("PUSH: hold (PII found: remove it or allow it, see above)"), out)
git(repo, "reset", "-q", "--hard", "HEAD~1")
rc, out = gate("check", root=repo)
check("check passes a clean branch", rc == 0 and "clean" in out and out.strip().endswith("PUSH: go"), out)
git(repo, "config", "core.hooksPath", ".husky")
rc, out = gate("check", root=repo)
check("a repo with its own hooksPath may push but is told", rc == 0
      and out.strip().endswith("PUSH: go (manual pushes from this repo are not covered by the hook)"), out)
git(repo, "config", "--unset", "core.hooksPath")
(home / "pii-gate" / "assets" / "given-names.txt").write_text("changed", encoding="utf-8")
rc, out = gate("check", root=repo)
verdict = (out.strip().splitlines() or [""])[-1]
check("a stale installed scanner holds the push", rc != 0
      and verdict.startswith("PUSH: hold (installed scanner differs"), out)
check("the hold verdict says where to install from", says_where(verdict), verdict)
gate("install")

# 8b. A check that never ran, or records that can't be trusted, holds the push
def records(where, *rows, raw=None):
    """rows: (tier, status, seconds past a fixed time). No rows and no raw: no file."""
    path = where / ".agent" / "verify-records.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    if rows:
        raw = json.dumps({f"tier:{tier}": {"status": status, "when": f"2026-01-01T00:00:{sec:02d}+00:00"}
                          for tier, status, sec in rows})
    if raw is not None:
        path.write_text(raw, encoding="utf-8")


def verdict_of(root=repo):
    rc, out = gate("check", root=root)
    return rc, (out.strip().splitlines() or [""])[-1]


never = ("PUSH: hold (NOT RUN: the final check never ran; run dc_verify.py --tier final again)")
(repo / ".git" / "info" / "exclude").write_text(".agent/\n", encoding="utf-8")
records(repo, ("final", "pass", 1))
rc, verdict = verdict_of()
check("a recorded pass goes on", rc == 0 and verdict == "PUSH: go", verdict)
records(repo, ("final", "not-run", 10), ("milestone", "pass", 1))
rc, verdict = verdict_of()
check("an older pass then a check that never ran holds the push",
      rc == _dcio.EXIT_CHECK_FAILED and verdict == never, (rc, verdict))
records(repo, ("final", "not-run", 10), ("fast", "pass", 20))
rc, verdict = verdict_of()
check("a lower tier passing later does not clear the hold", rc != 0 and verdict == never, verdict)
git(repo, "config", "core.hooksPath", ".husky")
rc, verdict = verdict_of()
check("a repo with its own hooksPath is held too", rc != 0 and verdict == never, verdict)
git(repo, "config", "--unset", "core.hooksPath")
records(repo, raw="{")
rc, verdict = verdict_of()
check("a damaged records file holds the push", rc != 0
      and verdict.startswith("PUSH: hold (DAMAGED RECORDS: .agent/verify-records.json is not JSON"), verdict)
records(repo)
(repo / ".agent" / "verify-records.json").mkdir()
rc, verdict = verdict_of()
check("a records file that can't be opened holds the push", rc != 0
      and verdict.startswith("PUSH: hold (DAMAGED RECORDS"), verdict)
(repo / ".agent" / "verify-records.json").rmdir()
records(repo, ("final", "not-run", 10))
commit(repo, "d.txt", "clean words\n", "clean commit under a hold")
rc, out = git(repo, "push", "-q", "origin", "HEAD:main", check_rc=False)
check("the installed hook stays a scan only: it commits and pushes under a hold, without dc_verify",
      rc == 0 and not list((home / "pii-gate").rglob("dc_verify*")) and gate("status", root=repo)[0] == 0, out)
commit(repo, "e.txt", J("ring 0412", " 345", " 678\n"), "phone under a hold")
rc, verdict = verdict_of()
check("found PII is still named first", rc != 0 and verdict.startswith("PUSH: hold (PII found"), verdict)
git(repo, "reset", "-q", "--hard", "HEAD~1")
with patch.dict(sys.modules, {"dc_verify": None}):
    rc, lines = dc_pushgate.check(repo, None)
check("records that can't be asked about hold the push", rc != 0
      and lines[-1].startswith("PUSH: hold (the check records could not be read"), lines)
records(repo, ("final", "not-run", 10), ("final", "pass", 20))
rc, verdict = verdict_of()
check("after a real pass the push goes on", rc == 0 and verdict == "PUSH: go", verdict)
records(repo)
rc, verdict = verdict_of()
check("with no records file the push goes on as before", rc == 0 and verdict == "PUSH: go", verdict)

# a project in a sub-folder of a group repo keeps its own records
member = repo / "member"
member.mkdir()
(member / ".drainclamp-project").write_text("", encoding="utf-8")
records(member, ("final", "not-run", 10))
rc, verdict = verdict_of(member)
check("a sub-folder project's hold holds its push", rc != 0 and verdict == never, verdict)
records(member)
records(repo, ("final", "not-run", 10))
rc, verdict = verdict_of(member)
check("the repository's own hold reaches a sub-folder project", rc != 0 and verdict == never, verdict)
records(repo)
shutil.rmtree(member)

# 8c. A push publishes the whole branch: every sibling project's hold holds it
def member_of(rel, marker=True):
    folder = repo / rel
    folder.mkdir(parents=True, exist_ok=True)
    if marker:
        (folder / ".drainclamp-project").write_text("", encoding="utf-8")
    (folder / "f.txt").write_text("x\n", encoding="utf-8")
    return folder


def of_sibling(name, root_arg=None):
    return (f"PUSH: hold (sibling project {name}: NOT RUN: the final check never ran; "
            f"run dc_verify.py --tier final again with --root {root_arg or name})")


before = git(repo, "rev-parse", "HEAD")[1].strip()
web, api = member_of("apps/web"), member_of("api")
stated = member_of("stated app \u00e9", marker=False)
(stated / ".agent").mkdir()
(stated / ".agent" / "drainclamp-state.md").write_text("state", encoding="utf-8")
plain = member_of("plain", marker=False)
git(repo, "add", "-A")
git(repo, "commit", "-q", "-m", "group")

records(web, ("final", "not-run", 10))
for label, asked in (("another project", api), ("the top", repo), ("itself", web)):
    rc, verdict = verdict_of(asked)
    want = never if asked == web else of_sibling("apps/web")
    check(f"a sibling's never-ran check holds the push, asked from {label}",
          rc == _dcio.EXIT_CHECK_FAILED and verdict == want, (rc, verdict))
records(web, raw="{")
for label, asked in (("another project", api), ("the top", repo)):
    rc, verdict = verdict_of(asked)
    check(f"a sibling's damaged records hold the push and name it, asked from {label}",
          rc != 0 and verdict.startswith("PUSH: hold (sibling project apps/web: DAMAGED RECORDS:")
          and verdict.endswith("run the tier again with --root apps/web)"), verdict)
records(web)
records(stated, ("final", "not-run", 10))
rc, verdict = verdict_of()
check("a project known by its state file holds too, its odd name kept whole",
      verdict == of_sibling('"stated app \u00e9"'), verdict)
records(stated)
for odd in ("apps/a\nPUSH: go", "apps/" + "n" * 400):  # Windows makes no such folder: the real function
    with patch.object(dc_pushgate, "sibling_dirs", lambda top, odd=odd: [odd]):
        out = dc_pushgate.sibling_hold(repo, lambda folder: "held")
    check(f"an odd sibling name stays one short line ({len(odd)} characters)",
          "\n" not in out and len(out) < 320 and out.startswith("sibling project"), repr(out))
for status_of in ("pass", "fail"):
    records(web, ("final", status_of, 10))
    rc, verdict = verdict_of()
    check(f"a sibling's {status_of} record that names no files does not hold", rc == 0 and verdict == "PUSH: go", verdict)


def failed_on(where, tier, tree=None):
    rec = {"status": "fail", "tree": tree or dc_verify.tree_fingerprint(where),
           "when": "2026-01-01T00:00:10+00:00"}
    records(where, raw=json.dumps({f"tier:{tier}": rec}))


records(web)
for tier in ("milestone", "final"):
    line = f"FAILED: the {tier} check failed on these files; run dc_verify.py --tier {tier} until it passes"
    for label, where, asked, want in (
            ("a sibling", web, repo, f"PUSH: hold (sibling project apps/web: {line} with --root apps/web)"),
            ("the project asked about", web, web, f"PUSH: hold ({line})"),
            ("the repository top", repo, repo, f"PUSH: hold ({line})")):
        failed_on(where, tier)
        rc, verdict = verdict_of(asked)
        check(f"a failed {tier} on these files holds the push: {label}",
              rc == _dcio.EXIT_CHECK_FAILED and verdict == want, (rc, verdict))
        records(where)
for label, tier, tree in (("a failed fast tier", "fast", None), ("a fail on other files", "final", "0" * 16)):
    failed_on(web, tier, tree)
    rc, verdict = verdict_of()
    check(f"{label} does not hold the push", rc == 0 and verdict == "PUSH: go", verdict)

# a folder name a shell would read is never put into the command
for odd in ("x;calc", "a$(b)", "a`b`", "-rf", "a&b"):
    with patch.object(dc_pushgate, "sibling_dirs", lambda top: [odd]):
        got = dc_pushgate.sibling_hold(repo, lambda folder: "WHY")
    check(f"{odd} is named but not put into a command",
          got == f"sibling project {odd}: WHY with --root set to that folder", got)
with patch.object(dc_pushgate, "sibling_dirs", lambda top: ["my app_2.0/x-y"]):
    got = dc_pushgate.sibling_hold(repo, lambda folder: "WHY")
check("a normal name with a space keeps its command",
      got == 'sibling project "my app_2.0/x-y": WHY with --root "my app_2.0/x-y"', got)
records(web)
records(plain, raw="{")
rc, verdict = verdict_of()
check("damaged records in a folder that is no project do not hold",
      rc == 0 and verdict == "PUSH: go", verdict)

for rel in ("api", "apps/web"):
    records(repo / rel, ("final", "not-run", 10))
records(stated, ("final", "not-run", 10))
rc, verdict = verdict_of()
check("three held siblings are all named",
      verdict.startswith('PUSH: hold (sibling projects api, apps/web, "stated app \u00e9"; for api: NOT RUN')
      and verdict.endswith("again with --root api)"), verdict)
for rel in ("web2", "web3"):
    records(member_of(rel), ("final", "not-run", 10))
git(repo, "add", "-A")
git(repo, "commit", "-q", "-m", "more")
rc, verdict = verdict_of()
check("past three the rest are counted",
      verdict.startswith('PUSH: hold (sibling projects api, apps/web, "stated app \u00e9" and 2 more; for api:'),
      verdict)
records(repo, ("final", "not-run", 10))
rc, verdict = verdict_of()
check("the top comes before a sibling", verdict == never, verdict)
records(repo)
for rel in ("api", "apps/web", "web2", "web3"):
    records(repo / rel)
records(stated)

# left out: a submodule, a nested worktree, an untracked folder
git(repo, "update-index", "--add", "--cacheinfo", f"160000,{before},sub")
git(repo, "commit", "-q", "-m", "gitlink")
records(member_of("sub"), raw="{")
git(repo, "worktree", "add", "-q", "--detach", str(repo / "nested"), before)
records(member_of("nested"), raw="{")
records(member_of("loose"), raw="{")
rc, verdict = verdict_of()
check("a submodule, a nested worktree and an untracked folder do not hold",
      rc == 0 and verdict == "PUSH: go", verdict)
git(repo, "worktree", "remove", "--force", str(repo / "nested"))

real_run = subprocess.run


def no_tree(cmd, *a, **k):
    if "ls-tree" in cmd:
        return subprocess.CompletedProcess(cmd, 128, b"", b"broken")
    return real_run(cmd, *a, **k)


with patch.object(dc_pushgate.subprocess, "run", no_tree):
    rc, lines = dc_pushgate.check(repo, None)
check("a failed sibling search holds the push", rc != 0
      and lines[-1] == "PUSH: hold (the check records could not be read: DcError)", lines)
for rel in ("apps", "api", "stated app \u00e9", "plain", "web2", "web3", "sub", "loose"):
    shutil.rmtree(repo / rel)
git(repo, "reset", "-q", "--hard", before)

# 9. uninstall: our hooksPath unset, our files gone, a foreign file kept
(hooks / "notes.txt").write_text("mine", encoding="utf-8")
rc, out = gate("uninstall")
rc2, cfg = git(repo, "config", "--global", "--get", "core.hooksPath", check_rc=False)
check("uninstall unsets our hooksPath", rc == 0 and not cfg.strip(), (out, cfg))
check("uninstall removes only its own files", not (hooks / "pre-push").exists()
      and (hooks / "notes.txt").exists() and not (home / "pii-gate" / "scripts").exists())

# 9b. every commit fires several of these hooks: finding the repository's own one starts no program
def hook_run(where, name="post-commit"):
    """(programs the dispatcher started, exit code, what the repository's own hook wrote)."""
    shims, log, said = tmp / "shims", tmp / "started.txt", tmp / "own-hook.txt"
    shims.mkdir(exist_ok=True)
    real = Path(shutil.which("git")).as_posix()
    for prog, then in (("git", f'exec "{real}" "$@"'), ("basename", 'echo "${1##*/}"')):
        (shims / prog).write_bytes(f'#!/bin/sh\necho {prog} >> "{log.as_posix()}"\n{then}\n'.encode("utf-8"))
        (shims / prog).chmod(0o755)
    disp = tmp / "disp" / name
    disp.parent.mkdir(exist_ok=True)
    disp.write_bytes(dc_pushgate.dispatcher(name, "python", tmp / "gate").encode("utf-8"))
    for f in (log, said):
        f.unlink(missing_ok=True)
    sh = shutil.which("sh") or str(Path(shutil.which("git")).parents[1] / "bin" / "sh.exe")
    path = "/bin:/usr/bin" if os.name != "nt" else os.environ["PATH"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_DIR")}
    p = subprocess.run([sh, "-c", f'PATH="$(cd "{shims.as_posix()}" && pwd):$PATH"; export PATH; exec sh "{disp.as_posix()}" one two'],
                       cwd=str(where), env={**env, "PATH": path}, capture_output=True, text=True, timeout=60)
    return (log.read_text().split() if log.exists() else [], p.returncode,
            said.read_text().strip() if said.exists() else p.stderr)


plain = tmp / "plainrepo"
plain.mkdir()
git(plain, "init", "-q")
git(plain, "commit", "-q", "--allow-empty", "-m", "base")
started, code, said = hook_run(plain)
check("a commit hook in a plain repository starts no program", started == [] and code == 0, (started, code, said))
own = plain / ".git" / "hooks" / "post-commit"
own.parent.mkdir(exist_ok=True)
own.write_bytes(f'#!/bin/sh\necho "$1 $2" > "{(tmp / "own-hook.txt").as_posix()}"\nexit 3\n'.encode("utf-8"))
own.chmod(0o755)
started, code, said = hook_run(plain)
check("the repository's own hook still runs, with its arguments and exit code",
      started == [] and (code, said) == (3, "one two"), (started, code, said))
git(plain, "worktree", "add", "-q", "--detach", str(tmp / "plainwt"))
started, code, said = hook_run(tmp / "plainwt")
check("in a second worktree, where .git is a file, the shared hook still runs", (code, said) == (3, "one two"), (started, code, said))

# 10. the pre-push dispatcher hands the destination remote ($1) to the scanner
disp = dc_pushgate.dispatcher("pre-push", "/usr/bin/python3", tmp / "gate")
check("the pre-push dispatcher passes the remote to the scanner", 'prepush --remote "$1"' in disp, disp)

# 11. check() scans against the branch's own remote, origin for a detached HEAD
rrepo = tmp / "remrepo"
subprocess.run(["git", "init", "-q", "-b", "main", str(rrepo)], check=True, capture_output=True)
commit(rrepo, "README.md", "hello\n", "start")
git(rrepo, "config", "branch.main.remote", "upstream2")
real_run, real_status = _dcio.run_tree, dc_pushgate.status
real_verdict = dc_pushgate.push_verdict
recorded = []


def recorder(argv, *a, **k):
    recorded.append(list(argv))
    return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")


def prepush_remote():
    del recorded[:]
    dc_pushgate.check(rrepo, None)
    argv = next((c for c in recorded if "prepush" in c), [])
    return argv[argv.index("--remote") + 1] if "--remote" in argv else None


try:
    _dcio.run_tree = recorder
    dc_pushgate.status = lambda root, home: (True, [])
    check("check scans against the branch's own remote", prepush_remote() == "upstream2",
          recorded)
    git(rrepo, "checkout", "-q", "--detach")
    check("a detached HEAD is scanned against origin", prepush_remote() == "origin", recorded)
finally:
    _dcio.run_tree = real_run
    dc_pushgate.status = real_status
    dc_pushgate.push_verdict = real_verdict

# 12. a scan past its limit holds the push and stops its whole tree; a drift check past its
# limit only warns
slow = tmp / "slowscan"
slow.mkdir()
(slow / "dc_pii.py").write_text(
    "import os, subprocess, sys\n"
    "from pathlib import Path\n"
    "here = Path(__file__).parent\n"
    "if (here / 'slow').read_text() in sys.argv:\n"
    "    kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
    "    (here / 'kid.pid').write_text(str(kid.pid))\n"
    "    kid.wait()\n", encoding="utf-8")


def slow_check(which):
    """check() with a stub scanner whose `which` call never ends. (rc, lines, seconds, child)."""
    (slow / "slow").write_text(which, encoding="utf-8")
    (slow / "kid.pid").unlink(missing_ok=True)
    kid = 0
    try:
        # A loaded machine can cut the stub off before it has a child: then give it longer.
        for limit in (4, 20, 90):
            with patch.object(dc_pushgate, "SCRIPTS", slow), \
                    patch.object(dc_pushgate, "status", lambda root, home: (True, [])), \
                    patch.object(dc_pushgate, "SCAN_TIMEOUT", limit, create=True), \
                    patch.object(dc_pushgate, "DRIFT_TIMEOUT", limit, create=True):
                started = time.monotonic()
                rc, lines = dc_pushgate.check(rrepo, None)
                took = time.monotonic() - started - (limit - 4)
            if (slow / "kid.pid").is_file() and (slow / "kid.pid").read_text():
                break
        kid = int((slow / "kid.pid").read_text())
        for _ in range(50):
            if not _dcio._process_alive(kid):
                break
            time.sleep(0.1)
        return rc, lines, took, _dcio._process_alive(kid)
    finally:
        if kid and _dcio._process_alive(kid):
            os.kill(kid, signal.SIGTERM)


rc, lines, took, left = slow_check("prepush")
check("a scan past its limit holds the push", rc == _dcio.EXIT_CHECK_FAILED and took < 20
      and lines[-1] == "PUSH: hold (the scanner failed; nothing was checked)"
      and any("timed out" in ln for ln in lines), (took, lines))
check("and the scan's own child is gone", not left)
rc, lines, took, left = slow_check("drift")
check("a drift check past its limit only warns", rc == 0 and lines[-1] == "PUSH: go" and took < 20
      and any(ln.startswith("WARN") and "timed out" in ln for ln in lines), (took, lines))
check("and the drift check's own child is gone", not left)

shutil.rmtree(tmp, ignore_errors=True)
print("FAILURES: " + (", ".join(fails) if fails else "none"))
sys.exit(1 if fails else 0)
