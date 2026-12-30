"""Gate 6 checks for dc_review.py: unreviewed files stay named across branches and merges."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, check, commit, fails, fresh_repo, git, held, passed, put, ready, review, sha, state)


# branches: what main brought in, and what merging into main must not forget
u = fresh_repo("u-merge-in")
base = sha(u)
git(u, "checkout", "-q", "-b", "feat")
put(u, "a.py", A_PY + "# one\n")
commit(u)
git(u, "checkout", "-q", "main")
put(u, "b.py", "X = 2\n")
commit(u, "main work")
git(u, "checkout", "-q", "feat")
git(u, "merge", "-q", "--no-edit", "main")
review(u, "--base", base, "--only", "a.py")
passed("a file a merge from main brought in unchanged is not named", u)

u = fresh_repo("u-conflict")
git(u, "checkout", "-q", "-b", "feat")
put(u, "a.py", A_PY + "# one\n")
put(u, "b.py", "X = 2\n")
commit(u)
git(u, "checkout", "-q", "main")
put(u, "b.py", "X = 3\n")
commit(u, "main work")
git(u, "checkout", "-q", "feat")
try:
    git(u, "merge", "-q", "--no-edit", "main")
except Exception:
    put(u, "b.py", "X = 4\n")
    commit(u, "resolve")
review(u, "--only", "a.py")
held("a conflict resolved differently is named", u, "b.py")


def on_feat(root, with_base):
    """a.py and c.py committed on feat; the one finished round holds a.py only."""
    base = sha(root)
    git(root, "checkout", "-q", "-b", "feat")
    put(root, "a.py", A_PY + "# one\n")
    put(root, "c.py", "C = 2\n")
    commit(root)
    review(root, *(["--base", base] if with_base else []), "--only", "a.py")


for label, how in (("ff", "--ff-only"), ("merge commit", "--no-ff")):
    for with_base in (False, True):
        tag = f"{label}{' --base' if with_base else ''}"
        u = ready(("on feat", with_base), "u-merged-" + tag.replace(" ", ""),
                  lambda root: on_feat(root, with_base), fresh_repo)
        held(tag + ": on the branch the dropped file is named", u, "c.py")
        git(u, "checkout", "-q", "main")
        git(u, "merge", "-q", how, "--no-edit", "feat")
        held(tag + ": still named after merging into main", u, "c.py")

# a plain packet (no --only, no --base) on a branch does not hold the committed file either
u = fresh_repo("u-plain")
git(u, "checkout", "-q", "-b", "feat")
put(u, "c.py", "C = 2\n")
commit(u)
put(u, "a.py", A_PY + "# one\n")
review(u)
held("plain packet: the committed file is named on the branch", u, "c.py")
commit(u)
git(u, "checkout", "-q", "main")
git(u, "merge", "-q", "--ff-only", "feat")
held("plain packet: still named after merging into main", u, "c.py")

u = fresh_repo("u-no-main")
git(u, "branch", "-M", "trunk")
put(u, "a.py", A_PY + "# one\n")
review(u, "--only", "a.py")
put(u, "c.py", "C = 2\n")
commit(u)
held("no main branch: the pinned base finds a later commit", u, "c.py")

u = fresh_repo("u-on-main")
put(u, "a.py", A_PY + "# one\n")
review(u, "--only", "a.py")
put(u, "c.py", "C = 2\n")
commit(u)
held("on main itself the pinned base finds a later commit", u, "c.py")

u = fresh_repo("u-unrelated")
git(u, "checkout", "-q", "--orphan", "lone")
commit(u, "lone")
put(u, "a.py", A_PY + "# one\n")
review(u)
code, out = state(u)
check("no merge base with main is NOT-RUN with the reason", code == 6 and "merge base" in out, out)


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
