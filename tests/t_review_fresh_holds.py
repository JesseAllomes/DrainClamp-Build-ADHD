"""Gate 6 checks for dc_review.py: the committed part of a packet, and a recorded fail that holds."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile
from unittest.mock import patch

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, check, closes, commit, dc_review, dc_verify, failing, fails, fresh_repo, git, on_branch, passed, put,
    record, review, rv, side, state, verify)
import dc_pushgate  # noqa: E402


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


# a fail is matched on file content, so a commit of the failed files does not lift it


for label, name, sub, crlf in (("plain", "f-plain", "", False), ("in a sub-folder", "f-sub", "a", False),
                               ("with line endings converted", "f-crlf", "", True)):
    u = failing(name, sub, crlf)
    before = dc_review.check_hold(u)
    commit(u)
    after = dc_review.check_hold(u)
    with patch.object(dc_pushgate, "status", lambda root, home: (True, [])):
        rc, lines = dc_pushgate.check(u, None)
    code, out = closes(u)
    check(f"a commit of the failed files keeps the hold, {label}",
          before.startswith("FAILED: the milestone check") and after == before
          and lines[-1] == f"PUSH: hold ({before})" and code != 0 and "FAILED: the milestone" in out,
          (before, after, lines, out))
    check(f"and no tier vouches, {label}", dc_review.tier_record(u)[0] is None, dc_review.tier_record(u))
    code, out = verify(u, "--tier", "milestone")
    check(f"a rerun after the commit still fails on the recorded run, {label}",
          code != 0 and "FAILED" in dc_review.check_hold(u), out)
    put(u, "n.py", "N = 2\n")
    check(f"changed content lifts it, {label}", dc_review.check_hold(u) == "", dc_review.check_hold(u))

u = failing("f-old")
path = u / ".agent" / "verify-records.json"
data = json.loads(path.read_text(encoding="utf-8"))
for rec in data.values():
    rec.pop("content", None)
path.write_text(json.dumps(data), encoding="utf-8")
held_before = dc_review.check_hold(u)
commit(u)
check("a fail saved before this keeps the old matching",
      held_before.startswith("FAILED:") and dc_review.check_hold(u) == "", (held_before, dc_review.check_hold(u)))

u = failing("f-final")
record(u, "pass")
dc_verify.save_record(u / ".agent", "tier:final", dc_verify.verify_digest(u), "pass", "",
                      dc_verify.tree_fingerprint(u), content=dc_verify.content_fingerprint(u))
path = u / ".agent" / "verify-records.json"
data = json.loads(path.read_text(encoding="utf-8"))
data["tier:final"]["when"] = "2999-01-01T00:00:00+00:00"
path.write_text(json.dumps(data), encoding="utf-8")
commit(u)
check("a newer final pass on the same files still replaces a milestone fail after a commit",
      dc_review.check_hold(u) == "", dc_review.check_hold(u))

# git that cannot say: the fail holds, and no pass is made
UNSURE = "git could not tell whether the files changed"
u = failing("g-now")
index = u / ".git" / "index"
kept = index.read_bytes()
index.write_bytes(b"not an index")
hold = dc_review.check_hold(u)
code, out = closes(u)
check("a recorded fail holds while git fails", UNSURE in hold and hold.startswith("FAILED: the milestone")
      and code != 0 and dc_review.tier_record(u)[0] is None, (hold, out))
index.write_bytes(kept)

u = failing("g-saved")
path = u / ".agent" / "verify-records.json"
path.unlink()
index = u / ".git" / "index"
kept = index.read_bytes()
index.write_bytes(b"not an index")
record(u, "fail")
verify(u, "--tier", "milestone")
index.write_bytes(kept)
put(u, "n.py", "N = 3\n")
hold = dc_review.check_hold(u)
check("a fail saved while git could not say holds until a pass", UNSURE in hold, hold)
record(u, "pass")
verify(u, "--tier", "milestone")
check("and a later pass of that tier lifts it", dc_review.check_hold(u) == "", dc_review.check_hold(u))


# a nested repository: no commit yet is a state, a HEAD git cannot read is not
(u / "nested").mkdir()
git(u / "nested", "init", "-q")
put(u / "nested", "f", "x\n")
check("a nested repository with no commit yet has a known content",
      dc_verify.content_fingerprint(u) is not None)
git(u / "nested", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "x")
ref = u / "nested" / ".git" / dc_review._git(u / "nested", "symbolic-ref", "HEAD").strip()
kept = ref.read_text()
ref.write_text("garbage\n")
check("a nested HEAD git cannot read makes the content unknown", dc_verify.content_fingerprint(u) is None)
ref.write_text(kept)
git(u / "nested", "checkout", "-q", "--orphan", "other")
check("a branch with no commit beside committed ones is known too", dc_verify.content_fingerprint(u) is not None)


# a tier keeps its fails for other files until it passes
def fail_on(root, text):
    put(root, "n.py", text)
    record(root, "fail")
    verify(root, "--tier", "milestone")


def kept_in(root):
    data = json.loads((root / ".agent" / "verify-records.json").read_text(encoding="utf-8"))
    return data["tier:milestone"].get("earlier", [])


u = failing("h-two")
fail_on(u, "N = 2\n")
put(u, "n.py", "N = 1\n")
check("files that failed before the newest fail still hold",
      dc_review.check_hold(u).startswith("FAILED: the milestone") and dc_review.tier_record(u)[0] is None,
      dc_review.check_hold(u))
fail_on(u, "N = 1\n")
fail_on(u, "N = 1\n")
check("the same files are kept once", len(kept_in(u)) == 1, kept_in(u))
put(u, "n.py", "N = 3\n")
verify(u, "--tier", "milestone")  # no record for these files: not run
put(u, "n.py", "N = 1\n")
check("a check that did not run keeps the fail", dc_review.failed_tier(u) == "milestone", kept_in(u))
put(u, "n.py", "N = 2\n")
check("and the older one too", dc_review.failed_tier(u) == "milestone", kept_in(u))
put(u, "n.py", "N = 4\n")
record(u, "pass")
verify(u, "--tier", "milestone")
lifted = []
for text in ("N = 1\n", "N = 2\n"):
    put(u, "n.py", text)
    lifted.append(dc_review.failed_tier(u))
check("a later pass lifts every kept fail", lifted == ["", ""] and not kept_in(u), (lifted, kept_in(u)))

agent = u / ".agent"
for unknown in (True, True, False):  # the last names no files at all
    dc_verify.save_record(agent, "tier:fast", "d", "fail", "", None, unknown=unknown)
dc_verify.save_record(agent, "tier:fast", "d", "not-run", "")
left = dc_verify.load_records(agent)["tier:fast"].get("earlier", [])
check("one unknown fail is kept, and a fail that names no files is not",
      [f.get("unknown") for f in left] == [True], left)


# a file one milestone left out counts once another's review stamped what is there now
u = fresh_repo("l-other")
put(u, "a.py", A_PY + "# one\n")
review(u, "--only", "a.py;c.py")
put(u, "c.py", "C = 2\n")
review(u, "--only", "c.py", mid="m2")
passed("another milestone's review of a left-out file counts", u)
put(u, "c.py", "C = 3\n")
code, out = state(u)
check("a stamp of older content does not", code != 0 and "left out at the packet cap" in out, out)

# files git cannot hash are never taken as put back
with patch.object(dc_review, "_object_ids", lambda root, rels: None):
    got = dc_review._same_as(u, "HEAD", ["a.py", "b.py"])
check("with no object ids, no present file is the same as the pin", got == set(), got)


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
