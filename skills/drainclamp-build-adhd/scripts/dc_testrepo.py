#!/usr/bin/env python3
"""A ready-made git repository for tests: built once per process, copied for every test.

    from dc_testrepo import copy
    repo = copy(tmp_path / "repo", files={"app.py": "x = 1\\n"})

`copy(dest, files=None, bare=False)` returns `dest` as a Path: a clean repository on branch main with
one empty commit, a made-up identity and hooks switched off in its own config. `dest` must be missing
or an empty folder. `files` (relative path -> text) are written into the working tree and NOT
committed, so a later copy starts no git. `bare=True` gives a bare repository with the same commit
and takes no `files`. Any failure raises `RepoError`. To delete a copy that has commits of its own,
use `remove(folder)`: a plain rmtree fails on git's read-only objects on Windows.

Stdlib only and self-contained. To put this file into any project:

    python dc_testrepo.py vendor PATH      # PATH is a folder or a .py file
"""

from __future__ import annotations

import argparse
import atexit
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

NAME = "Test Repository"
EMAIL = "test@example.invalid"
# A repository's own config beats the user's, so later commits in a copy stay hermetic too.
CONFIG = f"""[user]
\tname = {NAME}
\temail = {EMAIL}
[core]
\thooksPath = .git/nohooks
\tautocrlf = false
[commit]
\tgpgsign = false
[tag]
\tgpgsign = false
[gc]
\tauto = 0
[maintenance]
\tauto = false
"""
WHOLE = ("HEAD", "config", "index", "refs/heads/main")

_templates: dict[str, Path] = {}
_lock = threading.Lock()


class RepoError(RuntimeError):
    """A test repository could not be made or was refused."""


def _writable(folder: Path) -> None:
    """git writes its objects read-only, which stops Windows from deleting them."""
    for path in folder.rglob("*"):
        if path.is_file() and not path.is_symlink():
            os.chmod(path, stat.S_IMODE(path.stat().st_mode) | stat.S_IWRITE)


def _remove(folder: Path, owner: int) -> None:
    if os.getpid() != owner or not folder.exists():  # a forked child must not take its parent's template
        return
    try:
        _writable(folder)
    except OSError:
        pass
    shutil.rmtree(folder, ignore_errors=True)


def remove(folder: str | os.PathLike) -> None:
    """Delete `folder`, git's read-only objects included. A missing folder is fine."""
    folder = Path(folder)
    if not folder.exists():
        return
    try:
        _writable(folder)
        shutil.rmtree(folder)
    except OSError as exc:
        raise RepoError(f"removing {folder} failed: {exc}") from exc


def _build() -> Path:
    git = shutil.which("git")
    if not git or not os.path.isabs(git):  # never one from the current folder
        raise RepoError("git was not found on PATH; a test repository needs it")
    root = Path(tempfile.mkdtemp(prefix="dc-testrepo-"))
    atexit.register(_remove, root, os.getpid())
    side, ready, empty, home = root / "build", root / "template", root / "empty", root / "home"
    empty.mkdir()
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
               GIT_DEFAULT_REF_FORMAT="files", GIT_TERMINAL_PROMPT="0")

    def run(*args: str) -> None:
        try:
            done = subprocess.run([git, *args], env=env, cwd=str(root), stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, errors="replace", timeout=60)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RepoError(f"building the test repository failed: {exc}") from exc
        if done.returncode:
            raise RepoError(f"building the test repository failed (git exit {done.returncode}): "
                            f"{done.stderr.strip() or done.stdout.strip()}")

    try:
        run("init", "-q", f"--template={empty}", "-b", "main", str(side))
        with open(side / ".git" / "config", "a", encoding="utf-8", newline="\n") as handle:
            handle.write(CONFIG)
        run("-C", str(side), "commit", "-q", "--allow-empty", "-m", "initial")
        _writable(side)
        os.rename(side, ready)
    except OSError as exc:
        _remove(root, os.getpid())
        raise RepoError(f"building the test repository failed: {exc}") from exc
    except RepoError:
        _remove(root, os.getpid())
        raise
    return ready


def _template() -> Path:
    with _lock:
        if "work" not in _templates:
            _templates["work"] = _build()
        template = _templates["work"]
    missing = [name for name in WHOLE if not (template / ".git" / name).is_file()]
    if missing:
        raise RepoError(f"the template repository is half-built (missing {', '.join(missing)}): {template}")
    return template


def _inside(name: str) -> Path:
    path = Path(name)
    # `anchor` catches a drive or a leading slash, which would replace `dest` when joined.
    if not path.parts or path.anchor or ".." in path.parts:
        raise RepoError(f"refused: {name!r} is not a path inside the repository")
    return path


def copy(dest: str | os.PathLike, files: dict[str, str] | None = None, bare: bool = False) -> Path:
    """A fresh repository at `dest`; see the module docstring."""
    dest = Path(dest)
    extra = [(_inside(name), text) for name, text in (files or {}).items()]
    if bare and extra:
        raise RepoError("refused: a bare repository has no working tree for files")
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise RepoError(f"refused: {dest} exists and is not an empty folder")
    template = _template()
    try:
        if bare:
            shutil.copytree(template / ".git", dest, dirs_exist_ok=True)
            (dest / "index").unlink()
            config = dest / "config"
            text = config.read_text(encoding="utf-8")
            config.write_text(text.replace("bare = false", "bare = true"), encoding="utf-8", newline="\n")
        else:
            shutil.copytree(template, dest, dirs_exist_ok=True)
        for path, text in extra:
            (dest / path).parent.mkdir(parents=True, exist_ok=True)
            (dest / path).write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        raise RepoError(f"copying the test repository to {dest} failed: {exc}") from exc
    return dest


def vendor(path: str | os.PathLike) -> Path:
    """Write this file to `path` (a folder or a .py file); never over a different file."""
    target = Path(path)
    if target.suffix != ".py":
        if target.is_file():
            raise RepoError(f"refused: {target} is a file that is not .py")
        target = target / "dc_testrepo.py"
    source = Path(__file__).read_bytes()
    try:
        if target.exists():
            if target.is_file() and target.read_bytes() == source:
                return target
            raise RepoError(f"refused: {target} exists and is different")
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "xb") as handle:
            handle.write(source)
    except OSError as exc:
        raise RepoError(f"writing {target} failed: {exc}") from exc
    return target


def main() -> int:
    parser = argparse.ArgumentParser(prog="dc_testrepo.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("vendor", help="write this helper into a project").add_argument("path")
    args = parser.parse_args()
    try:
        print(f"wrote {vendor(args.path)}")
    except RepoError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
