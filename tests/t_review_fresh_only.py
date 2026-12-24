"""Gate 6 checks for dc_review.py: a changed file no round reviewed is never a pass."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, check, commit, fails, fresh_repo, git, green, held, listed, make_repo, passed, put, ready,
    review, rv, sha, side, state)


# a committed edit dropped by --only
u = fresh_repo("u-committed")
base = sha(u)
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
commit(u)
code, out = review(u, "--base", base, "--only", "a.py")
check("finish with a dropped file is not a pass", code == 6 and "REVIEW-PASS" not in out, out)
check("the packet line counts what --only left out", "--only left out 1" in out, out)
held("check names the committed file --only dropped", u, "c.py")
check("the stored verdict agrees with check", side(u)["rounds"][-1]["verdict"] == "NOT-RUN", side(u)["rounds"][-1])
out = state(u)[1]
check("check prints the pasteable line", "UNREVIEWED: SHOWING 1/1: c.py" in out, out)
check("status prints it too", "UNREVIEWED: SHOWING 1/1: c.py" in rv(u, "status", "--milestone", "m1")[1])
review(u, "--base", base, "--only", "c.py")
passed("a later --only round on it passes", u)

# the same with uncommitted edits, then a later edit to a file no round had
def dropped(name):
    """Uncommitted edits to a.py and c.py; the one finished round holds a.py only."""
    def build(root):
        put(root, "a.py", A_PY + "# one\n")
        put(root, "c.py", "C = 2\n")
        review(root, "--only", "a.py")
    return ready("dropped", name, build, fresh_repo)


u = dropped("u-open")
held("an uncommitted edit --only dropped is named", u, "c.py")
review(u, "--only", "c.py")
passed("a later round on the uncommitted edit passes", u)
put(u, "b.py", "X = 2\n")
held("an edit after the rounds to a file none had is named", u, "b.py")

# a narrowed edit that is put back stops being required
u = dropped("u-reverted")
put(u, "c.py", "C = 1\n")
passed("a dropped edit that was reverted no longer blocks", u)

# deleted and renamed
for label, git_args, gone in (("delete", ("rm", "-q", "c.py"), "c.py"), ("rename", ("mv", "c.py", "d.py"), "d.py")):
    u = fresh_repo("u-" + label)
    base = sha(u)
    put(u, "a.py", A_PY + "# one\n")
    git(u, *git_args)
    commit(u)
    review(u, "--base", base, "--only", "a.py")
    held(label + ": named while unreviewed", u, gone)
    review(u, "--base", base, "--only", gone)
    passed(label + ": cleared by a round that holds it", u)

# not counted files are said, never named as unreviewed
u = fresh_repo("u-cache")
put(u, "a.py", A_PY + "# one\n")
(u / "__pycache__").mkdir()
(u / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"cache")
review(u, "--only", "a.py")
out = passed("caches and .agent never block", u)
check("the not-counted line names them", "NOT COUNTED (cache or .agent): SHOWING " in out
      and "__pycache__/a.cpython-312.pyc" in out, out)
got = listed(u, "not_counted")
check("--json has not_counted", "__pycache__/a.cpython-312.pyc" in (got or []), got)

# skip
u = fresh_repo("u-skip")
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
green(u)
rv(u, "skip", "--milestone", "m1", "--reason", "docs only")
code, out = state(u)
check("a plain skip is REVIEW-SKIPPED", code == 0 and "REVIEW-SKIPPED" in out, out)
skipped = side(u)["rounds"][-1]
check("skip saves base_sha and changed", skipped.get("base_sha") and skipped.get("changed"), skipped)
review(u, "--only", "a.py")
code, out = state(u)
check("a skip then a small round stays REVIEW-SKIPPED", code == 0 and "REVIEW-SKIPPED" in out and "R1" in out, out)

# another milestone's rounds
u = fresh_repo("u-other-review")
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
review(u, mid="m2")
review(u, "--only", "a.py")
passed("another milestone's review of the same content covers", u)
put(u, "c.py", "C = 3\n")
review(u, "--only", "a.py")
held("an edit after the other milestone's review is not covered", u, "c.py")
u = fresh_repo("u-other-skip")
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
rv(u, "skip", "--milestone", "m2", "--reason", "docs only")
review(u, "--only", "a.py")
held("another milestone's skip does not cover", u, "c.py")

# unknown base, unknown change set
u = fresh_repo("u-gone")
put(u, "a.py", A_PY + "# one\n")
review(u)
path = u / ".agent" / "drainclamp-project.json"
data = json.loads(path.read_text(encoding="utf-8"))
data["review"]["rounds"][0]["base_sha"] = "1" * 40
path.write_text(json.dumps(data), encoding="utf-8")
code, out = state(u)
check("a pinned base git cannot read is STALE", code == 5 and "STALE" in out and "R1" in out, out)
u = fresh_repo("u-nothing")
code, out = review(u, "--only", "a.py")
code, out = state(u)
check("nothing changed and no --base is NOT-RUN", code == 6 and "--base" in out, out)

# a repository with no commit yet
u = make_repo("u-unborn")
git(u, "branch", "-M", "trunk")  # the seed's commit must not stand as an unrelated main
git(u, "checkout", "-q", "--orphan", "new")
git(u, "add", "b.py")
rv(u, "config", "--mode", "milestone")
review(u, "--only", "a.py")
empty = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
check("an unborn HEAD pins the empty tree", side(u)["rounds"][0].get("base_sha") == empty, side(u)["rounds"][0])
commit(u)
held("the first commit cannot hide a dropped file", u, "b.py")


# content reviewed under another milestone is not stale
u = fresh_repo("s-cross")
put(u, "a.py", A_PY + "# one\n")
review(u)
put(u, "a.py", A_PY + "# two\n")
review(u, mid="m2")
passed("content another milestone reviewed is not stale", u)
put(u, "a.py", A_PY + "# three\n")
code, out = state(u)
check("content no round stamped is stale", code == 5 and "STALE" in out, out)
rv(u, "skip", "--milestone", "m2", "--reason", "user said so")
code, out = state(u)
check("a skip never clears a stale file", code == 5 and "STALE" in out, out)


def packet_of(root):
    return (root / ".agent" / "review" / side(root)["rounds"][-1]["id"] / "packet.md").read_text(encoding="utf-8")


def on_branch(name):
    """a.py changed in a commit on a branch ahead of main."""
    root = fresh_repo(name)
    git(root, "checkout", "-q", "-b", "work")
    put(root, "a.py", A_PY + "# one\n")
    commit(root)
    return root


# without --base the committed part is shown
u = on_branch("s-committed")
review(u, "--only", "a.py")
check("an only-committed file is shown from the merge base",
      "| # one" in packet_of(u) and "no textual diff" not in packet_of(u), packet_of(u))
u = on_branch("s-both")
put(u, "a.py", A_PY + "# one\n# two\n")
review(u)
got = packet_of(u)
check("a committed part shows beside an uncommitted edit", "| # one" in got and "| # two" in got
      and "+" in got.split("| # one")[0].splitlines()[-1], got)

# a text file with nothing to diff is left out, never stamped
u = fresh_repo("s-nodiff")
put(u, "a.py", A_PY + "# one\n")
code, out = review(u, "--only", "a.py;c.py")
last = side(u)["rounds"][-1]
check("a file with no diff is left out and said so",
      last["left_out"] == ["c.py"] and last["coverage"] == "partial" and "--base" in packet_of(u), last)
check("finish never stamps it", "c.py" not in (last["stamp"] or {}) and "REVIEW-PASS" not in out, out)
u = on_branch("s-late-base")
code, out = review(u, "--base", "HEAD", "--only", "a.py")
last = side(u)["rounds"][-1]
check("a base that is too late shows nothing, so nothing is stamped",
      last["left_out"] == ["a.py"] and "a.py" not in (last["stamp"] or {}) and "REVIEW-PASS" not in out, last)


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
