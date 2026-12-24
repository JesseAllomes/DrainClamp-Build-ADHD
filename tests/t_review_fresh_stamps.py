"""Gate 6 checks for dc_review.py: content read once per state, and when another milestone's stamp counts."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import io
import json
import os
import sys
import tempfile
from unittest.mock import patch

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, ENTRY, check, commit, dc_review, dc_verify, failing, fails, fresh_repo, git, held, on_branch, passed, put,
    review, sha, side, st, state, verify)


# one command reads the content once for each state of the files
def counted():
    return patch.object(dc_verify, "content_fingerprint", wraps=dc_verify.content_fingerprint)


u = failing("h-once")
commit(u)  # the tree moved, so only the content can match
with counted() as seen:
    hold = dc_review.check_hold(u)
check("check_hold reads the content once", hold.startswith("FAILED:") and seen.call_count == 1,
      (hold, seen.call_count))


def stored(root, entries):
    block = root / ".agent" / "verify.json"
    block.write_text(json.dumps(entries), encoding="utf-8")
    st(root, "--set", "VERIFY", "--file", str(block))
    for e in entries:
        if not dc_verify.classify(e["argv"]):
            verify(root, "--record", e["id"], "--digest", dc_verify.digest_for(e["argv"], "."), "--status", "fail")


def in_process(root, ran=None):
    argv = ["dc_verify.py", "--root", str(root), "--allow-no-state", "--tier", "milestone"]
    with patch.object(sys, "argv", argv), counted() as seen, patch.object(dc_verify, "run_queued", ran), \
            patch("sys.stdout", new_callable=io.StringIO) as out:
        dc_verify.main()
    return seen.call_count, out.getvalue()


TWO = [ENTRY, {**ENTRY, "id": "two"}]
stored(u, TWO)
put(u, "c.txt", "c\n")
commit(u, "moved")
(u / "c.txt").unlink()
commit(u, "back")  # the same content again, under another HEAD
count, out = in_process(u)
check("two recorded fails and the tier record read the content once", count == 1, (count, out))


def writes(*args, **kwargs):
    put(u, "made.txt", "made\n")
    return {"status": dc_verify.PASS, "duration": 0.0, "output": ""}


stored(u, [ENTRY, {"id": "w", "argv": ["python", "-m", "pytest"], "cwd": ".", "tier": "milestone"},
           {**ENTRY, "id": "two"}])
put(u, "c.txt", "c\n")
commit(u, "moved again")
(u / "c.txt").unlink()
commit(u, "back again")
count, out = in_process(u, writes)
check("a check that changed a file means the content is read again", count == 2 and "two" in out, (count, out))


# another milestone's stamp counts only when its packet was diffed from the needed base or before it
def committed_c(name):
    """c.py changed in a commit after `base`, then an edit on top; a.py edited."""
    root = fresh_repo(name)
    base = sha(root)
    put(root, "c.py", "C = 2\n")
    commit(root)
    put(root, "c.py", "C = 3\n")
    put(root, "a.py", A_PY + "# one\n")
    return root, base


u, base = committed_c("o-cover")
review(u, mid="m2")  # no --base: the commit is never shown
review(u, "--base", base, "--only", "a.py")
held("a HEAD-only round of another milestone does not cover a commit", u, "c.py")

u, base = committed_c("o-moved")
review(u, "--base", base, "--only", "a.py;c.py")
put(u, "c.py", "C = 4\n")
commit(u)
put(u, "c.py", "C = 5\n")
review(u, mid="m2")
code, out = state(u)
check("nor does it clear a file that changed since this milestone's review",
      code == 5 and "changed since review: c.py" in out, out)


def their_base(root, value, key="base_sha"):
    """Rewrite the commit the other milestone's round was diffed from."""
    path = root / ".agent" / "drainclamp-project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["review"]["rounds"][0].pop(key, None) if value is None else \
        data["review"]["rounds"][0].update({key: value})
    path.write_text(json.dumps(data), encoding="utf-8")


u = fresh_repo("o-base")
older = sha(u)
put(u, "b.py", "X = 2\n")
commit(u)
needed = sha(u)
put(u, "c.py", "C = 2\n")
commit(u)
put(u, "a.py", A_PY + "# one\n")
review(u, "--base", needed, mid="m2")
review(u, "--base", needed, "--only", "a.py")
passed("another milestone's round from the needed base counts", u)
their_base(u, older)
passed("and one from an ancestor of it", u)
for label, value in (("a later commit", sha(u)), ("a commit git does not know", "1" * 40), ("no recorded commit", None)):
    their_base(u, value)
    held(f"not one diffed from {label}", u, "c.py")

u = on_branch("o-fork")
fork = dc_review._git(u, "rev-parse", "main").strip()
put(u, "c.py", "C = 2\n")
commit(u)
review(u, "--base", fork, mid="m2")
review(u, "--base", fork, "--only", "a.py")
passed("on a branch, a round from the merge base counts", u)
their_base(u, sha(u))
held("and one from HEAD does not", u, "c.py")
their_base(u, fork)
their_base(u, ["c.py"], "left_out")
held("nor one that left the file out, though a fix stamped it", u, "c.py")

# without --base on a branch the round records HEAD, but its diff started at the merge base
u = on_branch("o-nobase")
fork = dc_review._git(u, "rev-parse", "main").strip()
put(u, "c.py", "C = 2\n")
commit(u)
review(u, "--only", "c.py", mid="m2")
review(u, "--base", fork, "--only", "a.py")
passed("on a branch, another milestone's round without --base counts", u)
their_base(u, {"b.py": fork}, "diffed_from")
held("not for a path that round diffed from HEAD", u, "c.py")
their_base(u, None, "diffed_from")
held("nor when the round was saved without where it was diffed from", u, "c.py")


# another milestone's stamp of the HEAD content must not hide the commits from this packet
def shown_c(root):
    """The last packet shows c.py from before its first commit."""
    text = (root / ".agent" / "review" / side(root)["rounds"][-1]["id"] / "packet.md")
    return "C = 1" in text.read_text(encoding="utf-8")


def work_branch(name):
    root = fresh_repo(name)
    git(root, "checkout", "-q", "-b", "work")
    put(root, "c.py", "C = 2\n")
    commit(root)
    put(root, "c.py", "C = 3\n")
    return root


def then_edit(root):
    """Commit what the other milestone stamped, edit again, review as m1 without --base."""
    commit(root)
    put(root, "c.py", "C = 4\n")
    review(root)


u = work_branch("o-head-branch")
review(u, "--base", "HEAD", "--only", "c.py", mid="m2")
then_edit(u)
check("on a branch, a HEAD-only stamp of another milestone leaves the commits in the packet",
      shown_c(u), state(u))

u = work_branch("o-head-trusted")
review(u, mid="m2")
then_edit(u)
check("a stamp diffed from the merge base still counts for the HEAD content", not shown_c(u), state(u))

u = fresh_repo("o-head-main")
put(u, "a.py", A_PY + "# one\n")
review(u, "--base", sha(u), "--only", "a.py")
commit(u)
put(u, "c.py", "C = 2\n")
commit(u)
put(u, "c.py", "C = 3\n")
review(u, mid="m2")
then_edit(u)
check("on main too, after this milestone's own --base round", shown_c(u), state(u))


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
