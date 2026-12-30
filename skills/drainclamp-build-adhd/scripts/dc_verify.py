#!/usr/bin/env python3
"""Tiered verification for DrainClamp & Build.

Tiers: `fast` during the Red-Green loop (diff-scoped tests plus check-only
refiners), `milestone` at milestone close, `final` for the full suite and lint.

Three rules do most of the work here:

**The repository is not an authority.** `DC:VERIFY` is command text stored in a
repository file, so schema v1 stores no trust field and none is believed. Only
commands matching the runner/refiner allowlist execute. Anything else is handed
back to the agent as `APPROVAL-REQUIRED` with a digest, run through the host's
own approval path, and recorded against that digest.

**Configured, not merely present.** A `requirements.txt` mentioning nothing
about pytest does not make pytest a required runner; it makes it
`UNDISCOVERED`. Only a declared configuration turns absence into
`MISSING-REQUIRED`.

**Exit 0 is not universally a pass.** `gofmt -l` exits 0 while listing the files
it would rewrite, so each allowlist entry declares its own verdict rule.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

import _dcio
import dc_registry
import dc_reuse
import dc_run
import dc_state
from _dcio import DcError

VERIFY_LOG = "verify.log"
RECORDS_NAME = "verify-records.json"
# Records keyed `tier:<tier>` hold the last tier outcome and the tree it ran
# against, so Gate 6 can refuse to review code Gate 3 has not passed.
TIER_RECORD_PREFIX = "tier:"
MAX_OUTPUT_LINES = 10
MAX_ROWS = 6

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
MISSING_REQUIRED = "MISSING-REQUIRED"
UNDISCOVERED = "UNDISCOVERED"
UNSAFE = "UNSAFE-COMMAND"
APPROVAL = "APPROVAL-REQUIRED"
TIMEOUT = "TIMEOUT"
NOT_RUN = dc_run.NOT_RUN  # never got its turn in the queue: neither a pass nor a fail
# Nothing was started for these, so the check neither passed nor failed.
NEVER_RAN = {NOT_RUN, APPROVAL, UNSAFE, MISSING_REQUIRED}

EXIT_CODE = "exit-code"
NON_EMPTY_STDOUT = "non-empty-stdout"

TIER_ORDER = {"fast": 0, "milestone": 1, "final": 2}

PY_EXES = {"python", "python3", "py"}
NODE_PMS = {"npm", "yarn", "pnpm"}


def exe_name(argv: list[str]) -> str:
    """Basename of argv[0], lowercased, without a Windows launcher suffix."""
    raw = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".ps1"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)]
    return raw


# --------------------------------------------------------------------------
# Allowlist
#
# Each entry answers two questions: may this command run without host approval,
# and how is its verdict read? The second question is not decoration —
# `gofmt -l` exits 0 while printing the files it would rewrite, so reading its
# exit code alone reports a clean tree that is not clean.
# --------------------------------------------------------------------------


def _is_pytest(argv: list[str]) -> bool:
    exe = exe_name(argv)
    return exe == "pytest" or (exe in PY_EXES and argv[1:3] == ["-m", "pytest"])


def _is_go_test(argv: list[str]) -> bool:
    return exe_name(argv) == "go" and len(argv) > 1 and argv[1] == "test"


def _is_cargo_test(argv: list[str]) -> bool:
    return exe_name(argv) == "cargo" and len(argv) > 1 and argv[1] == "test"


def _is_pm_test(argv: list[str]) -> bool:
    if exe_name(argv) not in NODE_PMS:
        return False
    tail = [a for a in argv[1:] if not a.startswith("-")]
    return tail[:1] == ["test"] or tail[:2] == ["run", "test"]


def _is_ruff_check(argv: list[str]) -> bool:
    return (exe_name(argv) == "ruff" and len(argv) > 1 and argv[1] == "check"
            and not {"--fix", "--unsafe-fixes"} & set(argv))


def _is_black_check(argv: list[str]) -> bool:
    return exe_name(argv) == "black" and "--check" in argv


def _is_eslint(argv: list[str]) -> bool:
    exe = exe_name(argv)
    if exe == "npx":
        exe = exe_name(argv[1:]) if len(argv) > 1 else ""
    return exe == "eslint" and "--fix" not in argv


def _is_tsc(argv: list[str]) -> bool:
    exe = exe_name(argv)
    if exe == "npx":
        exe = exe_name(argv[1:]) if len(argv) > 1 else ""
    return exe == "tsc" and "--noEmit" in argv


def _is_gofmt(argv: list[str]) -> bool:
    return (exe_name(argv) == "gofmt" and "-l" in argv
            and all(not arg.startswith("-") or arg in {"-l", "-d", "-e", "-s"}
                    for arg in argv[1:]))


ALLOWLIST = (
    ("pytest", _is_pytest, EXIT_CODE),
    ("go test", _is_go_test, EXIT_CODE),
    ("cargo test", _is_cargo_test, EXIT_CODE),
    ("package-manager test", _is_pm_test, EXIT_CODE),
    ("ruff check", _is_ruff_check, EXIT_CODE),
    ("black --check", _is_black_check, EXIT_CODE),
    ("eslint", _is_eslint, EXIT_CODE),
    ("tsc --noEmit", _is_tsc, EXIT_CODE),
    # Output-sensitive: exit 0 with output means "these files are unformatted".
    ("gofmt -l", _is_gofmt, NON_EMPTY_STDOUT),
)


def classify(argv: list[str]) -> tuple[str, str] | None:
    """(allowlist name, verdict rule), or None when host approval is needed."""
    for name, matcher, rule in ALLOWLIST:
        try:
            if matcher(argv):
                return name, rule
        except (IndexError, TypeError):
            continue
    return None


def digest_for(argv: list[str], cwd: str) -> str:
    canonical = json.dumps({"argv": argv, "cwd": cwd}, sort_keys=True,
                           separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------
# Changed-file set
# --------------------------------------------------------------------------


def git_lines(root: Path, *args: str) -> list[str] | None:
    try:
        done = subprocess.run(["git", *args], cwd=str(root), capture_output=True,
                              text=True, encoding="utf-8", errors="strict", timeout=60)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.split("\0") if "-z" in args else done.stdout.splitlines()


def git_ref(base: str) -> str:
    """A `--base` value, refused when git would read it as an option.

    `git diff -x...HEAD` is not a ref; a value like `--output=<path>` makes git write
    a file. The ref goes before `--`, so nothing else stops it.
    """
    if base.startswith("-"):
        raise DcError(f"--base must name a git ref, not an option: {base!r}",
                      _dcio.EXIT_UNSAFE_COMMAND)
    return base


def changed_files(root: Path, base: str | None) -> tuple[list[str], str]:
    """(repo-relative paths, how they were derived).

    Default is the working state: staged, unstaged, renamed and untracked,
    respecting ignore rules. `--base` switches to branch-relative. When neither
    is available the caller falls back to configured checks rather than guessing
    an empty change set — an empty set would silently verify nothing.
    """
    prefix = _dcio.git_prefix(root)
    scope = _dcio.scope_args(prefix)
    rel_flag = ["--relative"] if prefix else []  # project-relative, siblings excluded
    if base:
        git_ref(base)
        lines = git_lines(root, "diff", "--name-only", "--no-renames", *rel_flag, "-z", f"{base}...HEAD", *scope)
        if lines is None:
            lines = git_lines(root, "diff", "--name-only", "--no-renames", *rel_flag, "-z", base, *scope)
        if lines is None:
            return [], "unavailable"
        return sorted({ln for ln in lines if ln}), f"base {base}"

    lines = git_lines(root, "status", "--porcelain", "-z", "-uall", *scope)
    if lines is None:
        return [], "unavailable"
    found: set[str] = set()
    fields = iter(lines)
    for line in fields:
        if len(line) < 4:
            continue
        # Status paths stay repo-relative whatever the cwd; make them project-relative.
        names = [line[3:]]
        if "R" in line[:2] or "C" in line[:2]:
            source = next(fields, "")
            if source:
                names.append(source)
        found.update(p for p in (_dcio.project_path(n, prefix) for n in names) if p)
    return sorted(found), "working tree"


def _tree_parts(root: Path) -> dict | None:
    """HEAD plus the content of every changed file, outside `.agent/`.

    A host-approved record vouches for the tree it ran against, not only the
    command. Without this a record kept passing a tier after the code it
    tested had changed. None when git cannot say, so no record can match.
    """
    head = git_lines(root, *_dcio.project_head(root))
    changed, how = changed_files(root, None)
    if how == "unavailable":
        return None
    parts = {"head": head[0] if head else "", "files": {}}
    prefix = _dcio.git_prefix(root)
    if prefix:
        parts["prefix"] = prefix  # two projects in one repo never share a record
    for rel in changed:
        if rel == ".agent" or rel.startswith(".agent/"):
            continue
        try:
            parts["files"][rel] = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        except OSError:
            parts["files"][rel] = "gone"
    return parts


def _digest_tree(parts: dict | None) -> str | None:
    if parts is None:
        return None
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def tree_fingerprint(root: Path) -> str | None:
    return _digest_tree(_tree_parts(root))


def _object_ids(root: Path, rels: list[str]) -> list[str] | None:
    """Git object ids of the working files through git's clean filters, in order; None on failure."""
    prefix = _dcio.git_prefix(root)
    # hash-object reads stdin paths from the repository top, whatever folder it starts in.
    top = root.resolve()
    for _ in range(prefix.count("/")):
        top = top.parent
    try:
        done = subprocess.run(["git", "-c", "core.safecrlf=false", "hash-object", "--stdin-paths"],
                              cwd=str(top), capture_output=True,
                              input="".join(f"{prefix}{p}\n" for p in rels).encode("utf-8"), timeout=60)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    ids = done.stdout.decode("ascii", errors="replace").split()
    return ids if done.returncode == 0 and len(ids) == len(rels) else None


def _nested_head(path: Path) -> list[str] | None:
    """The HEAD of a repository inside this one, or None while it has no commit. OSError when
    git cannot say: a fail must keep holding, and any value here would let it lapse."""
    got = git_lines(path, "rev-parse", "--show-prefix", "HEAD")
    if got and len(got) == 2 and not got[0]:  # a prefix: git answered for the repository around it
        return got[1:]
    # No commit yet: git reads this repository, HEAD names a branch, and no ref has that name.
    ref = git_lines(path, "symbolic-ref", "-q", "HEAD")
    if ref and git_lines(path, "rev-parse", "--show-prefix") == [""]:
        try:
            done = subprocess.run(["git", "show-ref"], cwd=str(path), capture_output=True, timeout=60)
        except subprocess.SubprocessError:
            done = None
        # 1 is "no refs at all"; a ref git cannot read makes it fail otherwise.
        if done and done.returncode in (0, 1) and ref[0].encode("utf-8") not in done.stdout.split():
            return None
    raise OSError("git cannot say the HEAD of a nested repository")


def content_fingerprint(root: Path) -> str | None:
    """The content of every tracked and new unignored file outside `.agent/`, as git would
    store it: the same before and after a commit of it. Only a fail is matched on this; a
    pass needs `tree_fingerprint`. None when git cannot say.
    """
    listed = git_lines(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", ".")
    if listed is None:
        return None
    files: dict = {}
    plain: list[str] = []
    try:
        for rel in sorted({name.rstrip("/") for name in listed if name}):
            if rel.split("/")[0] == _dcio.AGENT_DIR_NAME or dc_reuse._cached(rel):
                continue
            path = root / rel
            if path.is_symlink():
                files[rel] = "link " + os.readlink(path)
            elif path.is_dir():  # a repository inside this one: its commit is its content
                files[rel] = _nested_head(path) if (path / ".git").exists() else None
            elif not path.is_file():
                continue  # deleted, committed or not
            elif "\n" in rel or rel.startswith('"'):  # git would not read the name from a list
                files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                plain.append(rel)
    except OSError:
        return None
    ids = _object_ids(root, plain) if plain else []
    if ids is None:
        return None
    files.update(zip(plain, ids))
    return _digest_tree({"prefix": _dcio.git_prefix(root), "files": files})


def fail_stands(root: Path, rec: dict, tree: str | None, content=None) -> str:
    """Whether this fail record still counts: "" no, "same" it was on these files,
    "unknown" git cannot say (now, or when it was saved), which holds too."""
    if rec.get("unknown"):
        return "unknown"
    was, stored = rec.get("tree"), rec.get("content")
    if not was and not stored:
        return ""  # the files moved while it ran, or no check ran: it names no files
    if tree is None:
        return "unknown"
    if was == tree:
        return "same"
    if not stored:
        return ""
    now = content() if content else content_fingerprint(root)
    return "unknown" if now is None else "same" if now == stored else ""


def _as_saved(item) -> bool:
    """Whether `item` is what `_earlier_fails` writes."""
    return (isinstance(item, dict) and set(item) <= {"tree", "content", "unknown", "when", "during"}
            and item.get("unknown", True) is True
            and all(isinstance(item[k], str) for k in ("content", "when", "during") if k in item)
            and isinstance(item.get("tree"), (str, type(None)))
            and _files_of(item) is not None)


def _odd_marks(rec: dict) -> bool:
    return any(k in rec and not (rec[k] and isinstance(rec[k], str)) for k in ("during", "run", "pending"))


def _odd_earlier(rec: dict) -> bool:
    """Whether the record holds an `earlier` that `save_record` did not write."""
    if _odd_marks(rec) or "earlier" not in rec:
        return _odd_marks(rec)
    earlier = rec["earlier"]
    return not (rec.get("status") != "pass" and isinstance(earlier, list) and earlier
                and all(map(_as_saved, earlier)))


def kept_fails(rec: dict) -> list[dict]:
    """The fails a record holds, newest first: itself when it is one, then the earlier ones
    for other files, which a tier record carries until it passes. An `earlier` that cannot be
    read holds like an unknown fail, so that damage never lifts a hold."""
    earlier = rec.get("earlier")
    out = [rec] if rec.get("status") == "fail" else []
    out += [f for f in earlier if _as_saved(f)] if isinstance(earlier, list) else []
    if _odd_earlier(rec):  # no time to go by: no final pass counts as newer
        when = rec.get("when")
        out.append({"unknown": True, "when": when if isinstance(when, str) and not _odd_marks(rec) else "9999"})
    return out


def earlier_forged(was: dict, new: dict) -> bool:
    """Whether the kept fails of a tier record changed as no run changes them: `was` as
    `slim_fix` pinned it (one cut before it held `kept` cannot tell). A run only moves `when`
    forward, so one missing or older than the pinned one (`when`, `kept_when`) was written
    by hand; a pin without `kept_when` is checked by files alone."""
    if _odd_earlier(new):
        return True
    if not isinstance(was.get("kept"), list):
        return False
    times = was.get("kept_when")
    if isinstance(times, list):
        latest: dict = {}
        for fail in kept_fails(new):
            files = _files_of(fail)
            latest[files] = max(latest.get(files, ""), _when_of(fail))
        if _when_of(new) < _when_of(was) or any(
                latest.get(tuple(f), when) < when for f, when in zip(was["kept"], times)):
            return True
    old = {tuple(f) for f in was["kept"]}
    now = {_files_of(f) for f in kept_fails(new)}
    if all(was.get(k) == new.get(k) for k in ("tree", "status", "when")):
        return old != now  # no run since the pin
    return new.get("status") != "pass" and not old <= now


def _when_of(rec: dict) -> str:
    """A record's time, "" when it has none; all are UTC in one format, so text order is time."""
    when = rec.get("when")
    return when if isinstance(when, str) else ""


def _files_of(rec: dict) -> tuple | None:
    """Which files a fail names, as `fail_stands` reads it; None when it names none."""
    if rec.get("unknown"):
        return ("unknown",)
    for key in ("content", "tree"):
        if rec.get(key):
            return (key, str(rec[key]))
    return None


def _earlier_fails(old, new: dict) -> list[dict]:
    """What `new` carries over from `old`: each set of failed files once, with its latest time.
    No cap, since a dropped fail would lift a hold."""
    seen = {_files_of(new)} if new["status"] == "fail" else set()
    out = []
    for rec in kept_fails(old) if isinstance(old, dict) else []:
        files = _files_of(rec)
        if files and files not in seen:
            seen.add(files)
            out.append({k: rec[k] for k in ("tree", "content", "unknown", "when", "during") if k in rec})
    return out


def _tree_moved(before: dict | None, after: dict | None) -> bool:
    """Whether a file changed between the two looks; what a run caches does not count."""
    def seen(parts):
        return parts and {**parts, "files": {k: v for k, v in parts["files"].items()
                                             if not dc_reuse._cached(k)}}
    return seen(before) != seen(after)


# --------------------------------------------------------------------------
# Discovery — configured, not merely present
# --------------------------------------------------------------------------


def read_json(path: Path) -> dict:
    try:
        return json.loads(_dcio.read_text(path) or "{}")
    except json.JSONDecodeError:
        return {}


def pytest_configured(root: Path) -> bool:
    """Configured, not merely importable somewhere on the machine.

    A `requirements.txt` that never mentions pytest leaves it `UNDISCOVERED`
    rather than `MISSING-REQUIRED` — absence is only a failure when the
    repository said it needed the tool.
    """
    if (root / "pytest.ini").is_file():
        return True
    if "[pytest]" in (_dcio.read_text(root / "tox.ini") or ""):
        return True
    if "[tool:pytest]" in (_dcio.read_text(root / "setup.cfg") or ""):
        return True
    pyproject = _dcio.read_text(root / "pyproject.toml") or ""
    if "[tool.pytest.ini_options]" in pyproject or "pytest" in pyproject:
        return True
    requirements = _dcio.read_text(root / "requirements.txt") or ""
    return any(line.strip().lower().startswith("pytest")
               for line in requirements.splitlines())


def node_test_configured(root: Path) -> bool:
    data = read_json(root / "package.json")
    if "test" in data.get("scripts", {}):
        return True
    declared = set(data.get("dependencies", {})) | set(data.get("devDependencies", {}))
    return bool(declared & {"jest", "vitest", "mocha"})


# --------------------------------------------------------------------------
# pytest-xdist: side by side, only when the entry's own Python has it
#
# Folders and files are looked at, nothing is run: the repository is not an
# authority. "Not found" is the safe answer, because a wrong -n stops pytest.
# --------------------------------------------------------------------------

MAX_WORKERS = 4
ADDOPTS_FILES = ("pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml")
# Options that make a run a part run, or that pytest refuses next to -n.
_PART_RUN = re.compile(r"-[qvxs]*[km]|--(lf|last-failed|sw|stepwise|pdb)")
_HAS_N = re.compile(r"-[qvxs]*n|--numprocesses|(-p)?no:xdist")
# Their value may be a file: it does not name a test.
_TAKES_FILE = {"-c", "--junitxml", "--junit-xml", "--ignore", "--deselect", "--confcutdir",
               "--log-file", "--cov-config", "--result-log"}


def has_xdist(exe: Path) -> bool | None:
    """Whether the Python that `exe` belongs to has xdist; None when no pytest is found there."""
    prefix = exe.parent.parent if exe.parent.name.lower() in ("scripts", "bin") else exe.parent
    # A venv, or this switch, leaves the per-user folder out.
    no_user = bool(os.environ.get("PYTHONNOUSERSITE")) or (prefix / "pyvenv.cfg").is_file()
    user = os.environ.get("PYTHONUSERBASE") or (
        Path(os.environ.get("APPDATA") or Path.home()) / "Python" if os.name == "nt"
        else Path.home() / ".local")
    named = re.match(r"python(\d\.\d+)", exe.name)
    versions = [named[1]] if named else sorted(
        d.name[6:] for lib in ("lib", "lib64") for d in (prefix / lib).glob("python3.*"))
    groups = []  # site folders, one list per Python that `exe` could be
    for ver in dict.fromkeys(versions):
        roots = [prefix, prefix / "local"] if prefix.name == "usr" else [prefix]
        sites = [r / lib / name / kind for r in roots for lib in ("lib", "lib64")
                 for name in (f"python{ver}", "python3") for kind in ("site-packages", "dist-packages")]
        if not no_user:
            sites.append(Path(user) / "lib" / f"python{ver}" / "site-packages")
        groups.append(sites)
    if not groups:  # Windows
        sites = [prefix / "Lib" / "site-packages", prefix / "site-packages"]
        tag = re.fullmatch(r"(?i)python(\d+)", prefix.name)
        if tag and not no_user:
            sites.append(Path(user) / f"Python{tag[1]}" / "site-packages")
        groups.append(sites)
    found = [any((d / "xdist" / "plugin.py").is_file() for d in sites)
             for sites in groups if any((d / "_pytest").is_dir() for d in sites)]
    return all(found) if found else None


def addopts_has_n(folder: Path) -> bool:
    """True when the project's own addopts already chooses -n (or switches xdist off)."""
    for name in ADDOPTS_FILES:
        text = _dcio.read_text(folder / name) or ""
        text = re.sub(r"(?m)^[ \t]*[#;].*\n?", "", text)
        # A list may close at the margin; other values go on in indented lines.
        for value in re.findall(r"(?m)^[ \t]*addopts[ \t]*[=:][ \t]*"
                                r"(\[[^\]]*\]|.*(?:\n[ \t]+.*)*)", text):
            if any(_HAS_N.match(t) for t in re.split(r"[\s\"',\[\]]+", value)):
                return True
    return False


def full_suite(root: Path, argv: list[str], cwd: str) -> bool:
    """A pytest run that names no file or test id and filters nothing."""
    if not _is_pytest(argv):
        return False
    args = argv[1:] if exe_name(argv) == "pytest" else argv[3:]
    return not any(_PART_RUN.match(a) for a in args) and not any(
        "::" in a or a.endswith(".py") or os.path.isfile(root / cwd / a)
        for before, a in zip(["", *args], args)
        if not a.startswith("-") and before not in _TAKES_FILE)


def side_by_side(root: Path, argv: list[str], cwd: str) -> tuple[bool, list[str]] | None:
    """(xdist is there, the argv with -n) for a full pytest run without -n, else None."""
    workers = min(MAX_WORKERS, os.cpu_count() or 1)
    if workers < 2 or os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        return None
    try:
        if not full_suite(root, argv, cwd) or any(_HAS_N.match(a) for a in argv[1:]):
            return None
        workdir = _dcio.resolve_cwd(cwd, root)
        exe = _resolved_executable(argv[0], workdir)  # the one run_entry would start
        there = None if exe is None else has_xdist(exe)
        if there is None or addopts_has_n(root) or addopts_has_n(workdir):
            return None
    except (DcError, OSError, RuntimeError, UnicodeError):  # RuntimeError: no home folder
        return None
    dist = [] if any(a.startswith("--dist") for a in argv) else ["--dist", "loadfile"]
    return there, [*argv, "-n", str(workers), *dist]


def xdist_advice(root: Path, entries: list[dict], adds_n: bool = False) -> str:
    """One line naming the exact change, or "". Advice only: nothing is installed or rewritten.

    The first full-suite pytest entry decides: stored ones come before discovered ones.
    """
    try:
        entry = next((e for e in entries
                      if full_suite(root, e["argv"], e.get("cwd", "."))), None)
        hit = entry and side_by_side(root, entry["argv"], entry.get("cwd", "."))
    except (OSError, ValueError):
        return ""  # advice never changes a run
    if not hit or (adds_n and hit[0]):
        return ""
    there, argv = hit
    if there:
        return f"ADVICE: {entry['id']} can run side by side: set its argv to {json.dumps(argv)}"
    return (f"ADVICE: {entry['id']} could run side by side: install pytest-xdist for the Python "
            f"that runs it, then set its argv to {json.dumps(argv)}")


def discover(root: Path, changed: list[str]) -> list[dict]:
    """Configured runners and check-only refiners, as DC:VERIFY-shaped entries."""
    entries: list[dict] = []
    changed_py = [p for p in changed if p.endswith((".py", ".pyi"))]
    changed_js = [p for p in changed if p.endswith((".js", ".jsx", ".ts", ".tsx"))]

    if pytest_configured(root):
        hit = side_by_side(root, ["pytest"], ".")
        entries.append({"id": "pytest", "argv": hit[1] if hit and hit[0] else ["pytest"],
                        "cwd": ".", "tier": "milestone"})
        scoped = [p for p in changed_py if "test" in Path(p).name.lower()]
        if scoped:
            entries.append({"id": "pytest-changed", "argv": ["pytest", *scoped],
                            "cwd": ".", "tier": "fast"})
    if node_test_configured(root):
        entries.append({"id": "npm-test", "argv": ["npm", "test"], "cwd": ".",
                        "tier": "milestone"})
    if (root / "go.mod").is_file():
        entries.append({"id": "go-test", "argv": ["go", "test", "./..."], "cwd": ".",
                        "tier": "milestone"})
        entries.append({"id": "gofmt", "argv": ["gofmt", "-l", "."], "cwd": ".",
                        "tier": "fast"})
    if (root / "Cargo.toml").is_file():
        entries.append({"id": "cargo-test", "argv": ["cargo", "test"], "cwd": ".",
                        "tier": "milestone"})

    ruff_configured = any((root / name).is_file() for name in ("ruff.toml", ".ruff.toml")) \
        or "[tool.ruff" in (_dcio.read_text(root / "pyproject.toml") or "")
    if ruff_configured:
        entries.append({"id": "ruff", "argv": ["ruff", "check", *(changed_py or ["."])],
                        "cwd": ".", "tier": "fast"})
        entries.append({"id": "ruff-final", "argv": ["ruff", "check", "."],
                        "cwd": ".", "tier": "final"})
    if any(root.glob(".eslintrc*")) or any(root.glob("eslint.config.*")):
        entries.append({"id": "eslint", "argv": ["eslint", *(changed_js or ["."])],
                        "cwd": ".", "tier": "fast"})
        entries.append({"id": "eslint-final", "argv": ["eslint", "."],
                        "cwd": ".", "tier": "final"})
    if any(root.glob("tsconfig*.json")):
        entries.append({"id": "tsc", "argv": ["tsc", "--noEmit"], "cwd": ".",
                        "tier": "milestone"})
    return entries


# --------------------------------------------------------------------------
# Records — the approval handoff
# --------------------------------------------------------------------------


def records_path(agent: Path) -> Path:
    return agent / RECORDS_NAME


def load_records(agent: Path) -> dict:
    """The records; none from a damaged file, so that nothing in it can count as a pass."""
    try:
        data = json.loads(_dcio.read_text(records_path(agent)) or "{}")
    except ValueError:  # not JSON, or not UTF-8
        return {}
    return data if isinstance(data, dict) else {}


def open_not_run(root: Path) -> list[str]:
    """Tiers last recorded as not run, with no later result of the same or a stronger tier.

    Times are whole seconds, so a result in the same second does not count as later.
    """
    try:
        records = load_records(Path(root) / _dcio.AGENT_DIR_NAME)
    except OSError:
        return []
    return _open_tiers(records)


def _open_tiers(records: dict) -> list[str]:
    found = {t: records[TIER_RECORD_PREFIX + t] for t in TIER_ORDER
             if isinstance(records.get(TIER_RECORD_PREFIX + t), dict)}
    return [t for t, rec in found.items()
            if (rec.get("status") == "not-run" or rec.get("never_ran")) and not any(
        TIER_ORDER[other] >= TIER_ORDER[t] and late.get("status") in ("pass", "fail")
        and str(late.get("when", "")) > str(rec.get("when", ""))
        and not (rec.get("during") and late.get("run") == rec["during"])  # under way at its save
        for other, late in found.items())]


def record_hold(root: Path) -> str:
    """Why the records allow no pass and no close: one line, "" when nothing holds.

    A check that never ran holds, and so does a records file that can't be trusted: only
    a missing file is quiet. Every reader that could count a pass asks here.
    """
    path = records_path(Path(root) / _dcio.AGENT_DIR_NAME)
    records, damage = None, ""
    try:
        text = _dcio.read_text(path)
        if text is None and not os.path.lexists(path):
            return ""
        records = json.loads(text) if text is not None else None
        if text is None:
            damage = "can't be opened"
    except (ValueError, RecursionError):  # not JSON, or not UTF-8
        damage = "is not JSON or UTF-8"
    except OSError:
        damage = "can't be opened"
    if not damage and not isinstance(records, dict):
        damage = "is not an object"
    if not damage:
        for key, rec in records.items():
            if key.startswith(TIER_RECORD_PREFIX) and not (
                    isinstance(rec, dict) and rec.get("status") in ("pass", "fail", "not-run")):
                damage = f"holds a damaged {_dcio.collapse(key, 40)} record"
                break
    if damage:
        return (f"DAMAGED RECORDS: {_dcio.AGENT_DIR_NAME}/{RECORDS_NAME} {damage}; "
                "move that file away, then run the tier again")
    tiers = _open_tiers(records)  # weakest first: running the last one covers the others
    if not tiers:
        return ""
    named = " and ".join(tiers) + (" checks" if len(tiers) > 1 else " check")
    return f"NOT RUN: the {named} never ran; run dc_verify.py --tier {tiers[-1]} again"


def refuse_damaged(agent: Path, outcome: str) -> None:
    """Whatever would rewrite the records asks here first: a damaged file loads as empty,
    so a rewrite would drop, without a word, whatever it held."""
    hold = record_hold(agent.parent)
    if hold.startswith("DAMAGED RECORDS:"):
        raise DcError(f"{hold}. {outcome}", _dcio.EXIT_INTERNAL)


def spend_final(agent: Path, ids: list[str]) -> None:
    """A --final approval record counts once at the final tier; its result stays."""
    with _dcio.FileLock(agent):
        refuse_damaged(agent, "Nothing was recorded.")
        records = load_records(agent)
        for rid in ids:
            if isinstance(records.get(rid), dict):
                records[rid].pop("final", None)
        _dcio.atomic_write(records_path(agent), json.dumps(records, indent=2) + "\n")


def stored_log(root: Path, log: str) -> str:
    """A record's log path as it may be kept: an absolute one names the user's folder.

    Inside the project it is kept relative to it, outside as the file name only. A path that
    is already relative stays as it is.
    """
    win = PureWindowsPath(log)  # reads both kinds of slash on every platform
    if not (win.anchor or ".." in win.parts):
        return log
    if win.drive and not Path(log).drive:  # a Windows path read elsewhere
        return win.name
    full, base = (root / log).resolve(), root.resolve()
    return full.relative_to(base).as_posix() if _dcio.is_within(full, base) else win.name


def clean_record(root: Path, rec):
    """The record with its log path as `stored_log` keeps it."""
    if isinstance(rec, dict) and isinstance(rec.get("log"), str) and rec["log"]:
        return {**rec, "log": stored_log(root, rec["log"])}
    return rec


def _pin_hash(rec) -> str:
    return hashlib.sha256(json.dumps(rec, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def record_pin(root: Path, rec) -> str:
    """What a Gate 6 fix pins a record with; dropping an old log path does not move it."""
    if isinstance(rec, dict):  # a run that only started changes nothing
        rec = {k: v for k, v in rec.items() if k != "pending"}
    return _pin_hash(clean_record(root, rec))


def slim_fix(root: Path, fix: dict) -> None:
    """Cut a fix's `records_at` to what the forgery check reads: tree, status, when, and for
    a tier record `kept`, the files of the fails it holds (hashes only), with their times in
    `kept_when`.

    Older sidecars hold whole records, log paths included, and may pin over them: such a
    pin is moved to the cleaned record.
    """
    whole, pins = fix.get("records_at"), fix.get("records")
    if not isinstance(whole, dict):
        return
    slim = {}
    for rid, rec in whole.items():
        if isinstance(rec, dict):
            if isinstance(pins, dict) and pins.get(rid) == _pin_hash(rec):
                pins[rid] = record_pin(root, rec)
            when = rec.get("when")  # a pin cut before `when` was kept stays as it is
            kept, times = rec.get("kept"), rec.get("kept_when")
            if str(rid).startswith(TIER_RECORD_PREFIX) and "digest" in rec:  # a whole record
                pairs = [(_files_of(f), _when_of(f)) for f in kept_fails(rec)]
                kept = [list(files) for files, _ in pairs if files]
                times = [at for files, at in pairs if files]
            rec = {"tree": rec.get("tree"), "status": rec.get("status"),
                   **({"when": when} if isinstance(when, str) else {}),
                   **({"kept": kept} if isinstance(kept, list) else {}),
                   **({"kept_when": times} if isinstance(times, list) else {})}
        slim[rid] = rec
    fix["records_at"] = slim


def fail_hash(line: str) -> str:
    """Tells one failure from another without keeping its text, which may name a folder."""
    return "sha256:" + hashlib.sha256(line.encode("utf-8")).hexdigest()[:12] if line else ""


def log_failure(path: Path, text: str | None = None) -> str:
    """The first failure line of a log, or "" when it cannot be read. `text` is what the log
    is to hold, so the file is not read."""
    if text is not None:  # line ends as reading the file back gives them
        return _dcio.first_failure_line(text.replace("\r\n", "\n").replace("\r", "\n"))
    try:
        return _dcio.first_failure_line(_dcio.read_text(path) or "")
    except (OSError, UnicodeError):
        return ""


def _never(rec: dict, tier: bool) -> bool:
    """Whether the record holds a never ran; an entry's start mark (no `last` of its own) doesn't."""
    return bool(rec.get("never_ran") or rec.get("status") == "not-run" and not rec.get("blank")
                and (tier or not rec.get("run") or rec.get("last") == rec.get("run")))


def why_not_saved(agent: Path, entry_id: str) -> str:
    """Why a pass was not written, for the line that says so."""
    rec = load_records(agent).get(entry_id)
    rec = rec if isinstance(rec, dict) else {}
    kinds = [k for k, there in (("a fail", kept_fails(rec)),
             ("a never ran", _never(rec, entry_id.startswith(TIER_RECORD_PREFIX)))) if there]
    held = f", and the record holds {' and '.join(kinds)}" if kinds else ""
    return f"another run saved or is under way{held}; one more run after that frees it"


def save_record(agent: Path, entry_id: str, digest: str, status: str,
                log: str | None, tree: str | None = None, fail: str = "",
                final: bool = False, never_ran: bool = False,
                content: str | None = None, unknown: bool = False,
                run: str = "", by: str = "", log_text: str | None = None,
                pending: tuple | None = None, seen: tuple | None = None,
                replaced: bool = False) -> bool | tuple:
    """`run` marks the run now under way. `by` is the mark of the run that saves, `seen` the
    `_result_key` it saw at its start: a pass is written only if that still holds and no newer
    run owns the record; a fail or never ran is always kept. `log_text` is written to `log` under
    the same lock, after the record. Returns the key written, False when nothing was.
    `pending` is what `mark_pending` gave a tier run; `replaced`: a newer run ended this one."""
    with _dcio.FileLock(agent):
        refuse_damaged(agent, "Nothing was recorded.")
        records = load_records(agent)
        old = records.get(entry_id)
        now = old if isinstance(old, dict) else {}
        mark = bool(run) and not by and not pending  # dc_run's start mark is no hold
        newer = bool(by) and now.get("run") != by  # a newer run owns the record
        theirs = pending and now.get("pending") or now.get("run")  # a tier run marks `pending`
        # a pending mark names its command after the dot; a finished run, the record's digest
        said = str(theirs).partition(".")[2] if pending and now.get("pending") else now.get("digest")
        if replaced and theirs not in (None, pending[0] if pending else by) and said == digest:
            return False
        other = ""
        if pending:
            mine, seen = pending
            other = now.get("pending", "")
            if other == mine:
                other = ""
            # A newer run under way, or one has saved (an older release notes no `run`).
            newer = status != "fail" if other else bool(
                now and mine not in (now.get("pending"), now.get("run")) and _result_key(now) != seen)
            # Its mark was taken over: this run cannot tell what was saved meanwhile.
            newer = newer or status == "pass" and now.get("pending") != mine
            run = mine
        # A pass also needs a record that nothing changed since its run started.
        if status == "pass" and (newer or seen is not None and now and _result_key(now) != seen):
            return False
        run = run or by
        records[entry_id] = {
            "digest": digest,
            "tree": tree,
            "status": status,
            "when": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "log": log or "",
            **({"fail": fail} if fail else {}),
            **({"final": True} if final else {}),
            **({"never_ran": True} if never_ran else {}),
            **({"content": content} if content else {}),
            **({"unknown": True} if unknown else {}),
            **({"run": run} if run else {}),
            **({"pending": other} if other else {}),
            **({"last": run} if run and status != "pass" and not mark else {}),
        }
        if entry_id == TIER_RECORD_PREFIX + "milestone" and status != "pass":
            # A final run under way now started before this hold: its result must not lift it.
            last = records.get(TIER_RECORD_PREFIX + "final")
            if isinstance(last, dict) and last.get("pending"):
                records[entry_id]["during"] = last["pending"]
        if status != "pass":  # a pass lifts them all
            tier, new = entry_id.startswith(TIER_RECORD_PREFIX), records[entry_id]
            never = _never(now, tier)
            if newer and now and now.get("status") != "pass":  # that record and its log stay
                never = never or never_ran or status == "not-run"
                carried = {"earlier": now["earlier"]} if "earlier" in now else {}
                earlier = _earlier_fails({**new, **carried}, now)
                records[entry_id] = {**{k: v for k, v in now.items() if k != "earlier"},
                                     "when": new["when"], "last": run}
                if "during" in new:
                    records[entry_id]["during"] = new["during"]  # the final run under way now
                log_text = None
            else:
                earlier = _earlier_fails(old, new)
            if earlier:
                records[entry_id]["earlier"] = earlier
            if never:
                records[entry_id]["never_ran"] = True
        # Every record, so that paths stored by older releases go too.
        records = {k: clean_record(agent.parent, r) for k, r in records.items()}
        _dcio.atomic_write(records_path(agent), json.dumps(records, indent=2) + "\n")
        # Second, so that a stop in between never leaves an older record beside this log.
        if log_text is not None:
            _dcio.atomic_write(agent / log, log_text)
        return _result_key(records[entry_id])


def is_blank(rec) -> bool:
    """A record made only to hold the mark of a tier's first run. One with a result never is."""
    return (isinstance(rec, dict) and rec.get("blank") is True and rec.get("status") == "not-run"
            and "last" not in rec)  # a hold added to it stays


def _result_key(rec: dict) -> tuple:
    return rec.get("run"), rec.get("when"), rec.get("status"), rec.get("last")


def mark_pending(agent: Path, entry_id: str, digest: str, token: str) -> tuple:
    """Note on a tier's record that a run is under way; the result there stays. Returns which
    result the record holds now, so the save can tell that another run saved since."""
    with _dcio.FileLock(agent):
        refuse_damaged(agent, "Nothing was run.")
        records = load_records(agent)
        rec = records.get(entry_id)
        if not isinstance(rec, dict):
            rec = records[entry_id] = {
                "digest": digest, "tree": None, "status": "not-run", "log": "", "blank": True,
                "when": datetime.now(timezone.utc).replace(microsecond=0).isoformat()}
        rec["pending"] = token
        _dcio.atomic_write(records_path(agent), json.dumps(records, indent=2) + "\n")
        return _result_key(rec)


def drop_pending(agent: Path, entry_id: str, token: str) -> None:
    """A run with nothing to save takes its own mark away, and the record made for it."""
    with _dcio.FileLock(agent):
        refuse_damaged(agent, "Nothing was recorded.")
        records = load_records(agent)
        rec = records.get(entry_id)
        if not isinstance(rec, dict) or rec.get("pending") != token:
            return
        del rec["pending"]
        if is_blank(rec):
            del records[entry_id]
        _dcio.atomic_write(records_path(agent), json.dumps(records, indent=2) + "\n")


STREAKS_NAME = "verify-streaks.json"
STREAK_STATUSES = ("FAIL", "TIMEOUT")


def update_streaks(agent: Path, rows: list[dict], tree: str | None,
                   seen: dict | None = None) -> list[str]:
    """Consecutive failures per check, for the advisor gate's problem trigger.

    The key is the entry id plus its first failure line, so a different failing test in
    the same entry starts a new streak. A rerun on an unchanged tree is not a new
    attempt; a pass clears the streak. Kept apart from the verify records, which Gate 6
    pins. Each counted attempt also settles the newest answered problem consult on that
    check (`passed`), so STUCK and the trial do not hang on the agent remembering to
    report it. `seen` is the file as the tier started: a pass leaves a newer streak alone.
    Returns the lines to print.
    """
    out: list[str] = []
    attempts: dict[str, bool] = {}     # check id -> passed, for counted attempts only
    cleared: dict[str, int] = {}       # check id -> index of its STREAK CLEARED line
    with _dcio.FileLock(agent):
        path = agent / STREAKS_NAME
        try:
            data = json.loads(_dcio.read_text(path) or "{}")
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        for row in rows:
            rid, status = row["id"], row["status"]
            was = data.get(rid) if isinstance(data.get(rid), dict) else None
            if status == PASS:
                if was and isinstance(seen, dict) and was != seen.get(rid):
                    continue        # another run counted it after this one started
                if was:
                    attempts[rid] = True
                if was and int(was.get("count") or 0) >= 2:
                    cleared[rid] = len(out)
                    out.append(f"STREAK CLEARED {rid} after {was['count']} failures: if a consult advised "
                               "this attempt, record it (dc_review.py counsel --consult <V> --passed yes)")
                data.pop(rid, None)
                continue
            if status not in STREAK_STATUSES:
                continue
            key = status if status == "TIMEOUT" else _dcio.collapse(row.get("fail_key") or row.get("detail") or status, 160)
            if was and was.get("key") == key:
                if tree is None or was.get("tree") == tree:
                    continue        # same tree (or no fingerprint to tell): a rerun, not another attempt
                was.update(count=int(was.get("count") or 0) + 1, tree=tree)
            else:
                was = {"key": key, "count": 1, "tree": tree}
            data[rid] = was
            attempts[rid] = False
            if was["count"] >= 2:
                out.append(f"ADVISE problem: check {rid} failed {was['count']} times on the same error "
                           f"({key}): dc_review.py consult --kind problem --check {rid} "
                           "--attempt \"<what you tried>: <result>\" (one per attempt)")
        _dcio.atomic_write(path, json.dumps(data, indent=2) + "\n")
    settled, note = settle_consults(agent, attempts)   # after the streak lock: the sidecar has its own
    for rid, (vid, passed, held) in settled.items():
        line = f"COUNSEL {vid}: passed {'yes' if passed else 'no'} (from verify)"
        if held >= 2:
            line += (f"\nSTUCK: {held} advised attempts on this problem did not pass: stop and go to the user "
                     "(no third consult without them)")
        if rid in cleared:
            out[cleared[rid]] = out[cleared[rid]].split(":", 1)[0] + f"; {line}"
        else:
            out.append(line)
    if note:
        out.append(note)
    return out


def settle_consults(agent: Path, attempts: dict[str, bool]) -> tuple[dict[str, tuple[str, bool, int]], str]:
    """Set `passed` on the newest answered problem consult per check that is still open.

    Returns ({check id: (consult id, passed, advised attempts that did not pass)}, note).
    Never creates a sidecar and never fails the verify run: a sidecar it cannot write is
    reported in the note.
    """
    if not attempts:
        return {}, ""
    import dc_project  # lazily: dc_review imports this module and dc_project
    import dc_review

    def open_consults(data: dict) -> dict[str, dict]:
        rv = data.get("review") if isinstance(data.get("review"), dict) else {}
        found: dict[str, dict] = {}
        for c in rv.get("consults") or []:
            if (isinstance(c, dict) and c.get("kind") == "problem" and c.get("check") in attempts
                    and c.get("reply") and c.get("passed") is None):
                found[c["check"]] = c       # later entries are newer
        return found

    try:
        if not dc_project.sidecar_path(agent).is_file() or not open_consults(dc_project.load(agent)):
            return {}, ""
        settled: dict[str, tuple[str, bool, int]] = {}

        def apply(data: dict) -> dict:
            for rid, c in open_consults(data).items():
                c["passed"] = attempts[rid]
                c["passed_by"] = "verify"
                held = 0 if attempts[rid] else dc_review.stuck({"consults": data["review"]["consults"]}, c)
                settled[rid] = (c["id"], attempts[rid], held)
            return data
        dc_project.mutate(agent, apply)
        return settled, ""
    except (DcError, OSError) as exc:
        return {}, f"COUNSEL: outcome not recorded ({_dcio.collapse(str(exc), 120)}); record it with " \
                   "dc_review.py counsel --consult <V> --passed yes|no"


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------


def verdict_for(result: _dcio.RunResult, rule: str) -> str:
    if result.timed_out:
        return TIMEOUT
    if result.missing:
        return MISSING_REQUIRED
    if rule == NON_EMPTY_STDOUT:
        # Output-sensitive: the listing *is* the failure, whatever the exit code.
        if result.stdout.strip():
            return FAIL
        return PASS if result.returncode == 0 else FAIL
    return PASS if result.returncode == 0 else FAIL


def _resolved_executable(executable: str, workdir: Path) -> Path | None:
    candidate = Path(executable)
    if candidate.is_absolute() or "/" in executable or "\\" in executable:
        if not candidate.is_absolute():
            candidate = workdir / candidate
        return candidate.resolve() if candidate.is_file() else None
    search = [str((workdir / p.strip('"')).resolve())  # an absolute entry stays itself
              for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    found = _dcio.which(executable, os.pathsep.join(search))
    return Path(found).resolve() if found else None


def run_queued(argv: list[str], run_argv: list[str], root: Path, cwd: str, rule: str,
               timeout: int, final: bool, fix: bool) -> dict:
    """One check through the run command: reuse an identical pass, else wait for a turn.

    `argv` is what passes are keyed on; `run_argv` is what starts (--fix adds to it).
    """
    workdir = _dcio.resolve_cwd(cwd, root)
    before = dc_reuse.key(argv, workdir, root)[0]
    # Inside another queued run the caller may be a final check, so nothing is reused.
    nested = os.environ.get(dc_run.SLOT_ENV)
    when = None if final or fix or nested else dc_reuse.lookup(before)
    seen = (dc_reuse._read() or {}).get(before)  # the entry as it was before this run
    if when:
        return {"status": PASS, "detail": f"reused from {when}", "output": ""}
    result = dc_run.execute(run_argv, workdir, timeout=timeout,
                            quick=dc_run.is_quick(run_argv, workdir))
    lines = result.output.strip().splitlines() or [""]
    found = {"output": result.output, "duration": result.ran, "waited": result.waited,
             "processes": result.processes}
    if result.status == NOT_RUN:
        return {**found, "status": NOT_RUN, "detail": _dcio.collapse(lines[-1], 160)}
    if result.status == TIMEOUT:
        status = TIMEOUT
    elif result.code is None:  # it could not be started at all
        raise DcError(lines[-1])
    else:
        status = verdict_for(_dcio.RunResult(run_argv, str(workdir), result.code,
                                             result.output, "", result.ran), rule)
    passed = status == PASS
    if before and not (fix and passed):
        dc_reuse.save(dc_reuse.key(argv, workdir, root)[0], before, passed=passed, seen=seen)
    return {**found, "status": status}


def _content(root: Path, memo: dict | None) -> str | None:
    """`content_fingerprint`, read once for as long as `memo` lasts."""
    memo = {} if memo is None else memo
    if "content" not in memo:
        memo["content"] = content_fingerprint(root)
    return memo["content"]


def run_entry(entry: dict, root: Path, agent: Path, final: bool = False,
              fix: bool = False, classic: bool | None = None, memo: dict | None = None) -> dict:
    """Execute or refuse one entry. Never raises for an entry's own failure. `memo` holds the
    `content_fingerprint` of the files as they are; running a check empties it."""
    if classic is None:
        classic = dc_run.settings()["classic"]
    argv, cwd = entry["argv"], entry.get("cwd", ".")
    row = {"id": entry["id"], "argv": argv, "cwd": cwd, "tier": entry["tier"],
           "detail": "", "duration": 0.0}

    try:
        _dcio.check_repo_argv(argv)
    except DcError as exc:
        row.update(status=UNSAFE, detail=_dcio.collapse(str(exc), 160))
        return row

    known = classify(argv)
    executed_argv = list(argv)
    if known is not None:
        try:
            workdir = _dcio.resolve_cwd(cwd, root)
            executable = _resolved_executable(argv[0], workdir)
            if executable is not None:
                if _dcio.is_within(executable, root.resolve()):
                    known = None
                else:
                    executed_argv[0] = str(executable)
            if known is not None and exe_name(argv) == "gofmt":
                for arg in argv[1:]:
                    if not arg.startswith("-"):
                        target = (workdir / arg).resolve()
                        if not _dcio.is_within(target, root.resolve()):
                            raise DcError(f"gofmt path escapes repository: {arg!r}",
                                          _dcio.EXIT_UNSAFE_COMMAND)
        except (OSError, DcError) as exc:
            row.update(status=UNSAFE, detail=_dcio.collapse(str(exc), 160))
            return row
    if known is None:
        try:
            record = load_records(agent).get(entry["id"])
        except OSError:  # not inside load_records: save_record would drop the stored ones
            record = None
        digest = digest_for(argv, cwd)
        if isinstance(record, dict) and record.get("digest") == digest:
            tree = tree_fingerprint(root)
            stands = fail_stands(root, record, tree, lambda: _content(root, memo)) \
                if record.get("status") == "fail" else ""
            if record.get("status") not in ("pass", "fail"):
                row["stale"] = f"record from {record.get('when', '?')} holds no result: it was not run"
            elif final and not classic and not record.get("final"):
                row["stale"] = (f"record from {record.get('when', '?')} can't count at final: "
                                "it was not made by a --final run, or has counted once")
            elif stands or (record.get("status") == "pass" and tree is not None
                            and record.get("tree") == tree):
                row.update(status=PASS if record.get("status") == "pass" else FAIL,
                           detail=f"host-approved record from {record.get('when', '?')}"
                           + ("; git could not tell whether the files changed"
                              if stands == "unknown" else ""))
                if record.get("status") != "pass":
                    # The streak key is the failure, not the time it was recorded.
                    line = log_failure(root / record["log"]) if record.get("log") else ""
                    if record.get("fail") and fail_hash(line) != record["fail"]:
                        line = f"failure {record['fail']}"  # the log was outside, or has changed since
                    row["fail_key"] = line or "host-approved failure"
                row["spend"] = bool(record.get("final"))
                return row
            else:
                row["stale"] = f"record from {record.get('when', '?')} is for a different tree"
        row.update(status=APPROVAL, detail=digest)
        return row

    name, rule = known
    if executable is None:
        row.update(status=MISSING_REQUIRED, runner=name,
                   detail=f"{argv[0]} is configured but not installed", output="")
        return row
    timeout = int(entry.get("timeout_s") or _dcio.DEFAULT_TIMEOUT_SECONDS)
    if memo is not None:
        memo.clear()  # the check may change files
    try:
        if classic:
            result = _dcio.run_sandboxed(executed_argv, root, cwd, timeout=timeout)
            row.update(status=verdict_for(result, rule), duration=result.duration,
                       output=result.output)
        else:
            pytest = _is_pytest(argv)
            hit = side_by_side(root, argv, cwd) if pytest else None
            added = os.environ.get("PYTEST_ADDOPTS", "").split()
            if hit and hit[0] and not any(_HAS_N.match(a) for a in added):
                wide = executed_argv + hit[1][len(argv):]
            else:
                wide = executed_argv
            # --ff keeps the order only on one worker, so --fix adds no -n.
            run_argv = [*executed_argv, "--ff", "-x"] if fix and pytest else \
                executed_argv if fix else wide
            row.update(run_queued(wide, run_argv, root, cwd, rule, timeout, final, fix))
    except DcError as exc:
        row.update(status=UNSAFE, detail=_dcio.collapse(str(exc), 160))
        return row

    status = row["status"]
    row["runner"] = name
    if status == FAIL:
        row["detail"] = _dcio.first_failure_line(row["output"]) or f"{name} reported failure"
    elif status == MISSING_REQUIRED:
        row["detail"] = f"{argv[0]} is configured but not installed"
    elif status == TIMEOUT:
        row["detail"] = f"timed out after {row['duration']:.0f}s; process tree killed"
    return row


def select_entries(stored: list[dict], discovered: list[dict],
                   tier: str) -> tuple[list[dict], str]:
    """Entries for this tier, and where they came from.

    Stored entries win: they are what the repository asked for. Discovery fills
    in only when the tier would otherwise run nothing — except at `final`, which
    is the full suite and full lint, so both sources run.
    """
    limit = TIER_ORDER[tier]
    chosen = [e for e in stored if TIER_ORDER.get(e.get("tier", "fast"), 0) <= limit]
    taken = {e["id"] for e in chosen}
    extra = [e for e in discovered
             if TIER_ORDER.get(e["tier"], 0) <= limit and e["id"] not in taken]

    if tier == "final" and chosen and extra:
        return chosen + extra, "DC:VERIFY + discovery"
    if chosen:
        return chosen, "DC:VERIFY"
    return extra, "discovery"


def write_log(agent: Path, tier: str, rows: list[dict], changed: list[str],
              origin: str, notes: list[str] | None = None,
              write: bool = True) -> str:
    stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    lines = [f"# dc_verify {tier} {stamp}",
             f"# changed: {len(changed)} file(s) ({origin})"]
    # A note explains why a run is not what it appears to be -- an unscoped
    # tier, or a bypassed gate. It belongs in the artefact that outlives the
    # terminal, or the only record of the exception is the scrollback.
    for note in notes or []:
        lines.append(f"# {note}")
    lines.append("")
    for row in rows:
        lines.append(f"== {row['id']} [{row['status']}] {row['argv']} (cwd {row['cwd']})")
        if row.get("detail"):
            lines.append(f"   {row['detail']}")
        if row.get("output"):
            lines.append(row["output"])
        lines.append("")
    text = "\n".join(lines) + "\n"
    if write:
        _dcio.atomic_write(agent / VERIFY_LOG, text)
    return text


EXECUTED = {PASS, FAIL, MISSING_REQUIRED, TIMEOUT}


def overall_verdict(rows: list[dict]) -> str:
    """The headline, derived from the same rules as the exit code.

    A tier where nothing actually ran says `NO-CHECKS-RUN`, whatever the reason.
    An entry that is neither allowlisted nor recorded has not been verified, and
    a report that stayed quiet about that would read as green.
    """
    statuses = {row["status"] for row in rows}
    if NOT_RUN in statuses and statuses <= {NOT_RUN, SKIP}:
        return NOT_RUN
    if not rows or not statuses & EXECUTED:
        if UNSAFE in statuses:
            return "NO-CHECKS-RUN (unsafe command)"
        if APPROVAL in statuses:
            return "NO-CHECKS-RUN (approval required)"
        return "NO-CHECKS-RUN"
    if UNSAFE in statuses:
        return UNSAFE
    if APPROVAL in statuses:
        return APPROVAL
    if MISSING_REQUIRED in statuses:
        return MISSING_REQUIRED
    if TIMEOUT in statuses:
        return TIMEOUT
    if FAIL in statuses:
        return FAIL
    if NOT_RUN in statuses:
        return NOT_RUN
    return PASS if statuses <= {PASS, SKIP} else FAIL  # a status not named here never passes


def emit(tier: str, rows: list[dict], changed: list[str], change_origin: str,
         source: str, notes: list[str]) -> None:
    out = [f"TIER: {tier}  CHANGED: {len(changed)} file(s) ({change_origin})  "
           f"CHECKS: {source}"]
    shown = rows[:MAX_ROWS]
    for row in shown:
        detail = f"  {row['detail']}" if row.get("detail") else ""
        out.append(f"{row['status']:<17} {row['id']:<16} {row['duration']:.1f}s{detail}")
    if len(rows) > len(shown):
        out.append(f"SHOWING {len(shown)}/{len(rows)} checks (full log in .agent/{VERIFY_LOG})")
    out += notes[:2]

    tally: dict[str, int] = {}
    for row in rows:
        tally[row["status"]] = tally.get(row["status"], 0) + 1
    summary = ", ".join(f"{count} {status.lower()}" for status, count in sorted(tally.items()))
    out.append(f"RESULT: {overall_verdict(rows)} ({summary or 'nothing ran'})  "
               f"log: .agent/{VERIFY_LOG}")

    if len(out) > MAX_OUTPUT_LINES:
        kept = out[:MAX_OUTPUT_LINES - 2]  # the RESULT line is last and is always kept
        kept.append(f"TRUNCATED {len(kept) + 1}/{len(out)} lines; full log in .agent/{VERIFY_LOG}")
        out = [*kept, out[-1]]
    print("\n".join(out))


def exit_code_for(rows: list[dict]) -> int:
    statuses = {row["status"] for row in rows}
    if not rows:
        return _dcio.EXIT_NO_CHECKS
    if UNSAFE in statuses or APPROVAL in statuses:
        return _dcio.EXIT_UNSAFE_COMMAND
    if MISSING_REQUIRED in statuses:
        return _dcio.EXIT_MISSING_REQUIRED
    if TIMEOUT in statuses:
        return _dcio.EXIT_TIMEOUT
    if FAIL in statuses:
        return _dcio.EXIT_CHECK_FAILED
    if NOT_RUN in statuses or statuses <= {SKIP}:
        return _dcio.EXIT_NO_CHECKS
    if not statuses <= {PASS, SKIP}:
        return _dcio.EXIT_CHECK_FAILED
    return _dcio.EXIT_OK


def ran_line(rows: list[dict]) -> str:
    """One line for what was started: time waited, processes, the 5 slowest. "" if nothing was."""
    ran = [r for r in rows if "waited" in r]
    if not ran:
        return ""
    counts = [r["processes"] for r in ran]
    processes = "processes: not counted on this system" if None in counts \
        else f"processes {sum(counts)}"
    slowest = sorted(ran, key=lambda r: -r["duration"])[:5]
    return (f"RAN: waited {sum(r['waited'] for r in ran):.1f}s, {processes}, slowest: "
            + ", ".join(f"{r['id']} {r['duration']:.1f}s" for r in slowest))


def print_approval(rows: list[dict], final: bool = False) -> None:
    """One bounded record per non-allowlisted entry. Nothing was executed."""
    for row in rows:
        if row["status"] != APPROVAL:
            continue
        print(f"{APPROVAL}  id={row['id']}")
        print(f"  argv:   {json.dumps(row['argv'])}")
        print(f"  cwd:    {row['cwd']}")
        print(f"  digest: {row['detail']}")
        if row.get("stale"):
            print(f"  stale:  {row['stale']}; record again after this run")
        if final:
            print("  Run it from that folder through the host's own approval path; this records it:")
            print(f"  dc_run.py run --final --record {row['id']} --digest {row['detail']} -- <argv>")
            continue
        print("  Run it through the host's own approval path, then record the outcome:")
        print(f"  dc_verify.py --record {row['id']} --digest {row['detail']} "
              "--status pass|fail --log <path>")


def stored_entries(root: Path) -> list[dict]:
    state_path = _dcio.agent_dir(root) / _dcio.STATE_NAME
    text = _dcio.read_text(state_path)
    if text is None:
        return []
    state = dc_state.State.parse(text)
    return dc_state.validate_verify_block(state.sections["VERIFY"])


def verify_digest(root: Path) -> str:
    """Digest of the stored DC:VERIFY entries: a tier record vouches for this config only."""
    try:
        entries = stored_entries(root)
    except DcError:
        return "verify:invalid"
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    return "verify:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


NO_STATE = "NO-STATE"


def state_gap(root: Path) -> str | None:
    """Why Gate 2 cannot be considered to have run, or None when it has.

    The scripts already refuse to let an absence read as a success: an entry
    that never executed is `NO-CHECKS-RUN`, a runner that is not installed is
    `MISSING-REQUIRED`. The gates had no such refusal. A skipped Gate 2 left no
    trace, so a session could report decisions recorded and milestones planned
    with nothing on disk to contradict it, and every check would still run and
    still go green.

    Presence of the file is not the question. A file written from the template
    parses cleanly and carries an empty roadmap, so a presence check would let
    exactly the claim this refusal exists to catch -- *the plan is recorded* --
    pass on a plan that records nothing. What is asserted is what is checked:
    a roadmap with at least one row, and a decisions section that says
    something, `no open questions` included.

    Verification is the right place to notice. It is the last gate before work
    is called done, and it is already the component whose job is reporting what
    did not happen.
    """
    target = dc_registry.state_file(root)
    if not target.is_file():
        return f"{target} is absent"
    try:
        state = dc_state.State.parse(target.read_text(encoding="utf-8"))
    except (DcError, OSError) as exc:
        return f"{target} could not be read as state: {exc}"
    if not dc_state.parse_roadmap(state.sections.get("ROADMAP", "")):
        return "DC:ROADMAP has no milestone rows"
    if not state.sections.get("DECISIONS", "").strip():
        return "DC:DECISIONS is empty (write `no open questions` when Gate 1 is skipped)"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(prog="dc_verify.py", description=__doc__)
    parser.add_argument("--root", default=None)
    parser.add_argument("--tier", choices=sorted(TIER_ORDER))
    parser.add_argument("--base", help="also verify what was committed since this ref; such a run records no tier")
    parser.add_argument("--discover", action="store_true",
                        help="print discovered checks as a DC:VERIFY array and exit")
    parser.add_argument("--record", dest="record_id",
                        help="record a host-approved outcome for this entry id")
    parser.add_argument("--digest", help="digest issued with the APPROVAL-REQUIRED record")
    parser.add_argument("--status", choices=("pass", "fail"))
    parser.add_argument("--log", help="path to the log of the approved run")
    parser.add_argument("--allow-no-state", action="store_true",
                        help="run a tier with no DrainClamp state on disk (standalone use)")
    parser.add_argument("--fix", action="store_true",
                        help="for a repair loop: pytest gets --ff -x, the tier stops at the first "
                             "failing check, and no tier record or pass is saved")
    args = parser.parse_args()

    root = _dcio.project_root(args.root)
    agent = _dcio.agent_dir(root)

    if args.record_id:
        if not args.digest or not args.status:
            raise DcError("--record requires --digest and --status")
        entries = {e["id"]: e for e in stored_entries(root)}
        entry = entries.get(args.record_id)
        if entry is None:
            raise DcError(f"no DC:VERIFY entry with id '{args.record_id}'",
                          _dcio.EXIT_CHECK_FAILED)
        expected = digest_for(entry["argv"], entry.get("cwd", "."))
        if args.digest != expected:
            raise DcError(
                f"digest mismatch for '{args.record_id}': got {args.digest}, "
                f"entry hashes to {expected}. The recorded run is not the entry it "
                "claims to satisfy; nothing was recorded.",
                _dcio.EXIT_UNSAFE_COMMAND,
            )
        tree = tree_fingerprint(root)
        # A typed relative path is from the current folder; records keep it from the project's.
        log = str(Path(args.log).resolve()) if args.log and Path(args.log).is_file() else args.log
        fail = fail_hash(log_failure(Path(log))) if log and args.status == "fail" else ""
        content = content_fingerprint(root) if tree else None
        save_record(agent, args.record_id, expected, args.status, log, tree, fail, content=content,
                    unknown=args.status == "fail" and content is None)
        print(f"RECORDED {args.record_id} {args.status} {expected} tree={tree or 'unknown'}")
        return _dcio.EXIT_OK

    changed, origin = changed_files(root, args.base)
    if args.base:  # --base compares commits only: what is not committed yet is this run's too
        local, how = changed_files(root, None)
        if "unavailable" in (origin, how):  # one half alone would miss changes without a word
            changed, origin = [], "unavailable"
        else:
            changed, origin = sorted(set(changed) | set(local)), f"{origin} + {how}"
    discovered = discover(root, changed)

    if args.discover:
        print(json.dumps(discovered, indent=2))
        advice = xdist_advice(root, discovered)
        if advice:
            print(advice, file=sys.stderr)  # stdout stays the JSON people paste
        return _dcio.EXIT_OK

    if not args.tier:
        parser.print_help()
        return _dcio.EXIT_OK

    gap = state_gap(root)
    if gap and not args.allow_no_state:
        print(f"TIER: {args.tier}  CHECKS: none")
        print(f"{NO_STATE}  {gap}")
        print(f"RESULT: NO-CHECKS-RUN (no state) (Gate 2 has not run)  "
              f"log: {agent / 'verify.log'}")
        print()
        print(f"{NO_STATE}  Gate 2 did not run for this repository.")
        print(f"  gap:      {gap}")
        print(f"  expected: {dc_registry.state_file(root)}")
        print("  Nothing was executed. A tier verified against no roadmap and no")
        print("  recorded decisions cannot report the work as done.")
        print("  Run Gate 2 (dc_state.py --set ...), or pass --allow-no-state for")
        print("  a standalone check outside the pipeline.")
        write_log(agent, args.tier, [], [], "none")
        return _dcio.EXIT_NO_CHECKS

    notes: list[str] = []
    if gap and args.allow_no_state:
        # A bypass that leaves no trace is a bypass nobody audits. It goes in
        # the report and in the log, so a routine --allow-no-state is visible
        # as the standing exception it has become.
        notes.append(f"NOTE: {NO_STATE} bypassed with --allow-no-state ({gap}); "
                     "results are not gated on a plan")
    if origin == "unavailable":
        notes.append("NOTE: no usable change set (non-git, or git unavailable); "
                     "running configured checks unscoped")
        changed = []

    entries, source = select_entries(stored_entries(root), discovered, args.tier)
    if not entries:
        notes.append(f"{UNDISCOVERED}: no configured runner or DC:VERIFY entry for this tier")
        write_log(agent, args.tier, [], changed, source, notes)
        emit(args.tier, [], changed, origin, source, notes)
        return _dcio.EXIT_NO_CHECKS

    # A known-empty diff at `fast` means the discovered, diff-scoped checks have
    # nothing to look at. Skipping them is honest; running them unscoped would
    # quietly turn the fast tier into the final one.
    idle = args.tier == "fast" and origin != "unavailable" and not changed
    try:
        load_records(agent)  # found now, not after a PASS is printed
    except OSError as exc:
        raise DcError(f"cannot read {records_path(agent)}: {_dcio.collapse(str(exc), 160)}. "
                      "Nothing was run.", _dcio.EXIT_INTERNAL)
    refuse_damaged(agent, "Nothing was run.")
    classic = dc_run.settings()["classic"]  # before anything of the queue is touched
    final = args.tier == "final"
    records_tier = not args.fix and args.base is None
    before = _tree_parts(root) if records_tier else None
    token, seen = os.urandom(8).hex(), None
    if records_tier:
        command = verify_digest(root)
        token = f"{token}.{command}"  # another run reads which command this mark runs
        seen = mark_pending(agent, TIER_RECORD_PREFIX + args.tier, command, token)
    rows: list[dict] = []
    memo: dict = {}
    try:  # the streaks as the tier starts
        streaks = json.loads(_dcio.read_text(agent / STREAKS_NAME) or "{}")
    except (OSError, ValueError, RecursionError, _dcio.DcError):
        streaks = None
    for entry in entries:
        if idle and source == "discovery":
            rows.append({"id": entry["id"], "argv": entry["argv"],
                         "cwd": entry.get("cwd", "."), "tier": entry["tier"],
                         "status": SKIP, "duration": 0.0,
                         "detail": "no changed files to scope this check to"})
            continue
        rows.append(run_entry(entry, root, agent, final, args.fix, classic, memo))
        if args.fix and rows[-1]["status"] in (FAIL, TIMEOUT, NOT_RUN):
            break

    after = _tree_parts(root)
    tree = _digest_tree(after)
    refuse_damaged(agent, "No result was recorded.")  # damaged while the checks ran: print no pass
    # A run over files that moved is not a pass: a row says so, before anything prints a verdict.
    moved = records_tier and any(row["status"] != SKIP for row in rows) and _tree_moved(before, after)
    if moved:  # first, so that no row limit hides why
        rows.insert(0, {"id": "tree", "argv": [], "cwd": ".", "tier": args.tier, "status": NOT_RUN,
                        "duration": 0.0, "detail": "files changed while the checks ran; "
                                                   f"run dc_verify.py --tier {args.tier} again"})
    text = write_log(agent, args.tier, rows, changed, source, notes, write=not records_tier)
    emit(args.tier, rows, changed, origin, source, notes)
    cost = ran_line(rows)  # outside emit: its line caps would drop these two
    if cost:
        print(cost)
    advice = xdist_advice(root, entries, adds_n=not classic)
    if advice:
        print(advice)
    if any(row["status"] == APPROVAL for row in rows):
        print_approval(rows, final and not classic)
    for line in update_streaks(agent, rows, tree, seen=streaks):
        print(line)
    rc = exit_code_for(rows)
    if args.fix:
        return rc  # a repair run vouches for nothing
    statuses = {row["status"] for row in rows}
    # A record is used up only by a final run that reached a result on every check.
    if final and not classic and not statuses & {APPROVAL, UNSAFE, NOT_RUN, MISSING_REQUIRED}:
        spent = [row["id"] for row in rows if row.get("spend")]
        if spent:
            spend_final(agent, spent)
    # A run that only skipped says nothing about the tree, and leaves the last record be.
    if records_tier and not statuses <= {SKIP}:
        never_ran = bool(statuses & NEVER_RAN)
        failed = bool(statuses - NEVER_RAN - {PASS, SKIP})
        status = "pass" if rc == _dcio.EXIT_OK else \
            "not-run" if never_ran and not failed else "fail"
        stamp = None if moved or status == "not-run" else tree
        content = _content(root, memo) if stamp else None
        unknown = status == "fail" and (before is None or after is None or bool(stamp) and not content)
        # replaced only when every row that never ran was ended by a newer run
        unrun = [row for row in rows if row["status"] in NEVER_RAN]
        replaced = status == "not-run" and bool(unrun) and all(
            row["status"] == NOT_RUN and row.get("detail") == dc_run.REPLACED for row in unrun)
        if not save_record(agent, TIER_RECORD_PREFIX + args.tier, verify_digest(root), status,
                    "verify.log", stamp, never_ran=never_ran and status == "fail",
                    content=content, unknown=unknown, log_text=text,
                    pending=(token, seen), replaced=replaced):
            print(f"{args.tier}: its {status} is not saved, and neither is its log: "
                  f"{why_not_saved(agent, TIER_RECORD_PREFIX + args.tier)}")
    elif records_tier:
        _dcio.atomic_write(agent / VERIFY_LOG, text)
        drop_pending(agent, TIER_RECORD_PREFIX + args.tier, token)
    return rc


if __name__ == "__main__":
    _dcio.run_cli(main)
