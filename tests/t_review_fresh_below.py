"""Gate 6 checks for dc_review.py: a debt is held under an old record's label, and an old record below the git top level."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"
from review_fixtures import (  # noqa: E402
    check, commit, dc_review, fails, fresh_repo, git, make_repo, put, review, sha, state)

from old_repo import A  # noqa: E402

RECORD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "old_records", "1.21.4-E.json")


def old_record(u, paths):
    """The last round as an older version wrote it: `paths` stamped, no note of what it left out."""
    path = u / ".agent" / "drainclamp-project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    r = data["review"]["rounds"][-1]
    for key in ("left_out", "unbased", "owed", "record"):
        r.pop(key, None)
    r["stamp"].update(dc_review._stamps(u, list(paths)))
    path.write_text(json.dumps(data), encoding="utf-8")


def owed(name, record):
    """(repo, fork, result of `check`): q.py changed before the base of every round that was asked for it."""
    u = fresh_repo(name)
    fork = sha(u)
    git(u, "checkout", "-q", "-b", "work")
    put(u, "q.py", "q = 1\n")
    commit(u, "q")
    late = sha(u)
    put(u, "b.py", "X = 2\n")
    commit(u, "b")
    if record:
        review(u, "--base", late, "--only", "b.py")
        old_record(u, ("b.py",))
    review(u, "--base", late)
    git(u, "branch", "-f", "main", "HEAD")
    git(u, "checkout", "-q", "-b", "next")
    put(u, "q.py", "q = 2\n")
    commit(u, "q2")
    review(u, "--base", late)
    return u, fork, state(u)


for record in (False, True):
    u, fork, (code, out) = owed(f"owed-{record}", record)
    check(f"case r330 q.py owed{', an old record' if record else ''}: NOT-RUN, q.py and its --base",
          code != 0 and "NOT-RUN" in out and f"left out by an earlier round: q.py; run the packet with --base {fork[:12]}"
          in out, out)

review(u, "--base", fork, "--only", "q.py")
code, out = state(u)
check("case r330 the debt paid: passes, the old record's label stays",
      code == 0 and "REVIEW-PASS" in out and "can't be shown, old record: b.py" in out and "still owed" not in out, out)

# r332: case v E of t_review_fresh_owed with the project in a subfolder of the git top level
u = make_repo("v-below", "app")
os.remove(u / ".drainclamp-project")  # --root names the project; the old record never listed this file
for rel, text in (("a.py", A[0]), ("b.py", "X = 1\n"), ("c.py", "C = 1\n")):
    put(u, rel, text)
commit(u, "main")
git(u, "branch", "-M", "main")
base = sha(u)
git(u, "checkout", "-q", "-b", "work")
put(u, "a.py", A[1])
commit(u, "c1")
put(u, "a.py", A[2])
with open(RECORD, encoding="utf-8") as f:
    data = json.load(f)
data["review"]["rounds"][0]["base_sha"] = base  # this repo's commit ids differ from the recorded ones
(u / ".agent" / "drainclamp-project.json").write_text(json.dumps(data), encoding="utf-8")
git(u, "branch", "-f", "main", "HEAD")
git(u, "checkout", "-q", "-b", "next")
put(u, "z.py", "z = 1\n")
commit(u, "z")
review(u, "--base", "main", "--only", "z.py")
code, out = state(u)
check("case r332 below the top level, merged, new branch, z.py only: labelled, a.py named",
      "uncommitted changes only" in out and "can't be shown, old record: a.py" in out, out)

print(f"\n{len(fails)} failed" + (": " + "; ".join(fails) if fails else ""))
sys.exit(1 if fails else 0)
