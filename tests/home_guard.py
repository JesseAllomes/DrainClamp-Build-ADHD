"""Imported first by every t_*.py: the suite gets its own home, and the real one stays as it is.

A test once ran the hook installer for real and changed the user's Claude settings. From here on
`Path.home()`, `~` and git's global config lead to a throwaway folder, in this process and in
every script it starts. At exit the real home is compared with how it was: a change fails the
suite, whatever its own checks said.
"""
import atexit
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

# A suite started by another suite still guards the real home, not its parent's throwaway one.
REAL = Path(os.environ.get("DC_REAL_HOME") or Path.home())
# Live sessions write these all the time, so only a temporary folder named in them is ours.
SHARED = ("projects.json", "swarm.json", "resume", "resume-hook.log", "queue", "run.json", "passes.json")
# There only while a live session writes the registry or the swarm record: locks and half-written files.
PASSING = re.compile(r"\.dc\.lock|swarm(-[^/]+)?\.lock|\.(projects|swarm)\.json\.\d+\.tmp")
TEMP = str(Path(tempfile.gettempdir()).resolve()).replace("\\", "/").casefold()


def _files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else []


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _temp_names(data: bytes) -> int:
    text = data.decode("utf-8", "replace").replace("\\\\", "/").replace("\\", "/").casefold()
    return text.count(TEMP)


def look() -> dict:
    """What a suite must leave alone -> its content, or how often it names a temporary folder."""
    settings = REAL / ".claude" / "settings.json"
    seen = {"~/.claude/settings.json": hashlib.sha256(_read(settings)).hexdigest()}
    base = REAL / ".drainclamp"
    for path in _files(base):
        rel = path.relative_to(base).as_posix()
        if PASSING.fullmatch(rel):
            continue
        shared = rel.split("/")[0] in SHARED
        count = _temp_names(_read(path)) if shared else 0
        if not shared:
            seen[f"~/.drainclamp/{rel}"] = hashlib.sha256(_read(path)).hexdigest()
        elif count:
            seen[f"~/.drainclamp/{rel} (temporary folders in it)"] = count
    return seen


def _at_exit() -> None:
    now = look()
    changed = sorted(k for k in {*before, *now} if before.get(k) != now.get(k))
    shutil.rmtree(HOME, ignore_errors=True)
    if changed:
        name = "the real home changed during this run: " + ", ".join(changed[:5])
        print(f"FAIL  {name}\n  If you changed it yourself meanwhile, run the suite again.")
        print("FAILURES:", json.dumps([name]))
        sys.stdout.flush()
        os._exit(1)  # an exit handler can't set the exit code any other way


before = look()
HOME = Path(tempfile.mkdtemp(prefix="dchome-"))
(HOME / ".claude").mkdir()
# no `git maintenance` program after every test commit
(HOME / ".gitconfig").write_bytes(b"[user]\n\tname = t\n\temail = t@example.com\n"
                                  b"[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n")
os.environ.update(DC_REAL_HOME=str(REAL), HOME=str(HOME), USERPROFILE=str(HOME))
for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GIT_CONFIG_GLOBAL", "XDG_CONFIG_HOME", "CLAUDE_PID"):
    os.environ.pop(name, None)
# A suite run on its own must not write to the caller's registry or queue; the runner sets its own.
if not os.environ.get("DC_FIXTURES"):
    for name in ("DRAINCLAMP_HOME", "DC_QUEUE_DIR"):
        os.environ.pop(name, None)
# A GIT_DIR or GIT_INDEX_FILE from the caller would point a suite's git at a real repository.
for name in [k for k in os.environ if k.upper().startswith("GIT_")
             and not k.upper().startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))]:
    del os.environ[name]
atexit.register(_at_exit)  # registered first, so it runs after the suite's own clean-up
