"""Gate 6 checks for dc_review.py: how far back a --base round has to reach."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"
from review_fixtures import (  # noqa: E402
    check, commit, dc_review, fails, fresh_repo, git, put, review, sha, side, state)

FILL = "".join(f"x{i} = {i}\n" for i in range(60))
ONE = "one = 1\n" + FILL
GONE = "1" * 40


def later(root, note):
    """A commit dated long after every round, so the clock cannot blur which came first."""
    os.environ["GIT_COMMITTER_DATE"] = "2090-01-01T00:00:00+00:00"
    try:
        commit(root, note)
    finally:
        del os.environ["GIT_COMMITTER_DATE"]
    return sha(root)


def repinned(root, pin, at=0):
    path = root / ".agent" / "drainclamp-project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["review"]["rounds"][at]["base_sha"] = pin
    path.write_text(json.dumps(data), encoding="utf-8")


def stray(root, parent):
    """A commit that exists and is no ancestor of HEAD."""
    return dc_review._git(root, "commit-tree", "-m", "side", "-p", parent, parent + "^{tree}").strip()


def packet_of(root):
    return (root / ".agent" / "review" / side(root)["rounds"][-1]["id"] / "packet.md").read_text(encoding="utf-8")


def worked(name, rounds=1):
    """(repo on main with `rounds` rounds on c.py, then a.py committed and edited again; start; that commit)"""
    u = fresh_repo(name)
    start = sha(u)
    for n in range(rounds):
        put(u, "c.py", f"C = {n + 2}\n")
        review(u)
    put(u, "a.py", ONE)
    work = later(u, "one")
    put(u, "a.py", ONE + "two = 2\n")
    return u, start, work


def late_then_true(name, u, start, work):
    _, done = review(u, "--base", work)
    code, out = state(u)
    check(name + ": a --base after the work is no pass and names the file",
          "REVIEW-PASS" not in done and code != 0 and "REVIEW-PASS" not in out and "a.py" in out, done + out)
    review(u, "--base", start)
    code, out = state(u)
    check(name + ": the true start as --base passes",
          "one = 1" in packet_of(u) and code == 0 and "REVIEW-PASS" in out, out)


u, start, work = worked("b-stray")
repinned(u, stray(u, start))
late_then_true("only pin stray", u, start, work)

u, start, work = worked("b-both", rounds=2)
repinned(u, stray(u, start), 0)
repinned(u, work, 1)
late_then_true("one good and one older stray pin", u, start, work)

u, start, work = worked("b-gone")
repinned(u, GONE)
late_then_true("only pin gone", u, start, work)


def branched(name):
    """On `work`, with a.py's edit committed; main started at the fork."""
    u = fresh_repo(name)
    put(u, "a.py", FILL)
    commit(u, "fill")
    git(u, "checkout", "-q", "-b", "work")
    put(u, "a.py", ONE)
    commit(u, "one")
    return u


u = branched("b-main")
git(u, "checkout", "-q", "main")
put(u, "a.py", FILL + "theirs = 1\n")
commit(u, "theirs")
git(u, "checkout", "-q", "work")
review(u, "--base", "main")
code, out = state(u)
check("a --base on a main that moved on shows the file and passes",
      "one = 1" in packet_of(u) and code == 0 and "REVIEW-PASS" in out, out)

u = branched("b-third")
git(u, "checkout", "-q", "-b", "other")
put(u, "b.py", "B = 2\n")
commit(u, "elsewhere")
git(u, "checkout", "-q", "work")
put(u, "a.py", ONE + "two = 2\n")
_, done = review(u, "--base", "other")
code, out = state(u)
check("a --base on a third branch that holds the edit still does not count",
      "REVIEW-PASS" not in done and code != 0 and "REVIEW-PASS" not in out and "a.py" in out, done + out)

u, start, work = worked("b-tree")
tree = dc_review._git(u, "hash-object", "-w", "-t", "tree", os.devnull).strip()
check("set-up: git names the empty tree", len(tree) >= 40, tree)
green_code, done = review(u, "--base", tree)
code, out = state(u)
check("a --base that names a tree gives no traceback", "Traceback" not in done, done[-1500:])
check("a --base that names a tree passes nothing it did not show",
      code != 0 and "REVIEW-PASS" not in out or "one = 1" in packet_of(u), out)

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
