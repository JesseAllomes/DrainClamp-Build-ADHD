#!/usr/bin/env python3
"""Reuse of an identical pass: a key for everything that could change the result.

A false "same as before" is worse than a rerun, so `key` answers only when it can account for
what the run would see, and otherwise says in plain words why the command has to run. Only
the DrainClamp selftest gets a key; pytest is switched off (`PYTEST_REUSE`). Nothing is started
but git. The store holds key
hashes and times, never paths, file contents or environment values, and lives outside the
repository so that a repository cannot forge a pass.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import time
import urllib.parse
import urllib.request
from pathlib import Path

import _dcio
import dc_registry

QUEUE_ENV = "DC_QUEUE_DIR"
STORE_NAME = "passes.json"
VOID_NAME = "passes.void"  # while it is there, the store holds no pass, only fails
MAX_AGE_SECONDS = 24 * 3600
MAX_IGNORED = 500
MAX_HASHED_BYTES = 100 * 1024 * 1024
SELFTEST = "skills/drainclamp-build-adhd/scripts/dc_selftest.py"
# Written by a run or a tool and never changes what the run finds.
CACHES = {_dcio.AGENT_DIR_NAME, "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
# New in every session or run, so a key holding them would never be found again.
SESSION_ENV = {"DC_SLOT", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_BRIDGE_SESSION_ID",
               "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_CHILD_NOTES_DIR", "CLAUDE_CODE_SSE_PORT",
               "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
               "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_HOST_SHORT_TEMP_DIRS", "CLAUDE_JOB_DIR",
               "INVOCATION_ID", "OLDPWD", "SHLVL", "_", "WT_SESSION", "TERM_SESSION_ID",
               "SSH_AUTH_SOCK", "COLUMNS", "LINES", "WINDOWID", "TMUX_PANE"}
# Off: pytest finds settings in more places than are checked here (`pytest sub` reads
# sub/pytest.ini), so every pytest command runs. Not a setting on purpose: a repository or an
# environment value must not switch it on. Before it goes on, only arguments, settings and
# variables on a short known list may give a key.
PYTEST_REUSE = False
PYTEST_CONFIGS = ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
# Selection that depends on an earlier run, or files a reused pass would not write.
REFUSED = {"--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first", "--sw",
           "--stepwise", "--stepwise-skip", "--cache-clear", "--cache-show", "--pyargs", "--pdb",
           "--trace", "--looponfail", "-f", "--report-log", "--resultlog", "--result-log", "--html"}
REFUSED_PREFIXES = ("--junit", "--cov")
PYTHON_NAME = re.compile(r"(?i)^(python(\d+(\.\d+)?)?|pypy3?)(\.exe)?$")
PYTEST_NAME = re.compile(r"(?i)^(pytest|py\.test)(\.exe)?$")
PYTHON_FLAGS = {"-B", "-u", "-E", "-I", "-s", "-O", "-OO", "-P"}
# A rooted, home or drive path at the start of a word in a settings file; a lone regex escape is not.
ROOTED = re.compile(r"~[\w.-]*[\\/]|/+[\w.$%~-]|\\\\[\w.$?]|\\[\w.$%-]+\\|\\\w[\w.$%-]|[A-Za-z]:[\\/]")
# -c / --config-file picks a settings file that `_check_settings` never reads.
CONFIG_FLAG = re.compile(r"-[qvxslhVdf]*c|--config-file(=|$)")
ADDOPTS = re.compile(r"""(?m)^[ \t]*addopts[ \t]*[=:](.*(?:\n(?:[ \t]+|["'\]]).*)*)""")
ONLY = "only pytest and the DrainClamp selftest can be reused"
OUTSIDE = "points outside the repository"


class _Doubt(Exception):
    """Why this run gets no key."""


# --------------------------------------------------------------------------
# The command: which runner, which Python, what it may reach
# --------------------------------------------------------------------------


def _getenv(env: dict, name: str) -> str:
    if os.name != "nt":
        return env.get(name, "")
    return next((v for k, v in env.items() if k.upper() == name), "")


def _resolve(executable: str, cwd: Path, env: dict, what: str = "the runner") -> Path:
    """The file that would be started; links are kept, since a venv is found by its own path."""
    if "/" in executable or "\\" in executable:
        found = cwd / executable
        if os.name == "nt" and not found.is_file():
            found = found.with_name(found.name + ".exe")
    else:
        search = [str(cwd / p.strip('"')) for p in _getenv(env, "PATH").split(os.pathsep) if p]
        hit = _dcio.which(executable, os.pathsep.join(search))
        if not hit:
            raise _Doubt(f"{what} was not found")
        found = Path(hit)
    if not found.is_file():
        raise _Doubt(f"{what} was not found")
    return Path(os.path.abspath(found))


def _python_of(runner: Path, cwd: Path, env: dict) -> Path:
    """The interpreter a `pytest` launcher starts, read off the disk."""
    unknown = _Doubt("cannot tell which Python runs this pytest")
    if os.name == "nt":
        if runner.suffix.lower() == ".exe":
            for folder in (runner.parent, runner.parent.parent):
                if (folder / "python.exe").is_file():
                    return folder / "python.exe"
        raise unknown
    with open(runner, "rb") as handle:
        first = handle.readline(1024).decode("utf-8", "replace")
    words = first[2:].split() if first.startswith("#!") else []
    if words and Path(words[0]).name == "env":
        words = words[1:]
    if len(words) != 1 or not PYTHON_NAME.match(Path(words[0]).name):
        raise unknown
    return _resolve(words[0], cwd, env)


def _command(argv: list[str], cwd: Path, root: Path, env: dict) -> tuple[Path, Path, list[str] | None]:
    """(runner, interpreter, pytest arguments or None for the selftest)."""
    name = re.split(r"[\\/]", argv[0])[-1] if argv else ""
    if PYTEST_NAME.match(name):
        runner = _resolve(argv[0], cwd, env)
        return runner, _python_of(runner, cwd, env), argv[1:]
    if name.lower() in ("py", "py.exe"):
        raise _Doubt("the py launcher picks a Python that cannot be told from here")
    if not PYTHON_NAME.match(name):
        raise _Doubt(ONLY)
    rest = argv[1:]
    while rest and (rest[0] in PYTHON_FLAGS or rest[0] in ("-X", "-W")):
        rest = rest[2 if rest[0] in ("-X", "-W") else 1:]
    runner = _resolve(argv[0], cwd, env)
    if rest[:2] == ["-m", "pytest"]:
        return runner, runner, rest[2:]
    if rest and not rest[0].startswith("-") and (cwd / rest[0]).resolve() == root / SELFTEST \
            and (root / SELFTEST).is_file():
        for arg in rest[1:]:
            if arg.split("=")[0] in ("--materialise", "--dest", "--keep"):
                raise _Doubt(f"the selftest with {arg.split('=')[0]} writes files, so it runs")
        return runner, runner, None
    raise _Doubt(ONLY)


def _check_args(args: list[str], cwd: Path, root: Path) -> None:
    for arg in args:
        flag = arg.split("=")[0]
        if flag in REFUSED or flag.startswith(REFUSED_PREFIXES):
            raise _Doubt(f"{flag} depends on an earlier run or writes files, so it runs")
        if CONFIG_FLAG.match(arg):
            raise _Doubt("-c picks a settings file that is not checked, so it runs")
        if arg.startswith("@"):
            raise _Doubt("arguments read from a file may point outside the repository")
        value = arg
        if arg.startswith("-"):
            value = arg.split("=", 1)[1] if "=" in arg else "" if arg.startswith("--") else arg[2:]
        for part in {value, value.split("=", 1)[-1]}:
            part = part.split("::")[0]
            if not part:
                continue
            path = Path(part)
            if (path.anchor or ".." in path.parts or (cwd / path).exists()) \
                    and not _dcio.is_within((cwd / path).resolve(), root):
                raise _Doubt(f"an argument {OUTSIDE}")


def _check_settings(cwd: Path, root: Path, env: dict) -> None:
    """pytest settings and variables that reach outside, or ask for what `_check_args` refuses."""
    folders = [cwd, *cwd.parents]
    for folder in folders[:folders.index(root) + 1]:
        for name in PYTEST_CONFIGS:
            path = folder / name
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "../" in text or "..\\" in text:
                raise _Doubt(f"the pytest settings in {name} may point outside the repository")
            # An ini file may write `key:value`; the key colon must not hide the path.
            spaced = re.sub(r"(?m)^([ \t]*[\w.-]{2,}):(?!//)", r"\1 ", text)
            for word in re.split(r"""[\s"'=,\[\]{}()<>;|]+""", spaced):
                if ROOTED.match(word) and (word[0] == "~" or not _dcio.is_within(Path(word).resolve(), root)):
                    raise _Doubt(f"the pytest settings in {name} may point outside the repository")
            for value in ADDOPTS.findall(text):
                if any(CONFIG_FLAG.match(w) for w in re.split(r"""[\s"',\[\]]+""", value)):
                    raise _Doubt(f"{name} picks another settings file with -c, so it runs")
            for flag in re.findall(r"(?<![\w-])--[a-z][a-z-]*", text):
                if flag in REFUSED or flag.startswith(REFUSED_PREFIXES):
                    raise _Doubt(f"{name} asks for {flag}, which writes files or reads an earlier run")
    addopts = _getenv(env, "PYTEST_ADDOPTS")
    if addopts:
        try:
            words = shlex.split(addopts)  # as pytest does, on Windows too
        except ValueError:  # an open quote, or a backslash at the end
            raise _Doubt("PYTEST_ADDOPTS can't be split into arguments") from None
        _check_args(words, cwd, root)


def _check_env(cwd: Path, root: Path, env: dict) -> None:
    for name in ("PYTHONHOME", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        if _getenv(env, name):
            raise _Doubt(f"{name} is set")
    for part in _getenv(env, "PYTHONPATH").split(os.pathsep):
        if part and not _dcio.is_within((cwd / part).resolve(), root):
            raise _Doubt(f"PYTHONPATH {OUTSIDE}")


# --------------------------------------------------------------------------
# Installed packages of that Python
# --------------------------------------------------------------------------


def _sites(prefix: Path) -> list[Path]:
    if os.name == "nt":
        found = [prefix / "Lib" / "site-packages"]
    else:
        found = [*prefix.glob("lib/python*/site-packages"), *prefix.glob("lib/python*/dist-packages"),
                 *prefix.glob("local/lib/python*/dist-packages")]
    return sorted(p for p in found if p.is_dir())


def _user_sites(env: dict) -> list[Path]:
    base = _getenv(env, "PYTHONUSERBASE")
    if os.name == "nt":
        base = base or os.path.join(_getenv(env, "APPDATA"), "Python")
        found = [*Path(base).glob("Python*/site-packages"), Path(base) / "site-packages"]
    else:
        home = Path(_getenv(env, "HOME") or Path.home())
        found = [*Path(base or home / ".local").glob("lib/python*/site-packages"),
                 *home.glob("Library/Python/*/lib/python/site-packages")]
    return sorted(p for p in found if p.is_dir())


def _pyvenv(cfg: Path) -> dict:
    return dict((k.strip().lower(), v.strip()) for k, _, v in
                (line.partition("=") for line in cfg.read_text(encoding="utf-8").splitlines()))


def _base_of(venv: Path, python: Path) -> list:
    """A venv's settings and the interpreter behind it: on Windows its own python.exe is a
    launcher, which stays as it is when that interpreter is upgraded in place."""
    cfg = venv / "pyvenv.cfg"
    pairs = _pyvenv(cfg)
    home = Path(pairs.get("home", ""))
    names = ("python.exe",) if os.name == "nt" else ("python3", "python")
    for found in (pairs.get("executable"), *(home / n for n in (python.name, *names))):
        if found and Path(found).is_absolute() and Path(found).is_file():
            return [cfg.read_text(encoding="utf-8"), _identity(Path(found))]
    raise _Doubt("cannot find the Python this venv is built on")


def _installed(python: Path, env: dict) -> tuple[Path | None, list[Path], list[Path]]:
    """(the venv folder or None, folders that belong to this Python, its package folders)."""
    for folder in (python.parent, python.parent.parent):
        cfg = folder / "pyvenv.cfg"
        if cfg.is_file():
            pairs = _pyvenv(cfg)
            owned, sites = [folder], _sites(folder)
            if not sites:
                break
            if pairs.get("include-system-site-packages", "").lower() == "true":
                base = Path(pairs.get("home", ""))
                base = base.parent if base.name == "bin" else base
                if not _sites(base):
                    break
                owned.append(base)
                sites += _sites(base) + _user_sites(env)
            return folder.resolve(), owned, sites
    else:
        real = python.resolve()
        prefix = real.parent.parent if real.parent.name == "bin" else real.parent
        if _sites(prefix):
            return None, [prefix], _sites(prefix) + _user_sites(env)
    raise _Doubt("cannot find the installed packages of this Python")


def _packages(owned: list[Path], sites: list[Path], root: Path) -> list:
    """Names of what is installed, so another version is another key."""
    allowed, found = [root, *owned, *sites], []

    def inside(path: Path) -> bool:
        return any(_dcio.is_within(path, folder) for folder in allowed)

    for site in sites:
        for name in sorted(os.listdir(site)):
            entry, text, stamp = site / name, "", []
            if name.endswith(".dist-info"):  # a reinstall of the same version writes these again
                info = next((entry / f for f in ("RECORD", "METADATA") if (entry / f).is_file()),
                            entry).stat()
                stamp = [info.st_size, info.st_mtime_ns]
            if name.endswith((".pth", ".egg-link")) and entry.is_file():
                text = entry.read_text(encoding="utf-8", errors="replace")
                for line in text.splitlines():
                    line = line.strip()
                    if not line or line.startswith(("#", "import ", "import\t")):
                        continue
                    target = site / line
                    if target.exists() and not inside(target.resolve()):
                        raise _Doubt(f"an editable install or path file ({name}) {OUTSIDE}")
            elif name.endswith(".dist-info") and (entry / "direct_url.json").is_file():
                data = json.loads((entry / "direct_url.json").read_text(encoding="utf-8"))
                if data.get("dir_info", {}).get("editable"):
                    url = urllib.parse.urlparse(data.get("url", ""))
                    target = Path(urllib.request.url2pathname(url.path))
                    if url.scheme != "file" or not _dcio.is_within(target.resolve(), root):
                        raise _Doubt(f"an editable install ({name}) {OUTSIDE}")
            elif not name.endswith((".dist-info", ".egg-info", ".egg")):
                continue
            found.append([str(site), name, text, stamp])
    return found


# --------------------------------------------------------------------------
# The files
# --------------------------------------------------------------------------


def _cached(rel: str) -> bool:
    return bool(CACHES.intersection(rel.rstrip("/").split("/")))


class _Hasher:
    """Content hashes of regular files, up to a total size."""

    def __init__(self) -> None:
        self.left = MAX_HASHED_BYTES

    def __call__(self, path: Path, rel: str) -> str:
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                raise _Doubt(f"a changed or ignored path is not a regular file: {rel}")
            self.left -= info.st_size
            if self.left < 0:
                raise _Doubt("too many changed or ignored files to compare")
            return hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            raise _Doubt(f"a changed or ignored file cannot be read: {rel}") from None


def _files(root: Path, venv: Path | None) -> dict:
    where = _dcio.git_where(root)
    if where is None or Path(where[0]).resolve() != root:
        if where is None:
            raise _Doubt("not a git repository")
        raise _Doubt("the project is below the repository top (a group repo)")
    if (root / ".gitmodules").exists():
        raise _Doubt("the repository has submodules")
    status, index = _dcio.tree_status(root), _dcio.index_files(root)
    if status is None or index is None:
        raise _Doubt("git could not say what changed")

    tracked = []
    for tag, rel in index:
        if tag.upper() == "S":
            raise _Doubt(f"{rel} is marked skip-worktree, so git hides its changes")
        if tag.islower():
            raise _Doubt(f"{rel} is marked assume-unchanged, so git hides its changes")
        if _cached(rel):
            continue
        # Size and time as well: a file rewritten in other line endings, or changed and put
        # back while the tests ran, reads as clean to git.
        try:
            info = os.lstat(root / rel)
        except FileNotFoundError:
            tracked.append([rel, None])
            continue
        if stat.S_ISDIR(info.st_mode):
            raise _Doubt(f"a tracked path is not a regular file: {rel}")
        link = ""
        if stat.S_ISLNK(info.st_mode):
            link = os.readlink(root / rel)
            if not _dcio.is_within((root / rel).resolve(), root):
                raise _Doubt(f"a tracked link {OUTSIDE}: {rel}")
        tracked.append([rel, info.st_size, info.st_mtime_ns, link])

    digest = _Hasher()
    changed = []
    for record, rel in status["changed"]:
        if rel.startswith(_dcio.AGENT_DIR_NAME + "/"):
            continue
        if record.startswith("u "):
            raise _Doubt(f"a merge conflict is open: {rel}")
        gone = "D" in record.split(" ")[1] and not os.path.lexists(root / rel)
        changed.append([record, rel, "gone" if gone else digest(root / rel, rel)])
    def stamped(rel: str) -> list:
        """Content, size and time, as for tracked files: a change put back still shows."""
        found = digest(root / rel, rel)
        info = os.lstat(root / rel)
        return [rel, found, info.st_size, info.st_mtime_ns]

    untracked = [stamped(rel) for rel in status["untracked"] if not _cached(rel)]

    ignored = []
    for rel in status["ignored"]:
        if _cached(rel):
            continue
        if rel.endswith("/"):
            if venv is not None and (root / rel).resolve() == venv:
                continue  # its packages are listed by name
            raise _Doubt(f"an ignored folder that is not a known cache: {rel}")
        if len(ignored) >= MAX_IGNORED:
            raise _Doubt("too many ignored files to compare")
        ignored.append(stamped(rel))
    return {"head": status["head"], "branch": status["branch"], "tracked": tracked,
            "changed": changed, "untracked": untracked, "ignored": ignored}


def _above(root: Path) -> list:
    """pytest reads settings and `conftest.py` from folders over the root."""
    found = []
    for folder in root.parents:
        for name in (*PYTEST_CONFIGS, "conftest.py"):
            path = folder / name
            if path.is_file():
                found.append([str(path), hashlib.sha256(path.read_bytes()).hexdigest()])
    return found


def _identity(path: Path) -> list:
    info = os.stat(path)
    return [str(path), os.path.realpath(path), info.st_size, info.st_mtime_ns]


def _sha(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def key(argv: list[str], cwd: str | Path, root: str | Path,
        env: dict | None = None) -> tuple[str | None, str]:
    """(key, "") for a run that may be reused, else (None, why it has to run).

    `argv`, `cwd` and `env` are what the run is given; `env` defaults to this process's.
    """
    env = dict(os.environ) if env is None else env
    try:
        root = Path(root).resolve()
        cwd = (root / cwd).resolve()
        if not _dcio.is_within(cwd, root):
            raise _Doubt("the working folder is outside the root")
        runner, python, pytest_args = _command(list(argv), cwd, root, env)
        if pytest_args is not None and not PYTEST_REUSE:
            raise _Doubt("passes of pytest are not reused in this version, so it runs")
        _check_env(cwd, root, env)
        if pytest_args is not None:
            _check_args(pytest_args, cwd, root)
        _check_settings(cwd, root, env)
        venv, owned, sites = _installed(python, env)
        parts = {
            "v": 1, "argv": list(argv), "cwd": str(cwd), "root": str(root),
            "runner": _identity(runner), "python": _identity(python),
            "base": _base_of(venv, python) if venv else None,
            "git": _identity(_resolve("git", cwd, env, "git")),  # the suites run it
            "packages": _packages(owned, sites, root), "files": _files(root, venv),
            "above": _above(root),
            "env": _sha({k: v for k, v in env.items()
                         if (k.upper() if os.name == "nt" else k) not in SESSION_ENV}),
        }
        return _sha(parts), ""
    except _Doubt as doubt:
        return None, str(doubt)
    except Exception as exc:  # any failure to look is a reason to run; its text may hold values
        return None, f"could not compare this run with an earlier one ({type(exc).__name__})"


# --------------------------------------------------------------------------
# The store
# --------------------------------------------------------------------------


def _folder() -> Path:
    override = os.environ.get(QUEUE_ENV)
    return Path(override).expanduser().resolve() if override else dc_registry.home_dir()


def _void(folder: Path) -> bool:
    """For 24 h after a fail that could not be written, no pass is given or kept."""
    try:
        return time.time() - (folder / VOID_NAME).stat().st_mtime <= MAX_AGE_SECONDS
    except FileNotFoundError:
        return False


def _read() -> dict | None:
    """{key: {"at", "ok"}}; empty with no store, no pass in a void one, None when it cannot be trusted."""
    try:
        folder = _folder()
        void = _void(folder)
        text = _dcio.read_text(folder / STORE_NAME)
        if text is None:
            return {}
        runs = json.loads(text)["runs"]
        if all(isinstance(r["at"], (int, float)) and isinstance(r["ok"], bool) for r in runs.values()):
            return {k: r for k, r in runs.items() if not (void and r["ok"])}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    return None


def why_not(key: str | None) -> str:
    """Why there is no pass to reuse for `key`, in plain words; "" when there is one."""
    if key is None:
        return "this run has no key"
    runs = _read()
    if runs is None:
        return "the store of passes is unreadable"
    run = runs.get(key)
    if run is None:
        return "no earlier pass of exactly this"
    if not run["ok"]:
        return "the last run of exactly this failed"
    if not 0 <= time.time() - run["at"] <= MAX_AGE_SECONDS:
        return "the earlier pass is older than 24 h"
    return ""


def lookup(key: str | None) -> str | None:
    """When the identical run passed (UTC), or None: run it."""
    if why_not(key):
        return None
    run = (_read() or {}).get(key)
    if not run or not run["ok"]:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(run["at"]))


_UNSEEN = object()  # `seen` left out: nothing is compared


def save(key: str | None, before: str | None, passed: bool = True, seen=_UNSEEN) -> bool:
    """Record a run from its keys taken after and before it. True when written.

    A pass is kept only if the two are the same key: otherwise something changed during the
    run. A failure (`passed=False`) is kept against both, and ends any earlier pass.
    `seen` is the entry before the run: a pass does not replace a fail written since.
    """
    if passed:
        if not key or key != before:
            return False
        keys = {key}
    else:
        keys = {k for k in (key, before) if k}
        if not keys:
            return False
    folder = _folder()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with _dcio.FileLock(folder, "passes.lock", timeout=10):
            now = time.time()
            if passed and _void(folder):  # a fail since may be lost: not a pass
                return False
            runs = {k: r for k, r in (_read() or {}).items() if now - r["at"] <= MAX_AGE_SECONDS}
            old = runs.get(key)
            if passed and seen is not _UNSEEN and old and not old["ok"] and old != seen:
                return False
            runs.update({k: {"at": now, "ok": passed} for k in keys})
            _dcio.atomic_write(folder / STORE_NAME, json.dumps({"v": 1, "runs": runs}))
        return True
    except (OSError, _dcio.DcError):
        if not passed:  # an old pass must not outlive a failure that could not be written
            for end in ((folder / VOID_NAME).touch, (folder / STORE_NAME).unlink):  # both: one may be refused
                try:
                    end()
                except OSError:
                    pass
        return False
