"""Gate 6 checks for dc_review.py: a changed file no round reviewed is never a pass."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, check, commit, fails, fresh_repo, git, green, held, listed, make_repo, passed, put, ready, review, rv, sha,
    side, state)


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
# a rename is a removal and a new file: both names are owed, and the new one alone does not clear the old one
for label, git_args, gone in (("delete", ("rm", "-q", "c.py"), ("c.py",)),
                              ("rename", ("mv", "c.py", "d.py"), ("c.py", "d.py"))):
    u = fresh_repo("u-" + label)
    base = sha(u)
    put(u, "a.py", A_PY + "# one\n")
    git(u, *git_args)
    commit(u)
    review(u, "--base", base, "--only", "a.py")
    held(label + ": named while unreviewed", u, *gone)
    if label == "rename":
        review(u, "--base", base, "--only", "d.py")
        held("rename: a round on the new name alone leaves the old one owed", u, "c.py")
    review(u, "--base", base, "--only", ";".join(gone))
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
review(u, "--base", "HEAD", mid="m2")  # in main a HEAD-only round counts for no other milestone
review(u, "--base", "HEAD", "--only", "a.py")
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


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
