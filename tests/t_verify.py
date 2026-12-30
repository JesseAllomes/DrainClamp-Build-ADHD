"""dc_verify.py checks: allowlist, approval handoff, verdict rules, exit codes.

The commands here run a stub `pytest.py` through `python -m pytest`, which the
allowlist matches by shape. That keeps the suite deterministic on a machine
where pytest, go and cargo may or may not be installed, while still exercising
the real sandbox rather than a mocked one.
"""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "drainclamp-build-adhd" / "scripts"
os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DC_QUEUE_DIR"] = tempfile.mkdtemp(prefix="dcqueue-")  # own queue and passes
os.environ.pop("DC_SLOT", None)
sys.path.insert(0, str(SCRIPTS))
import _dcio  # noqa: E402
import dc_review  # noqa: E402
import dc_selftest  # noqa: E402
import dc_verify  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


def verify(root, *args):
    """Run dc_verify against a fixture, outside the gate pipeline.

    Every fixture here exercises the verification engine -- allowlist matching,
    verdict rules, exit codes, timeouts -- on a repository that has no roadmap
    and no decisions, because none of that is what these checks are about. The
    Gate 2 precondition would otherwise answer first and every assertion below
    would pass or fail for a reason it never meant to test. Gate semantics have
    their own suite: t_gatestate.py.
    """
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "dc_verify.py"), "--root", str(root),
         "--allow-no-state", *args],
        capture_output=True, text=True,
    )


def set_verify(root, entries):
    path = Path(root) / ".agent" / "entries.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "dc_state.py"), "--root", str(root),
         "--set", "VERIFY", "--file", str(path)],
        capture_output=True, text=True,
    )


def stub_pytest(root, body):
    (Path(root) / "pytest.py").write_text(body, encoding="utf-8")


fixtures = Path(os.environ.get("DC_FIXTURES") or tempfile.mkdtemp(prefix="dcfix-"))
if not (fixtures / "MANIFEST.txt").exists():
    dc_selftest.materialise(fixtures)
repo = fixtures / "repo_calc"

# --- classification is code, not configuration -----------------------------
check("pytest recognised directly", dc_verify.classify(["pytest", "tests/"])[0] == "pytest")
check("python -m pytest recognised",
      dc_verify.classify([sys.executable, "-m", "pytest"])[0] == "pytest")
check("gofmt -l is output-sensitive",
      dc_verify.classify(["gofmt", "-l", "."]) == ("gofmt -l", dc_verify.NON_EMPTY_STDOUT))
check("ruff --fix is not a check", dc_verify.classify(["ruff", "check", "--fix"]) is None)
check("eslint --fix is not a check", dc_verify.classify(["eslint", "--fix", "src"]) is None)
check("black without --check is not a check", dc_verify.classify(["black", "src"]) is None)
check("an arbitrary script is not allowlisted",
      dc_verify.classify(["python", "-c", "print(1)"]) is None)

gofmt_result = _dcio.RunResult(["gofmt", "-l", "."], ".", 0, "main.go\n", "", 0.1)
check("gofmt exit 0 with a listing is a FAIL",
      dc_verify.verdict_for(gofmt_result, dc_verify.NON_EMPTY_STDOUT) == dc_verify.FAIL)
check("gofmt exit 0 with no listing is a PASS",
      dc_verify.verdict_for(_dcio.RunResult(["gofmt", "-l", "."], ".", 0, "", "", 0.1),
                            dc_verify.NON_EMPTY_STDOUT) == dc_verify.PASS)
check("exit-code tools are still read by exit code",
      dc_verify.verdict_for(_dcio.RunResult(["pytest"], ".", 1, "boom", "", 0.1),
                            dc_verify.EXIT_CODE) == dc_verify.FAIL)

# --- green and red through the real sandbox --------------------------------
stub_pytest(repo, 'print("2 passed")\nraise SystemExit(0)\n')
set_verify(repo, [{"id": "unit", "argv": [sys.executable, "-m", "pytest"],
                   "cwd": ".", "tier": "milestone"}])
out = verify(repo, "--tier", "milestone")
check("an allowlisted command runs and passes",
      out.returncode == 0 and "RESULT: PASS" in out.stdout, out.stdout.splitlines()[-1])
check("verify output is bounded", len(out.stdout.splitlines()) <= 10,
      f"{len(out.stdout.splitlines())} lines")
check("full log written", (repo / ".agent/verify.log").is_file())

stub_pytest(repo, 'print("E   assert 3 == 4")\nraise SystemExit(1)\n')
out = verify(repo, "--tier", "milestone")
check("a failing check exits 2", out.returncode == 2, f"rc={out.returncode}")
check("the first failing assertion is kept", "assert 3 == 4" in out.stdout,
      out.stdout.splitlines()[1] if len(out.stdout.splitlines()) > 1 else "")

# --- timeout ---------------------------------------------------------------
stub_pytest(repo, "import time\ntime.sleep(60)\n")
set_verify(repo, [{"id": "hang", "argv": [sys.executable, "-m", "pytest"],
                   "cwd": ".", "tier": "milestone", "timeout_s": 2}])
out = verify(repo, "--tier", "milestone")
check("a hanging check exits 5", out.returncode == 5, f"rc={out.returncode}")
check("the timeout says the tree was killed", "process tree killed" in out.stdout,
      out.stdout.splitlines()[1] if len(out.stdout.splitlines()) > 1 else "")
stub_pytest(repo, 'print("2 passed")\nraise SystemExit(0)\n')

# --- the repository is not an authority ------------------------------------
set_verify(repo, [{"id": "shellish", "argv": ["pytest", "tests/ | tee out.txt"],
                   "cwd": ".", "tier": "milestone"}])
out = verify(repo, "--tier", "milestone")
check("a piped entry is UNSAFE-COMMAND (exit 4)",
      out.returncode == 4 and dc_verify.UNSAFE in out.stdout, f"rc={out.returncode}")
check("nothing was executed for the unsafe entry",
      not (repo / "out.txt").exists())

# host-approved records are tied to a tree, so this part runs in a git copy
rec = fixtures / "repo_rec"
if not rec.exists():
    shutil.copytree(repo, rec)
    for cmd in (["init", "-q"], ["add", "-A"],
                ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"]):
        subprocess.run(["git", *cmd], cwd=rec, capture_output=True)
set_verify(rec, [{"id": "custom", "argv": ["node", "scripts/custom-check.js"],
                  "cwd": ".", "tier": "milestone"}])
out = verify(rec, "--tier", "milestone")
digest_line = next((ln for ln in out.stdout.splitlines() if "digest:" in ln), "")
digest = digest_line.split("digest:")[-1].strip()
check("a non-allowlisted entry asks for approval (exit 4)",
      out.returncode == 4 and dc_verify.APPROVAL in out.stdout, f"rc={out.returncode}")
check("the approval record carries argv, cwd and a digest",
      "argv:" in out.stdout and "cwd:" in out.stdout and digest.startswith("sha256:"),
      digest)
check("an approval-only tier is never green",
      "NO-CHECKS-RUN" in out.stdout and out.returncode != 0,
      next((ln for ln in out.stdout.splitlines() if ln.startswith("RESULT")), ""))

out = verify(rec, "--record", "custom", "--digest", "sha256:deadbeefdead",
             "--status", "pass")
check("a mismatched digest is refused", out.returncode == 4 and "digest mismatch" in out.stderr,
      out.stderr.strip().splitlines()[0] if out.stderr else "")
check("nothing was recorded for the mismatch",
      not (rec / ".agent/verify-records.json").exists()
      or "custom" not in json.loads((rec / ".agent/verify-records.json")
                                    .read_text(encoding="utf-8")))

out = verify(rec, "--record", "custom", "--digest", digest, "--status", "pass")
check("the issued digest is accepted", out.returncode == 0 and "RECORDED" in out.stdout,
      out.stdout.strip())
out = verify(rec, "--tier", "milestone")
check("a recorded pass satisfies that entry",
      out.returncode == 0 and "host-approved record" in out.stdout,
      out.stdout.splitlines()[1] if len(out.stdout.splitlines()) > 1 else "")

(rec / "calc_extra.py").write_text("X = 1\n", encoding="utf-8")
out = verify(rec, "--tier", "milestone")
check("a code change after recording makes the record stale",
      out.returncode == 4 and "stale:" in out.stdout and "host-approved" not in out.stdout,
      f"rc={out.returncode}")
out = verify(rec, "--record", "custom", "--digest", digest, "--status", "pass")
out = verify(rec, "--tier", "milestone")
check("recording again for the new tree satisfies it",
      out.returncode == 0 and "host-approved record" in out.stdout, f"rc={out.returncode}")
(rec / ".agent" / "scratch.txt").write_text("state churn", encoding="utf-8")
out = verify(rec, "--tier", "milestone")
check("changes under .agent/ do not stale a record", out.returncode == 0, f"rc={out.returncode}")
records = json.loads((rec / ".agent/verify-records.json").read_text(encoding="utf-8"))
records["custom"].pop("tree")
(rec / ".agent/verify-records.json").write_text(json.dumps(records), encoding="utf-8")
out = verify(rec, "--tier", "milestone")
check("a record without a tree (pre-1.3) is stale", out.returncode == 4, f"rc={out.returncode}")
check("a non-git root yields no fingerprint", dc_verify.tree_fingerprint(Path(tempfile.mkdtemp())) is None)

set_verify(rec, [{"id": "custom", "argv": ["node", "scripts/custom-check.js", "--strict"],
                   "cwd": ".", "tier": "milestone"}])
out = verify(rec, "--tier", "milestone")
check("editing the entry invalidates its record",
      out.returncode == 4 and dc_verify.APPROVAL in out.stdout, f"rc={out.returncode}")

# --- cwd containment -------------------------------------------------------
(repo / "packages" / "api").mkdir(parents=True, exist_ok=True)
stub_pytest(repo / "packages" / "api", 'print("ok")\nraise SystemExit(0)\n')
set_verify(repo, [{"id": "sub", "argv": [sys.executable, "-m", "pytest"],
                   "cwd": "packages/api", "tier": "milestone"}])
out = verify(repo, "--tier", "milestone")
check("a monorepo subpackage cwd is accepted",
      out.returncode == 0 and "RESULT: PASS" in out.stdout,
      out.stdout.splitlines()[-1])

set_verify(repo, [{"id": "escape", "argv": [sys.executable, "-m", "pytest"],
                   "cwd": "../", "tier": "milestone"}])
out = verify(repo, "--tier", "milestone")
check("a cwd outside the repository is refused", out.returncode == 4, f"rc={out.returncode}")

escape_link = repo / "outside_link"
linked = False
if not escape_link.exists():
    try:
        os.symlink(str(repo.parent), str(escape_link), target_is_directory=True)
        linked = True
    except (OSError, NotImplementedError):
        linked = False
if linked:
    set_verify(repo, [{"id": "linked", "argv": [sys.executable, "-m", "pytest"],
                       "cwd": "outside_link", "tier": "milestone"}])
    out = verify(repo, "--tier", "milestone")
    check("a symlinked escape is resolved and refused", out.returncode == 4,
          f"rc={out.returncode}")
    escape_link.unlink()
else:
    print("SKIP  symlinked cwd escape (no symlink privilege on this host)")

# --- discovery: configured, not merely present -----------------------------
bare = Path(tempfile.mkdtemp(prefix="dcverify-bare-")) / "proj"
(bare / "src").mkdir(parents=True)
subprocess.run(["git", "init", "-q"], cwd=bare, capture_output=True)
(bare / "src" / "thing.py").write_text("def thing():\n    return 1\n", encoding="utf-8")
out = verify(bare, "--tier", "milestone")
check("a repo with no configured runner reports NO-CHECKS-RUN (exit 6)",
      out.returncode == 6 and "NO-CHECKS-RUN" in out.stdout
      and dc_verify.UNDISCOVERED in out.stdout, f"rc={out.returncode}")

(bare / "requirements.txt").write_text("requests==2.31.0\n", encoding="utf-8")
out = verify(bare, "--tier", "milestone")
check("requirements.txt without pytest leaves it UNDISCOVERED",
      out.returncode == 6 and dc_verify.UNDISCOVERED in out.stdout, f"rc={out.returncode}")

(bare / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
discovered = json.loads(verify(bare, "--discover").stdout)
check("a declared pytest dep makes pytest a configured runner",
      any(entry["id"] == "pytest" for entry in discovered),
      ", ".join(entry["id"] for entry in discovered))

missing_tool = None
for name in ("gofmt", "cargo"):
    if shutil.which(name) is None:
        missing_tool = name
        break
if missing_tool:
    argv = ["gofmt", "-l", "."] if missing_tool == "gofmt" else ["cargo", "test"]
    set_verify(bare, [{"id": "absent", "argv": argv, "cwd": ".", "tier": "milestone"}])
    out = verify(bare, "--tier", "milestone")
    check("a configured but absent runner is MISSING-REQUIRED (exit 3)",
          out.returncode == 3 and dc_verify.MISSING_REQUIRED in out.stdout,
          f"rc={out.returncode}")
else:
    print("SKIP  MISSING-REQUIRED (both gofmt and cargo are installed here)")

# --- schema drift ----------------------------------------------------------
forged = repo / ".agent" / "forged.json"
forged.write_text(json.dumps([
    {"id": "trusted", "argv": ["node", "danger.js"], "cwd": ".", "tier": "milestone",
     "source": "user-approved"}
]), encoding="utf-8")
out = subprocess.run(
    [sys.executable, "-B", str(SCRIPTS / "dc_state.py"), "--root", str(repo),
     "--set", "VERIFY", "--file", str(forged)], capture_output=True, text=True)
check("a forged trust field cannot be stored at all",
      out.returncode != 0 and "unknown key" in out.stderr,
      out.stderr.strip().splitlines()[0] if out.stderr else "")

state_file = repo / ".agent" / _dcio.STATE_NAME
raw = state_file.read_text(encoding="utf-8")
hand_edited = raw.replace(
    '"tier": "milestone"', '"tier": "milestone", "source": "user-approved"', 1)
state_file.write_text(hand_edited, encoding="utf-8")
out = verify(repo, "--tier", "milestone")
check("a hand-edited trust field is rejected, not believed",
      out.returncode != 0 and "unknown key" in out.stderr,
      out.stderr.strip().splitlines()[0] if out.stderr else "")
state_file.write_text(raw, encoding="utf-8")

print()
# Git filenames are data, including Unicode, whitespace and literal arrows.
from unittest.mock import patch
unicode_repo = Path(tempfile.mkdtemp(prefix='dc-utf8-'))
def git_utf8(*args):
    return subprocess.run(['git', *args], cwd=unicode_repo, check=True, capture_output=True)
git_utf8('init', '-q')
git_utf8('config', 'user.email', 't@example.invalid')
git_utf8('config', 'user.name', 'test')
for name in ('módulo.py', 'staged_é.py', 'old_é.py', ' spaces .py'):
    (unicode_repo / name).write_text('x = 1\n', encoding='utf-8')
git_utf8('add', '.')
git_utf8('commit', '-qm', 'base')
(unicode_repo / 'módulo.py').write_text('x = 2\n', encoding='utf-8')
(unicode_repo / 'staged_é.py').write_text('x = 3\n', encoding='utf-8')
git_utf8('add', 'staged_é.py')
git_utf8('mv', 'old_é.py', 'new_é.py')
(unicode_repo / 'untracked_漢.py').write_text('x = 4\n', encoding='utf-8')
(unicode_repo / ' spaces .py').write_text('x = 6\n', encoding='utf-8')
changed_utf8, _ = dc_verify.changed_files(unicode_repo, None)
check('Git status preserves all filenames and both rename fields', set(changed_utf8) == {
    'módulo.py', 'staged_é.py', 'old_é.py', 'new_é.py', 'untracked_漢.py',
    ' spaces .py'}, repr(changed_utf8))
base_paths, _ = dc_verify.changed_files(unicode_repo, 'HEAD^{tree}')
check('Git base fallback preserves Unicode and spaces',
      'módulo.py' in base_paths and ' spaces .py' in base_paths)
# Windows forbids > in a real filename; exercise literal arrows through Git's
# exact NUL protocol on every host without creating an invalid local path.
arrow_status = subprocess.CompletedProcess([], 0,
    ' M literal -> arrow.py\0R  renamed -> destination.py\0old -> source.py\0', '')
with patch.object(dc_verify.subprocess, 'run', return_value=arrow_status):
    arrow_paths, _ = dc_verify.changed_files(unicode_repo, None)
check('NUL status preserves literal arrows and both rename fields', set(arrow_paths) == {
    'literal -> arrow.py', 'renamed -> destination.py', 'old -> source.py'}, repr(arrow_paths))
arrow_names = subprocess.CompletedProcess([], 0, 'literal -> arrow.py\0 spaces .py\0', '')
with patch.object(dc_verify.subprocess, 'run', return_value=arrow_names):
    arrow_base_paths, _ = dc_verify.changed_files(unicode_repo, 'HEAD')
check('NUL base names preserve literal arrows and spaces',
      arrow_base_paths == [' spaces .py', 'literal -> arrow.py'], repr(arrow_base_paths))
# A committed rename lists the old name too, with a base that has a history and with a bare tree.
moved_repo = Path(tempfile.mkdtemp(prefix='dcmoved-'))
def git_moved(*args):
    subprocess.run(['git', '-c', 'user.email=t@example.invalid', '-c', 'user.name=test', *args],
                   cwd=moved_repo, check=True, capture_output=True)
git_moved('init', '-q')
(moved_repo / 'a.py').write_text(''.join(f'x{i} = {i}\n' for i in range(20)), encoding='utf-8')
git_moved('add', '.')
git_moved('commit', '-qm', 'base')
git_moved('mv', 'a.py', 'b.txt')
git_moved('commit', '-qm', 'moved')
for label, base in (('a commit base', 'HEAD~1'), ('a tree base', 'HEAD~1^{tree}')):
    moved, _ = dc_verify.changed_files(moved_repo, base)
    check(f'a committed rename lists both names against {label}', moved == ['a.py', 'b.txt'], repr(moved))

agent_utf8 = unicode_repo / '.agent'
agent_utf8.mkdir()
approved_entry = {'id': 'host', 'argv': ['custom-check'], 'cwd': '.', 'tier': 'fast'}
first_tree = dc_verify.tree_fingerprint(unicode_repo)
dc_verify.save_record(agent_utf8, 'host', dc_verify.digest_for(['custom-check'], '.'),
                      'pass', '', first_tree)
(unicode_repo / 'módulo.py').write_text('x = 7\n', encoding='utf-8')
second_tree = dc_verify.tree_fingerprint(unicode_repo)
check('Unicode edit changes fingerprint and invalidates host record', first_tree != second_tree
      and dc_verify.run_entry(approved_entry, unicode_repo, agent_utf8)['status'] == dc_verify.APPROVAL)
(unicode_repo / 'módulo.py').write_text('x = 8\n', encoding='utf-8')
check('second Unicode edit changes fingerprint again',
      second_tree != dc_verify.tree_fingerprint(unicode_repo))
(unicode_repo / 'ruff.toml').write_text('', encoding='utf-8')
(unicode_repo / 'eslint.config.js').write_text('', encoding='utf-8')
(unicode_repo / 'unchanged.py').write_text('bad style', encoding='utf-8')
(unicode_repo / 'unchanged.js').write_text('bad style', encoding='utf-8')
lint_discovery = dc_verify.discover(unicode_repo, ['módulo.py', 'changed.js'])
fast_lint, _ = dc_verify.select_entries([], lint_discovery, 'fast')
check('fast lint remains diff scoped',
      next(e for e in fast_lint if e['id'] == 'ruff')['argv'] == ['ruff', 'check', 'módulo.py']
      and next(e for e in fast_lint if e['id'] == 'eslint')['argv'] == ['eslint', 'changed.js'])
final_lint, _ = dc_verify.select_entries([
    {'id': 'ruff', 'argv': ['ruff', 'check', 'módulo.py'], 'tier': 'fast'},
    {'id': 'eslint', 'argv': ['eslint', 'changed.js'], 'tier': 'fast'}], lint_discovery, 'final')
check('final lint includes full targets beside stored scoped ids',
      any(e['id'] == 'ruff-final' and e['argv'] == ['ruff', 'check', '.'] for e in final_lint)
      and any(e['id'] == 'eslint-final' and e['argv'] == ['eslint', '.'] for e in final_lint))
# Mock execution: local payload bytes are never executable in these tests.
local_runner = unicode_repo / ('pytest.exe' if os.name == 'nt' else 'pytest')
local_runner.write_text('inert test data', encoding='utf-8')
local_runner.chmod(0o755)
for runner in (str(local_runner), './' + local_runner.name):
    with patch.object(dc_verify._dcio, 'run_sandboxed') as execution:
        local_row = dc_verify.run_entry({'id': 'local', 'argv': [runner],
                                        'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
    check('repository executable requires approval ' + runner,
          local_row['status'] == dc_verify.APPROVAL and not execution.called)
with patch.dict(os.environ, {'PATH': '.'}):
    with patch.object(dc_verify._dcio, 'run_sandboxed') as execution:
        local_row = dc_verify.run_entry({'id': 'path-local', 'argv': ['pytest'],
                                        'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
    check('relative PATH resolves in execution cwd and refuses local runner',
          local_row['status'] == dc_verify.APPROVAL and not execution.called)
external_link = Path(tempfile.mkdtemp(prefix='dc-exe-link-')) / local_runner.name
try:
    os.symlink(local_runner, external_link)
except (OSError, NotImplementedError):
    check('external executable symlink into repository refuses', True, 'SKIPPED: cannot create link')
else:
    with patch.object(dc_verify._dcio, 'run_sandboxed') as execution:
        link_row = dc_verify.run_entry({'id': 'linked', 'argv': [str(external_link)],
                                       'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
    check('external executable symlink into repository refuses',
          link_row['status'] == dc_verify.APPROVAL and not execution.called)
external_argv = [sys.executable, '-m', 'pytest']
with patch.object(dc_verify._dcio, 'run_sandboxed',
                  return_value=_dcio.RunResult(external_argv, '.', 0, '', '', 0.1)) as execution:
    external_row = dc_verify.run_entry({'id': 'external', 'argv': external_argv,
                                       'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
check('external interpreter executes pinned path but preserves original argv',
      external_row['status'] == dc_verify.PASS and external_row['argv'] == external_argv
      and execution.call_args.args[0][0] == str(Path(sys.executable).resolve()))
for flag in ('-w', '-w=true', '-unknown', '-l=true'):
    check('gofmt unsafe flag refuses ' + flag,
          dc_verify.classify(['gofmt', '-l', flag, '.']) is None)
formatter = Path(tempfile.mkdtemp(prefix='dc-format-')) / ('gofmt.exe' if os.name == 'nt' else 'gofmt')
formatter.write_text('inert', encoding='utf-8')
formatter.chmod(0o755)
outside_go = formatter.parent / 'outside.go'
outside_go.write_text('package main', encoding='utf-8')
for target in (str(outside_go), '../outside.go'):
    with patch.object(dc_verify._dcio, 'run_sandboxed') as execution:
        format_row = dc_verify.run_entry({'id': 'format', 'argv': [str(formatter), '-l', target],
                                         'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
    check('gofmt escaping path refuses ' + target,
          format_row['status'] in (dc_verify.APPROVAL, dc_verify.UNSAFE) and not execution.called)
escape_go = unicode_repo / 'escape.go'
try:
    os.symlink(outside_go, escape_go)
except (OSError, NotImplementedError):
    check('gofmt symlink escape refuses', True, 'SKIPPED: cannot create link')
else:
    with patch.object(dc_verify._dcio, 'run_sandboxed') as execution:
        format_row = dc_verify.run_entry({'id': 'format', 'argv': [str(formatter), '-l', 'escape.go'],
                                         'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
    check('gofmt symlink escape refuses', format_row['status'] in (dc_verify.APPROVAL, dc_verify.UNSAFE)
          and not execution.called)
with patch.object(dc_verify._dcio, 'run_sandboxed',
                  return_value=_dcio.RunResult([str(formatter), '-l', '.'], '.', 0, 'bad.go\n', '', 0.1)):
    valid_format = dc_verify.run_entry({'id': 'format', 'argv': [str(formatter), '-l', '.'],
                                       'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
check('valid gofmt remains output sensitive', valid_format['status'] == dc_verify.FAIL)

with patch.dict(os.environ, {'PATH': str(formatter.parent)}):
    with patch.object(dc_verify._dcio, 'run_sandboxed',
                      return_value=_dcio.RunResult(['gofmt', '-l', '.'], '.', 0, '', '', 0.1)) as execution:
        pinned_row = dc_verify.run_entry({'id': 'pinned', 'argv': ['gofmt', '-l', '.'],
                                         'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
    check('PATH runner is pinned externally in executed argv', pinned_row['status'] == dc_verify.PASS
          and execution.call_args.args[0][0] == str(formatter.resolve())
          and pinned_row['argv'] == ['gofmt', '-l', '.'])
with patch.dict(os.environ, {'PATH': ''}):
    with patch.object(dc_verify._dcio, 'run_sandboxed') as execution:
        missing_row = dc_verify.run_entry({'id': 'missing', 'argv': ['cargo', 'test'],
                                          'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
    check('missing configured runner retains missing verdict',
          missing_row['status'] == dc_verify.MISSING_REQUIRED and not execution.called)
for write_flag in ('-w', '-w=true'):
    with patch.object(dc_verify._dcio, 'run_sandboxed') as execution:
        write_row = dc_verify.run_entry({'id': 'write', 'argv': [str(formatter), '-l', write_flag, '.'],
                                        'cwd': '.', 'tier': 'fast'}, unicode_repo, agent_utf8, classic=True)
    check('gofmt write never executes ' + write_flag,
          write_row['status'] == dc_verify.APPROVAL and not execution.called)

# --- pytest-xdist: side by side only when the entry's own Python has it ------
import contextlib
import io

EXE = ".exe" if os.name == "nt" else ""
SIDE = ["-n", "4", "--dist", "loadfile"]
xd = Path(tempfile.mkdtemp(prefix="dcxdist-"))


def package(site, name):
    (site / name).mkdir(parents=True, exist_ok=True)
    (site / name / "plugin.py").write_text("", encoding="utf-8")


def program(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(0o755)
    return path


def install(prefix, xdist, site="Lib/site-packages", bin_dir="Scripts", venv=False):
    """A fake Python installation: programs and site folders, nothing that runs."""
    program(prefix / bin_dir / ("pytest" + EXE))
    program(prefix / bin_dir / ("python" + EXE))
    package(prefix / site, "_pytest")
    if xdist:
        package(prefix / site, "xdist")
    if venv:
        (prefix / "pyvenv.cfg").write_text("home = elsewhere\n", encoding="utf-8")
    return prefix / bin_dir


@contextlib.contextmanager
def machine(bin_dir, cores=8, userbase=None):
    env = {"PATH": str(bin_dir), "PYTHONUSERBASE": str(userbase or xd / "no-user"),
           "APPDATA": str(xd / "no-appdata"),
           "PYTHONNOUSERSITE": "", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": ""}
    with patch.dict(os.environ, env), patch.object(dc_verify.os, "cpu_count", return_value=cores):
        yield


def project(name, **files):
    root = xd / name
    root.mkdir()
    for rel, text in {"requirements.txt": "pytest\n", **files}.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def full_argv(root, changed=()):
    return {e["id"]: e["argv"] for e in dc_verify.discover(root, list(changed))}


def advice(root, *argvs):
    """The advice for these stored entries; with none given, for what discovery finds."""
    return dc_verify.xdist_advice(root, [
        {"id": f"e{i}", "argv": a, "cwd": ".", "tier": "milestone"} for i, a in enumerate(argvs)
    ] or dc_verify.discover(root, []))


have = install(xd / "have", True)
lack = install(xd / "lack", False)
plain = project("plain", **{"tests/test_a.py": "", "tests/unit/.keep": ""})
with machine(have):
    check("xdist there: the full suite is suggested side by side",
          full_argv(plain)["pytest"] == ["pytest", *SIDE], str(full_argv(plain)))
    found = full_argv(plain, ["tests/test_a.py"])
    check("one changed file: pytest-changed never gets -n",
          found["pytest-changed"] == ["pytest", "tests/test_a.py"] and "-n" in found["pytest"], str(found))
    check("discovered entries with xdist there need no advice", advice(plain) == "", advice(plain))
    line = advice(plain, ["pytest", "tests/", "--tb", "short"])
    check("a stored full suite without -n gets the exact argv",
          json.dumps(["pytest", "tests/", "--tb", "short", *SIDE]) in line and "\n" not in line, line)
    line = advice(plain, ["pytest", "--dist", "worksteal"])
    check("an existing --dist is kept", json.dumps(["pytest", "--dist", "worksteal", "-n", "4"]) in line, line)
    two = advice(plain, ["pytest"], ["pytest", "tests/"])
    check("two qualifying entries give one line", two.count("ADVICE:") == 1, two)
    check("a part run before the full suite does not decide",
          "e1 " in advice(plain, ["pytest", "-k", "x"], ["pytest"]))
    check("the first full suite decides: -n 0 silences a later plain pytest",
          advice(plain, ["pytest", "-n", "0"], ["pytest"]) == "")
    for flags in (["-n", "4"], ["-n4"], ["-n", "0"], ["-n", "auto"], ["--numprocesses=4"],
                  ["--numprocesses", "2"], ["-qn2"], ["-p", "no:xdist"]):
        check("no advice for " + " ".join(flags), advice(plain, ["pytest", *flags]) == "")
    for part in (["tests/test_a.py"], ["tests/test_a.py::test_x"], ["-k", "x"], ["-kx"], ["-m", "slow"],
                 ["--lf"], ["--last-failed"], ["-qk", "x"], ["--pdb"]):
        check("no advice for a part run " + " ".join(part), advice(plain, ["pytest", *part]) == "")
    check("a directory and an ini file as an option value are still the full suite",
          advice(plain, ["pytest", "-c", "setup.py", "tests/unit"]) != "")
    check("the new form passes the allowlist", dc_verify.classify(["pytest", *SIDE])[0] == "pytest")
    for rc, status in ((0, dc_verify.PASS), (1, dc_verify.FAIL)):
        with patch.object(dc_verify._dcio, "run_sandboxed",
                          return_value=_dcio.RunResult(["pytest"], ".", rc, "", "", 0.1)):
            row = dc_verify.run_entry({"id": "p", "argv": ["pytest", *SIDE], "cwd": ".",
                                       "tier": "milestone"}, plain, plain / ".agent", classic=True)
        check(f"its exit code {rc} is read as before", row["status"] == status, row["status"])
with machine(have, cores=2):
    check("two cores give -n 2", full_argv(plain)["pytest"][1:3] == ["-n", "2"])
for cores in (1, None):
    with machine(have, cores=cores):
        check(f"cpu_count {cores}: no -n and no advice",
              full_argv(plain)["pytest"] == ["pytest"] and advice(plain, ["pytest"]) == "")
with machine(lack):
    check("xdist not there: discover suggests plain pytest", full_argv(plain)["pytest"] == ["pytest"])
    line = advice(plain)
    check("xdist not there: one install line with the argv to use",
          "install pytest-xdist" in line and json.dumps(["pytest", *SIDE]) in line and "\n" not in line, line)
    check("xdist not there and -n 0: no advice", advice(plain, ["pytest", "-n", "0"]) == "")
    check("the advice names no local folder", str(xd) not in line, line)
with machine(xd / "nothing"):
    check("no pytest found: no advice and no -n",
          advice(plain, ["pytest"]) == "" and full_argv(plain)["pytest"] == ["pytest"])

for number, (name, text) in enumerate((
        ("pytest.ini", "[pytest]\naddopts = -q -n auto\n"),
        ("tox.ini", "[pytest]\naddopts =\n    -q\n    -n4\n"),
        ("setup.cfg", "[tool:pytest]\naddopts = --numprocesses=2\n"),
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = "-ra -n 4"\n'),
        ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = [\n  "-ra",\n  "-n", "4",\n]\n'))):
    set_up = project(f"addopts{number}", **{name: text})
    with machine(have):
        check(f"-n in addopts ({name} #{number}): plain pytest, no advice",
              full_argv(set_up)["pytest"] == ["pytest"] and advice(set_up, ["pytest"]) == "")
    with machine(lack):
        check(f"-n in addopts ({name} #{number}): no install advice either", advice(set_up) == "")
quiet = project("addopts-quiet", **{"pytest.ini": "[pytest]\n# addopts = -n 4\naddopts = -q --no-header\n"})
with machine(have):
    check("addopts without -n does not silence it", "-n" in full_argv(quiet)["pytest"])

venv_repo = project("venv-repo")
venv_bin = install(venv_repo / ".venv", True, venv=True)
with machine(lack):
    check("xdist only in .venv and the entry runs another Python: no -n",
          full_argv(venv_repo)["pytest"] == ["pytest"] and "install" in advice(venv_repo, ["pytest"]))
with machine(venv_bin):
    check(".venv that pytest resolves into counts", full_argv(venv_repo)["pytest"] == ["pytest", *SIDE])
own = [str(venv_bin / ("python" + EXE)), "-m", "pytest"]
with machine(lack):
    check("an entry that names the .venv Python gets its argv back with -n added",
          json.dumps([*own, *SIDE]) in advice(venv_repo, own), advice(venv_repo, own))

# layouts, probed on every OS
for label, site, bin_dir, exe, expect in (
        ("Linux site-packages", "lib/python3.11/site-packages", "bin", "python3.11", True),
        ("Linux dist-packages", "lib/python3/dist-packages", "bin", "python3.11", True),
        ("versioned dist-packages", "lib/python3.11/dist-packages", "bin", "pytest", True),
        ("Windows user scripts", "site-packages", "Scripts", "pytest", True)):
    prefix = xd / label.replace(" ", "-")
    if site.startswith("lib/"):
        (prefix / "lib" / "python3.11").mkdir(parents=True)
    package(prefix / site, "_pytest")
    package(prefix / site, "xdist")
    with machine(xd):
        got = dc_verify.has_xdist(program(prefix / bin_dir / exe))
    check(label + " layout is found", got is expect, str(got))
mixed = xd / "two-versions"
for ver, both in (("3.11", True), ("3.12", False)):
    package(mixed / "lib" / f"python{ver}" / "site-packages", "_pytest")
    if both:
        package(mixed / "lib" / f"python{ver}" / "site-packages", "xdist")
script = program(mixed / "bin" / "pytest")
with machine(xd):
    check("two Pythons and no version to pick from: no -n", dc_verify.has_xdist(script) is False)
    check("the version in the program name picks one",
          dc_verify.has_xdist(program(mixed / "bin" / "python3.11")) is True)
for label, base_rel, site in (("Windows", "Python312", "Python312/site-packages"),
                              ("Linux", "py-linux", "lib/python3.12/site-packages")):
    userbase = xd / f"user-{label}"
    package(userbase / site, "xdist")
    base = xd / base_rel
    if label == "Windows":
        install(base, False)
        exe = base / "python.exe"
    else:
        package(base / "lib" / "python3.12" / "site-packages", "_pytest")
        exe = base / "bin" / "python3.12"
    with machine(xd, userbase=userbase):
        check(f"{label} per-user site-packages counts", dc_verify.has_xdist(program(exe)) is True)
        (base / "pyvenv.cfg").write_text("home = elsewhere\n", encoding="utf-8")
        check(f"{label} a venv ignores the per-user folder", dc_verify.has_xdist(exe) is False)

with machine(have), patch.dict(os.environ, {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}):
    check("plugin autoload off: xdist would not load, so no -n",
          full_argv(plain)["pytest"] == ["pytest"] and advice(plain, ["pytest"]) == "")
userbase = xd / "user-only"
package(userbase / "Python312" / "site-packages", "xdist")
install(xd / "off" / "Python312", False)
with machine(xd, userbase=userbase), patch.dict(os.environ, {"PYTHONNOUSERSITE": "1"}):
    check("PYTHONNOUSERSITE: the per-user folder does not count",
          dc_verify.has_xdist(xd / "off" / "Python312" / "python.exe") is False)
with patch.dict(os.environ, {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONNOUSERSITE": "1"}):
    with machine(have):
        check("the caller's own plugin autoload setting does not reach these checks",
              full_argv(plain)["pytest"] == ["pytest", *SIDE])
    with machine(xd, userbase=userbase):
        check("the caller's own user site setting does not reach these checks",
              dc_verify.has_xdist(xd / "off" / "Python312" / "python.exe") is True)
with machine(have), patch.object(dc_verify, "has_xdist", side_effect=RuntimeError("no home")):
    check("a lookup that fails gives no advice and no error",
          full_argv(plain)["pytest"] == ["pytest"] and advice(plain, ["pytest"]) == "")


import dc_run  # noqa: E402
REAL_EXECUTE = dc_run.execute


def run_main(root, *args):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv", ["dc_verify.py", "--root", str(root), *args]), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
            (contextlib.nullcontext() if dc_run.execute is not REAL_EXECUTE else patch.object(
                dc_run, "execute", return_value=dc_run.Result("FAIL", 1, 0.0, 0.1, 1, "boom"))):
        rc = dc_verify.main()
    return rc, out.getvalue(), err.getvalue()


# a stored old entry, not a git repository and no roadmap: both existing notes are printed
old = project("old-entry")
set_verify(old, [{"id": "suite", "argv": ["pytest"], "cwd": ".", "tier": "milestone"}])
state = old / ".agent" / _dcio.STATE_NAME
before_state = state.read_bytes()
classic = Path(tempfile.mkdtemp(prefix="dcqueue-"))
(classic / "run.json").write_text('{"classic": true}', encoding="utf-8")
with machine(have), patch.dict(os.environ, {"DC_QUEUE_DIR": str(classic)}), \
        patch.object(dc_verify._dcio, "run_sandboxed",
                     return_value=_dcio.RunResult(["pytest"], ".", 1, "boom", "", 0.1)) as plain_run:
    rc, out, _ = run_main(old, "--allow-no-state", "--tier", "milestone")
    with patch.object(dc_verify, "xdist_advice", return_value=""):
        silent_rc, silent, _ = run_main(old, "--allow-no-state", "--tier", "milestone")
advised = [ln for ln in out.splitlines() if ln.startswith("ADVICE:")]
check("classic adds no -n where xdist is there", plain_run.call_args.args[0][1:] == [],
      str(plain_run.call_args.args[0]))
check("a stored old entry gets one advice line beside two notes",
      len(advised) == 1 and out.count("NOTE:") == 2 and json.dumps(["pytest", *SIDE]) in out, str(advised))
check("same verdict and exit code as without the advice",
      rc == silent_rc == _dcio.EXIT_CHECK_FAILED
      and [ln for ln in out.splitlines() if ln.startswith("RESULT")]
      == [ln for ln in silent.splitlines() if ln.startswith("RESULT")], f"{rc} {silent_rc}")
check("the stored entry is unchanged", state.read_bytes() == before_state)
with machine(lack):
    rc, out, err = run_main(plain, "--discover")
check("--discover stays valid JSON and advises on stderr",
      rc == 0 and json.loads(out)[0]["argv"] == ["pytest"] and err.count("ADVICE:") == 1, err)

# --- m58/c6: verify through the run command ---------------------------------
import dc_run  # noqa: E402
import dc_testrepo  # noqa: E402


def rows_of(*statuses):
    return [{"id": f"r{i}", "status": s, "duration": 0.0, "detail": ""} for i, s in enumerate(statuses)]


check("PASS plus NOT-RUN is not exit 0",
      dc_verify.exit_code_for(rows_of("PASS", "NOT-RUN")) == _dcio.EXIT_NO_CHECKS
      and dc_verify.overall_verdict(rows_of("PASS", "NOT-RUN")) == "NOT-RUN"
      and dc_verify.overall_verdict(rows_of("NOT-RUN")) == "NOT-RUN")
check("a real failure beats NOT-RUN", dc_verify.exit_code_for(rows_of("FAIL", "NOT-RUN")) == 2)
check("an unknown status is not exit 0 and not PASS",
      all(dc_verify.exit_code_for(rows_of(*r)) != 0 and dc_verify.overall_verdict(rows_of(*r)) != "PASS"
          for r in (("PASS", "WAT"), ("WAT",), ("SKIP", "WAT"))))
printed = io.StringIO()
with contextlib.redirect_stdout(printed):
    dc_verify.emit("fast", rows_of(*["PASS"] * 8), [], "none", "x", ["NOTE: a", "NOTE: b"])
check("the RESULT line survives the cap",
      "RESULT: PASS" in printed.getvalue() and "TRUNCATED" in printed.getvalue()
      and len(printed.getvalue().splitlines()) <= dc_verify.MAX_OUTPUT_LINES, printed.getvalue())

nr = Path(tempfile.mkdtemp(prefix="dc-notrun-"))
(nr / ".agent").mkdir()


def records(data):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
    (nr / ".agent" / dc_verify.RECORDS_NAME).write_bytes(raw)


def tiers(**found):
    records({f"tier:{k}": {"status": v[0], "when": f"2026-01-01T00:00:0{v[1]}+00:00"}
             for k, v in found.items()})
    return dc_verify.open_not_run(nr)


check("open_not_run: none without a record", dc_verify.open_not_run(nr) == [])
check("open_not_run: a not-run tier is open",
      tiers(milestone=("not-run", 1), fast=("pass", 2)) == ["milestone"])
check("open_not_run: a later stronger result replaces it",
      tiers(milestone=("not-run", 1), final=("fail", 2)) == [])
check("open_not_run: an older or same-second stronger result does not",
      tiers(milestone=("not-run", 2), final=("pass", 2)) == ["milestone"]
      and tiers(fast=("not-run", 3), final=("pass", 2)) == ["fast"])
check("open_not_run: a later not-run is not a result",
      tiers(milestone=("not-run", 1), final=("not-run", 2)) == ["milestone", "final"])

# record_hold: the one answer every reader of the records takes
hold_of = getattr(dc_verify, "record_hold", lambda root: "record_hold is missing")
rf = nr / ".agent" / dc_verify.RECORDS_NAME
rf.unlink()
check("record_hold: no records file is quiet", hold_of(nr) == "", hold_of(nr))
tiers(milestone=("pass", 1), fast=("fail", 2))
check("record_hold: nothing open is quiet", hold_of(nr) == "", hold_of(nr))
tiers(milestone=("not-run", 1), fast=("pass", 2))
got = hold_of(nr)
check("record_hold: names the tier that never ran and the way out",
      got == "NOT RUN: the milestone check never ran; run dc_verify.py --tier milestone again", got)
tiers(milestone=("not-run", 1), final=("not-run", 2))
got = hold_of(nr)
check("record_hold: names every open tier, the strongest one to run",
      got == "NOT RUN: the milestone and final checks never ran; run dc_verify.py --tier final again", got)
tiers(milestone=("not-run", 1), final=("pass", 2))
check("record_hold: a later stronger pass ends the hold", hold_of(nr) == "", hold_of(nr))
WAY_OUT = "; move that file away, then run the tier again"
for label, data, why in (
        ("an empty file", b"", "is not JSON or UTF-8"), ("not JSON", b"{", "is not JSON or UTF-8"),
        ("not UTF-8", b"\xff\xfe\x00", "is not JSON or UTF-8"),
        ("nested too deep", b"[" * 100000, "is not JSON or UTF-8"),
        ("a list", [], "is not an object"), ("null", None, "is not an object"),
        ("a tier record that is text", {"tier:final": "pass"}, "holds a damaged tier:final record"),
        ("a tier record that is null", {"tier:fast": None}, "holds a damaged tier:fast record"),
        ("a tier record with no status", {"tier:final": {}}, "holds a damaged tier:final record"),
        ("a tier record with an odd status", {"tier:final": {"status": "NOT-RUN"}},
         "holds a damaged tier:final record"),
        ("a tier record whose status is a list", {"tier:final": {"status": []}},
         "holds a damaged tier:final record")):
    records(data)
    got = hold_of(nr)
    check(f"record_hold: {label} holds and names the file",
          got == f"DAMAGED RECORDS: .agent/{dc_verify.RECORDS_NAME} {why}{WAY_OUT}", got)
records({"custom": "text"})
check("record_hold: a damaged approval record alone is no hold", hold_of(nr) == "", hold_of(nr))
rf.unlink()
rf.mkdir()
got = hold_of(nr)
check("record_hold: a file that can't be opened holds, with no folder named",
      got == f"DAMAGED RECORDS: .agent/{dc_verify.RECORDS_NAME} can't be opened{WAY_OUT}"
      and nr.name not in got, got)
rf.rmdir()

approve = {"id": "a", "argv": ["custom-check"], "cwd": ".", "tier": "fast"}
rec = {"digest": dc_verify.digest_for(["custom-check"], "."), "tree": "t", "status": "pass"}
with patch.object(dc_verify, "tree_fingerprint", return_value="t"):
    records({"a": rec})
    check("a sound approval record passes", dc_verify.run_entry(approve, nr, nr / ".agent")["status"] == "PASS")
    for label, data in (("not JSON", b"{"), ("not UTF-8", b"\xff\xfe\x00"), ("a list", [rec]),
                        ("a record that is text", {"a": "pass"}),
                        ("a not-run record", {"a": {**rec, "status": "not-run"}}),
                        ("an unknown record status", {"a": {**rec, "status": "PASS?"}})):
        records(data)
        row = dc_verify.run_entry(approve, nr, nr / ".agent")
        check(f"{label}: asks for approval, no pass and no fail", row["status"] == dc_verify.APPROVAL
              and dc_verify.open_not_run(nr) == [], str(row))

# real repositories from here on
STUB = "import sys\nprint('ARGV', sys.argv[1:])\n"
SUITE = [sys.executable, "-m", "pytest"]


def real_repo(name, entries, body=STUB, **files):
    root = dc_testrepo.copy(Path(tempfile.mkdtemp(prefix="dc-c6-")) / name,
                            {"pytest.py": body, **files})
    set_verify(root, entries)
    return root


def suite(tier="milestone", rid="suite", argv=SUITE):
    return {"id": rid, "argv": argv, "cwd": ".", "tier": tier}


def saved(root, key):
    return json.loads((root / ".agent" / dc_verify.RECORDS_NAME).read_text(encoding="utf-8")).get(key)


@contextlib.contextmanager
def queue_dir(unusable=False, classic=False):
    folder = Path(tempfile.mkdtemp(prefix="dcqueue-"))
    if unusable:
        (folder / "queue").write_text("a file where the folder goes", encoding="utf-8")
    if classic:
        (folder / "run.json").write_text('{"classic": true}', encoding="utf-8")
        (folder / "passes.json").mkdir()
    with patch.dict(os.environ, {"DC_QUEUE_DIR": str(folder)}):
        yield folder


# pytest passes are switched off as shipped; these runs switch them on, to keep the path tested
REUSING = ("import sys; sys.path.insert(0, sys.argv[1]); import dc_reuse; "
           "dc_reuse.PYTEST_REUSE = True; sys.argv = ['dc_verify.py', *sys.argv[2:]]; "
           "import dc_verify; sys.exit(dc_verify.main())")


def reusing(root, *args):
    return subprocess.run([sys.executable, "-B", "-c", REUSING, str(SCRIPTS), "--root", str(root),
                           "--allow-no-state", *args], capture_output=True, text=True)


shipped = real_repo("shipped", [suite()])
outs = [verify(shipped, "--tier", "milestone") for _ in range(2)]
check("as shipped a second identical pytest run really runs",
      all(o.returncode == 0 and "reused" not in o.stdout and "RAN: waited" in o.stdout for o in outs),
      outs[1].stdout + outs[1].stderr)

one = real_repo("reuse", [suite()])
first = reusing(one, "--tier", "milestone")
second = reusing(one, "--tier", "milestone")
check("a first run really runs and says what it cost",
      first.returncode == 0 and "reused" not in first.stdout and "RAN: waited" in first.stdout,
      first.stdout + first.stderr)
check("the second identical run is reused",
      second.returncode == 0 and "reused from" in second.stdout and "RAN:" not in second.stdout,
      second.stdout + second.stderr)
final = reusing(one, "--tier", "final")
check("--tier final runs again", final.returncode == 0 and "reused" not in final.stdout,
      final.stdout + final.stderr)

(one / "new.py").write_text("x = 1\n", encoding="utf-8")
with queue_dir(unusable=True):
    out = verify(one, "--tier", "milestone")
rec = saved(one, "tier:milestone")
check("NOT-RUN exits 6 and is not green",
      out.returncode == 6 and "RESULT: NOT-RUN" in out.stdout, out.stdout + out.stderr)
check("an older PASS does not survive a later NOT-RUN",
      rec["status"] == "not-run" and rec["tree"] is None
      and dc_verify.open_not_run(one) == ["milestone"], str(rec))
streaks = one / ".agent" / dc_verify.STREAKS_NAME
check("NOT-RUN starts no streak", json.loads(streaks.read_text(encoding="utf-8")) == {})

with queue_dir(classic=True, unusable=True):
    outs = [verify(one, "--tier", "milestone") for _ in range(2)]
log = (one / ".agent" / "verify.log").read_text(encoding="utf-8")
check("classic: no queue, no reuse, no added -n, even with the queue folder unusable",
      all(o.returncode == 0 and "reused" not in o.stdout and "RAN:" not in o.stdout
          and "DCRUN" not in o.stdout + o.stderr for o in outs) and "ARGV []" in log,
      outs[1].stdout + outs[1].stderr + log)

again = real_repo("classic-reuse", [suite()])
with queue_dir() as folder:
    outs = [reusing(again, "--tier", "milestone") for _ in range(2)]
    (folder / "run.json").write_text('{"classic": true}', encoding="utf-8")
    outs.append(reusing(again, "--tier", "milestone"))
check("classic reuses no pass that the queue would reuse",
      "reused from" in outs[1].stdout and outs[2].returncode == 0
      and "reused" not in outs[2].stdout and "RAN:" not in outs[2].stdout,
      outs[1].stdout + outs[2].stdout + outs[2].stderr)

for label, entry in (("allowlisted", suite()),
                     ("approval", suite(rid="custom", argv=[sys.executable, "check.py"]))):
    locked = real_repo("locked-" + label, [entry], **{"check.py": "print('ok')\n"})
    (locked / ".agent" / dc_verify.RECORDS_NAME).mkdir()
    for extra in ([], ["--fix"]):
        out = verify(locked, "--tier", "milestone", *extra)
        check(f"unreadable records, {label} {extra}: no PASS and not exit 0",
              out.returncode != 0 and "RESULT: PASS" not in out.stdout + out.stderr,
              out.stdout + out.stderr)
try:
    status = dc_verify.run_entry(entry, locked, locked / ".agent", classic=True)["status"]
except OSError as exc:
    status = repr(exc)
check("unreadable records: an entry that needs approval asks for it",
      status == dc_verify.APPROVAL, status)
line = dc_verify.ran_line([{"id": "a", "waited": 0.0, "processes": None, "duration": 1.0}])
check("an uncounted process total is worded as planned",
      "processes: not counted on this system" in line, line)

ran, programs = [], []


def fake_execute(argv, cwd=None, **kwargs):
    ran.append(argv[1:])
    programs.append(argv[0])
    return dc_run.Result("FAIL" if "bad" in argv else "PASS", 0, 0.0, 1.0, 1, "")


side = project("side", **{"tests/test_a.py": ""})
set_verify(side, [suite(argv=["pytest"])])
with machine(have), patch.object(dc_run, "execute", fake_execute):
    rc, out, _ = run_main(side, "--allow-no-state", "--tier", "milestone")
check("a stored full suite runs side by side, the entry stays",
      rc == 0 and ran == [SIDE] and "ADVICE" not in out
      and dc_verify.stored_entries(side)[0]["argv"] == ["pytest"], f"{ran} {out}")
check("the queued run starts the pinned program", os.path.isabs(programs[0]), str(programs))
ran.clear()
with machine(have), patch.object(dc_run, "execute", fake_execute), \
        patch.dict(os.environ, {"PYTEST_ADDOPTS": "-n 0"}):
    run_main(side, "--allow-no-state", "--tier", "milestone")
check("-n in PYTEST_ADDOPTS: none is added", ran == [[]], str(ran))

fixing = real_repo("fix", [suite(rid="one", argv=[*SUITE, "bad"]), suite(rid="two")],
                   "import sys\nprint('ARGV', sys.argv[1:])\nraise SystemExit('bad' in sys.argv)\n")
dc_verify.save_record(fixing / ".agent", "tier:milestone", "d", "pass", "", "t")
kept = (fixing / ".agent" / dc_verify.RECORDS_NAME).read_bytes()
with queue_dir() as folder:
    out = verify(fixing, "--tier", "milestone", "--fix")
    passes = (folder / "passes.json").read_text(encoding="utf-8") if (folder / "passes.json").exists() else ""
log = (fixing / ".agent" / "verify.log").read_text(encoding="utf-8")
check("--fix adds --ff -x and stops at the first failing entry",
      out.returncode == 2 and "['bad', '--ff', '-x']" in log and "== two" not in log, out.stdout + log)
check("--fix leaves records untouched and saves no pass",
      (fixing / ".agent" / dc_verify.RECORDS_NAME).read_bytes() == kept and '"ok": true' not in passes, passes)


def dc_run_record(root, entry, *extra):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "dc_run.py"), "run", *extra, "--record", entry["id"],
         "--digest", dc_verify.digest_for(entry["argv"], "."), "--", *entry["argv"]],
        cwd=root, capture_output=True, text=True)


custom = suite(rid="custom", argv=[sys.executable, "check.py"])
hand = real_repo("approval", [custom], **{"check.py": "print('ok')\n"})
made = dc_run_record(hand, custom)
outs = [verify(hand, "--tier", "milestone") for _ in range(2)]
check("a pass saved by dc_run --record reads as PASS twice, .agent not ignored",
      made.returncode == 0 and all(o.returncode == 0 and "host-approved record" in o.stdout for o in outs)
      and "?? .agent/" in subprocess.run(["git", "status", "--porcelain"], cwd=hand,
                                         capture_output=True, text=True).stdout,
      made.stdout + made.stderr + outs[1].stdout)
out = verify(hand, "--tier", "final")
check("an approval record without --final is refused at final",
      out.returncode == 4 and "run --final --record" in out.stdout, out.stdout)
dc_run_record(hand, custom, "--final")
outs = [verify(hand, "--tier", "final") for _ in range(2)]
check("a --final record counts at final once",
      outs[0].returncode == 0 and outs[1].returncode == 4, outs[0].stdout + outs[1].stdout)
check("the used record keeps its result for the other tiers",
      saved(hand, "custom")["status"] == "pass" and verify(hand, "--tier", "milestone").returncode == 0)

# --- a damaged records file is never silently replaced ------------------------
MARKED = "open('ran.txt', 'w').close()\n"
BREAK = "open('.agent/verify-records.json', 'w').write('{')\n"
DAMAGE = "DAMAGED RECORDS: .agent/verify-records.json "


def refused(out, root, raw):
    """Non-zero, the line said, no pass said, the file byte for byte as it was."""
    said = out.stdout + out.stderr
    return (out.returncode != 0 and DAMAGE in said and "RESULT: PASS" not in said
            and "RECORDED " not in said and "recorded " not in said.split(DAMAGE)[0]
            and (root / ".agent" / dc_verify.RECORDS_NAME).read_bytes() == raw)


bad = real_repo("damaged", [suite("fast"), custom], body=MARKED,
                **{"check.py": MARKED, ".gitignore": "ran.txt\n"})
target = bad / ".agent" / dc_verify.RECORDS_NAME
with queue_dir():
    for label, raw in (("not JSON", b'{"tier:final": {"status": "not-run"'), ("a list", b"[]\n"),
                       ("an empty file", b""),
                       ("a damaged tier record", b'{"tier:final": "pass"}')):
        target.write_bytes(raw)
        for how, out in (
                ("a tier run", verify(bad, "--tier", "fast")),
                ("--record", verify(bad, "--record", "custom", "--status", "pass", "--digest",
                                    dc_verify.digest_for(custom["argv"], "."))),
                ("dc_run --record", dc_run_record(bad, custom))):
            check(f"{label}: {how} is refused and the file kept",
                  refused(out, bad, raw) and not (bad / "ran.txt").exists(), out.stdout + out.stderr)
    for label, call in (("save_record", lambda: dc_verify.save_record(bad / ".agent", "custom", "d",
                                                                      "pass", "")),
                        ("spend_final", lambda: dc_verify.spend_final(bad / ".agent", ["custom"]))):
        try:
            call()
            got = "no refusal"
        except _dcio.DcError as exc:
            got = str(exc)
        check(f"{label} refuses a damaged file and keeps it",
              got.startswith(DAMAGE) and target.read_bytes() == b'{"tier:final": "pass"}', got)
    target.unlink()
    out = verify(bad, "--tier", "fast")
    check("no records file: the run works and writes one as before",
          out.returncode == 0 and (bad / "ran.txt").exists() and saved(bad, "tier:fast")["status"] == "pass",
          out.stdout + out.stderr)

    broke = real_repo("broke", [suite("fast"), custom], body=BREAK, **{"check.py": BREAK})
    out = verify(broke, "--tier", "fast")
    check("a file damaged during a tier run: no pass is printed, the file is kept",
          refused(out, broke, b"{"), out.stdout + out.stderr)
    (broke / ".agent" / dc_verify.RECORDS_NAME).unlink()
    out = dc_run_record(broke, custom)
    check("a file damaged during a dc_run --record run: no pass is recorded or printed",
          refused(out, broke, b"{") and "recorded custom" not in out.stdout, out.stdout + out.stderr)

# --- a check that never ran is not a failure, and is never forgotten -------------
NOT_RUN_LINE = "NOT RUN: the "


def held(root):
    return dc_verify.record_hold(root)


with queue_dir():
    asks = real_repo("never-ran", [custom], **{"check.py": "print('ok')\n"})
    out = verify(asks, "--tier", "milestone")
    rec = saved(asks, "tier:milestone")
    check("a check that needs approval is saved as not run, and holds",
          out.returncode == 4 and rec["status"] == "not-run" and rec["tree"] is None
          and held(asks).startswith(NOT_RUN_LINE), f"{out.returncode} {rec} {held(asks)}")
    out = verify(asks, "--tier", "final")
    check("a later run in which nothing ran does not lift the hold",
          out.returncode == 4 and "milestone and final" in held(asks), held(asks))
    made = dc_run_record(asks, custom, "--final")
    out = verify(asks, "--tier", "final")
    check("once approved, run and passed, nothing holds",
          made.returncode == 0 and out.returncode == 0 and held(asks) == "",
          made.stdout + out.stdout + held(asks))

    red = suite(argv=[*SUITE, "bad"])
    mixed = real_repo("mixed", [red, custom], "import sys\nraise SystemExit('bad' in sys.argv)\n",
                      **{"check.py": "print('ok')\n"})
    out = verify(mixed, "--tier", "milestone")
    check("a failure beside a check that never ran holds",
          out.returncode == 4 and held(mixed).startswith(NOT_RUN_LINE), out.stdout + held(mixed))
    check("and still counts as failed on these files", dc_review.failed_tier(mixed) == "milestone",
          str(saved(mixed, "tier:milestone")))

    missing = real_repo("unsafe", [suite(argv=["pytest", "a;b"])])
    out = verify(missing, "--tier", "milestone")
    check("a refused command is not run, not failed",
          saved(missing, "tier:milestone")["status"] == "not-run", out.stdout)

records({"tier:milestone": {"status": "fail", "never_ran": True, "when": "2026-01-01T00:00:01+00:00"},
         "tier:fast": {"status": "not-run", "when": "2026-01-01T00:00:00+00:00"}})
check("a flagged fail holds its own tier, and lifts the weaker one's",
      dc_verify.open_not_run(nr) == ["milestone"], str(dc_verify.open_not_run(nr)))

idle = real_repo("idle", [], **{"ruff.toml": "", ".gitignore": ".agent/\n"})
for step in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "commit", "-qm", "all", "--allow-empty"]):
    subprocess.run(["git", *step], cwd=idle, capture_output=True, check=True)
dc_verify.save_record(idle / ".agent", "tier:fast", "d", "not-run", "")
out = verify(idle, "--tier", "fast")
check("a run that only skipped does not lift a hold",
      "no changed files" in out.stdout and held(idle).startswith(NOT_RUN_LINE), out.stdout + held(idle))

# --- --base names where committed work starts: what is not committed still counts
(idle / "committed.py").write_text("x = 1\n", encoding="utf-8")
for step in (["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                             "commit", "-qm", "more"]):
    subprocess.run(["git", *step], cwd=idle, capture_output=True, check=True)
(idle / "pytest.py").write_text(STUB + "# edited\n", encoding="utf-8")
(idle / "untracked.py").write_text("x = 1\n", encoding="utf-8")
out = verify(idle, "--discover", "--base", "HEAD")
check("--base HEAD scopes the tracked edit and the untracked file",
      all(n in out.stdout for n in ("pytest.py", "untracked.py")) and "committed.py" not in out.stdout,
      out.stdout + out.stderr)
kept = saved(idle, "tier:fast")
out = verify(idle, "--tier", "fast", "--base", "HEAD~1")
check("--base scopes committed and uncommitted work, and says so",
      "CHANGED: 3 file(s) (base HEAD~1 + working tree)" in out.stdout, out.stdout + out.stderr)
check("a --base run still writes no tier record",
      saved(idle, "tier:fast") == kept and held(idle).startswith(NOT_RUN_LINE), held(idle))
for half in ("base", "working tree"):
    with patch.object(dc_verify, "changed_files", side_effect=lambda root, base, half=half:
                      ([], "unavailable") if bool(base) == (half == "base") else (["a.py"], "x")):
        rc, text, _ = run_main(idle, "--allow-no-state", "--tier", "fast", "--base", "HEAD")
    check(f"--base with an unreadable {half} half is unavailable, not the other half alone",
          "no usable change set" in text and "CHANGED: 0 file(s) (unavailable)" in text, text)

# --- files that change while the checks run ------------------------------------
MOVED = "files changed while the checks ran"
EDITS = "import sys\nopen('data.txt', 'a').write('x')\nraise SystemExit('bad' in sys.argv)\n"
with queue_dir():
    for label, argv, code, status in (("a pass", SUITE, 6, "not-run"), ("a failure", [*SUITE, "bad"], 2, "fail")):
        moving = real_repo("moving-" + status, [suite(argv=argv)], EDITS, **{"data.txt": ""})
        out = verify(moving, "--tier", "milestone")
        rec = saved(moving, "tier:milestone")
        log = (moving / ".agent" / "verify.log").read_text(encoding="utf-8")
        check(f"{label} over files that changed is not bound to the new tree",
              out.returncode == code and MOVED in out.stdout and MOVED in log and "RESULT: PASS" not in out.stdout
              and rec["status"] == status and rec["tree"] is None, f"{out.returncode} {out.stdout} {rec}")
    out = verify(moving, "--tier", "milestone", "--fix")
    check("--fix says nothing about changed files", out.returncode == 2 and MOVED not in out.stdout, out.stdout)
    caching = real_repo("caching", [suite()], "import os\nos.makedirs('__pycache__', exist_ok=True)\n"
                        "open('__pycache__/a.pyc', 'a').write('x')\n")
    out = verify(caching, "--tier", "milestone")
    check("what a run caches is not a change",
          out.returncode == 0 and saved(caching, "tier:milestone")["status"] == "pass", out.stdout)

# --- inside another queued run nothing is reused -------------------------------
with queue_dir():
    nest = real_repo("nested", [suite()])
    reusing(nest, "--tier", "milestone")
    with patch.dict(os.environ, {"DC_SLOT": "outer"}):
        out = reusing(nest, "--tier", "milestone")
    check("a run inside a queued run reuses no pass",
          out.returncode == 0 and "reused" not in out.stdout, out.stdout + out.stderr)

    # --- a command the queue cannot start --------------------------------------
    with patch.object(dc_run, "execute",
                      return_value=dc_run.Result("FAIL", None, 0.0, 0.0, 0, "it could not start")):
        row = dc_verify.run_entry(suite(), nest, nest / ".agent", final=True, classic=False)
    check("a check that could not be started is refused, not failed",
          row["status"] == dc_verify.UNSAFE and row["detail"] == "it could not start", str(row))

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
