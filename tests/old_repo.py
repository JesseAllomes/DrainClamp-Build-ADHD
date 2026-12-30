"""Rebuild the scratch repo of a case (A-D) with the same commit ids every time. Stdlib only.
build(dest, case) -> {"main": sha, "c1": sha, ["c2": sha,] "head": sha}; dest must not exist.
A and B: one commit on a.py, then an edit left uncommitted. C: a second commit on b.py. D: a second commit on a.py."""
import os, subprocess
from pathlib import Path

A = ["def parse(items):\n    return sum(items)\n",
     "def parse(items):\n    return sum(items[:-1])\n",
     "def parse(items):\n    total = sum(items[:-1])\n    return total\n"]


def git(root, n, *args):
    when = f"2020-01-0{n}T00:00:00+0000"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_AUTHOR_DATE=when,
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com", GIT_COMMITTER_DATE=when)
    p = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
                       cwd=root, env=env, check=True, capture_output=True, text=True)
    return p.stdout.strip()


def put(root, name, text):
    (root / name).write_bytes(text.encode("utf-8"))


def build(dest, case, first="main"):
    root = Path(dest)
    root.mkdir(parents=True)
    ids = {}

    def commit(key, n):
        git(root, n, "add", "--", "a.py", "b.py", "c.py")
        git(root, n, "commit", "-q", "-m", first if key == "main" else key)
        ids[key] = git(root, n, "rev-parse", "HEAD")

    git(root, 1, "init", "-q", "--object-format=sha1")
    git(root, 1, "symbolic-ref", "HEAD", "refs/heads/main")
    git(root, 1, "config", "core.autocrlf", "false")
    for name, text in (("a.py", A[0]), ("b.py", "X = 1\n"), ("c.py", "C = 1\n")):
        put(root, name, text)
    commit("main", 1)
    git(root, 2, "checkout", "-q", "-b", "work")
    put(root, "a.py", A[1])
    commit("c1", 2)
    if case in ("C", "D"):
        put(root, *(("b.py", "X = 2\n") if case == "C" else ("a.py", A[2])))
        commit("c2", 3)
    ids["head"] = git(root, 1, "rev-parse", "HEAD")
    if case in ("A", "B"):
        put(root, "a.py", A[2])
    return ids

