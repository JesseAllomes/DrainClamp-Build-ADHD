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
    record, review, rv, sha, side, state, verify)
import dc_pushgate  # noqa: E402


# content reviewed under another milestone is not stale
u = fresh_repo("s-cross")
put(u, "a.py", A_PY + "# one\n")
review(u)
put(u, "a.py", A_PY + "# two\n")
review(u, "--base", "HEAD", mid="m2")  # in main a HEAD-only round counts for no other milestone
passed("content another milestone reviewed is not stale", u)
put(u, "a.py", A_PY + "# three\n")
code, out = state(u)
check("content no round stamped is stale", code == 5 and "STALE" in out, out)
scode, sout = rv(u, "skip", "--milestone", "m2", "--reason", "user said so")
code, out = state(u)
last = side(u)["rounds"][-1]
check("a skip never clears a stale file",
      scode == 0 and last["verdict"] == "SKIPPED" and last["milestone"] == "m2" and code == 5 and "STALE" in out,
      sout + out)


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
check("finish never stamps it",
      code == 6 and last.get("finished") and "c.py" not in (last["stamp"] or {}) and "REVIEW-PASS" not in out, out)
u = on_branch("s-late-base")
code, out = review(u, "--base", "HEAD", "--only", "a.py")
last = side(u)["rounds"][-1]
check("a base that is too late shows nothing, so nothing is stamped",
      code == 6 and last.get("finished") and last["left_out"] == ["a.py"]
      and "a.py" not in (last["stamp"] or {}) and "REVIEW-PASS" not in out, f"{code} {last}")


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
data["tier:milestone"]["when"] = "2020-01-01T00:00:00+00:00"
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


# a base after an unreviewed commit: an uncommitted edit must not carry the whole file past it
u = on_branch("s-late-edit")
fork = dc_review._git(u, "rev-parse", "main").strip()
put(u, "a.py", A_PY + "# one\n# two\n")
code, out = review(u, "--base", "HEAD")
last = side(u)["rounds"][-1]
check("a late base leaves the file out despite an uncommitted edit",
      code == 6 and last.get("finished") and last["left_out"] == ["a.py"]
      and "a.py" not in (last["stamp"] or {}) and "REVIEW-PASS" not in out, f"{code} {last}")
check("the packet says which --base to give", f"--base {fork[:12]}" in packet_of(u), packet_of(u))
# the record an older version wrote for that round: the whole file stamped, nothing left out
sidecar = dc_review.dc_project.sidecar_path(u / ".agent")
data = json.loads(sidecar.read_text(encoding="utf-8"))
old = data["review"]["rounds"][-1]
old.update(left_out=[], unbased=[], coverage="full", stamp={"a.py": old["packet_stamp"]["a.py"]})
sidecar.write_text(json.dumps(data), encoding="utf-8")
code, out = state(u)
check("an old record with a late base covers nothing", "REVIEW-PASS" not in out, out)
commit(u, "two")  # HEAD now holds what the old record stamped
review(u, "--only", "a.py")
check("and the next round without --base still shows the commit", "| # one" in packet_of(u), packet_of(u))
review(u, "--base", fork)
passed("the named --base passes", u)

# a base that hides no unshown commit stays normal
u = on_branch("s-release")
review(u, "--base", "main")
passed("--base at the last release passes", u)
u = on_branch("s-second")
review(u, "--only", "a.py")  # the full first round: shows the commit
passed("the first round passes", u)
put(u, "a.py", A_PY + "# one\n# two\n")
review(u, "--base", "HEAD")
passed("a later --base round after a full first one passes", u)
commit(u, "two")
put(u, "a.py", A_PY + "# one\n# two\n# three\n")
review(u, "--base", "HEAD", "--only", "a.py")
passed("a fix-diff --only round passes", u)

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
code, out = verify(u, "--tier", "milestone")  # no record for these files: not run
newest = json.loads((u / ".agent" / "verify-records.json").read_text(encoding="utf-8"))["tier:milestone"]
check("the run with no record is saved as not run", code == 4 and newest["status"] == "not-run", f"{code} {newest} {out}")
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
review(u, "--base", "HEAD", "--only", "a.py;c.py")  # records where its diff of c.py starts
put(u, "c.py", "C = 2\n")
review(u, "--base", "HEAD", "--only", "c.py", mid="m2")
passed("another milestone's review of a left-out file counts", u)
put(u, "c.py", "C = 3\n")
code, out = state(u)
check("a stamp of older content does not", code != 0 and "left out at the packet cap" in out, out)

# files git cannot hash are never taken as put back
with patch.object(dc_review, "_object_ids", lambda root, rels: None):
    got = dc_review._same_as(u, "HEAD", ["a.py", "b.py"])
check("with no object ids, no present file is the same as the pin", got == set(), got)


# in main a first --base that is only HEAD, by any name, is labelled like no --base: never clean
LABEL = "uncommitted changes only"


def in_main(name):
    """A commit in a.py nobody was shown, and an edit not committed yet."""
    root = fresh_repo(name)
    put(root, "a.py", A_PY + "# one\n")
    commit(root)
    put(root, "a.py", A_PY + "# one\n# two\n")
    return root


def shown_as(root):
    return [rv(root, cmd, "--milestone", "m1", *more)[1]
            for cmd, more in (("check", ()), ("status", ()), ("check", ("--json",)))]


def as_old(root, base, **link):
    """What check prints once the last round reads as a release before the fix wrote it."""
    path = root / ".agent" / "drainclamp-project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    rnd = data["review"]["rounds"][-1]
    for key in ("head_only", "head_base", "link", "unbased"):
        rnd.pop(key, None)
    rnd.update(base=base, **({"link": link} if link else {}))
    path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    return state(root)[1]


for spelled in ("HEAD", "sha", "tag", "branch"):
    u = in_main(f"r304-{spelled}")
    git(u, "tag", "-a", "v1", "-m", "v1")
    git(u, "branch", "same")
    base = {"HEAD": "HEAD", "sha": sha(u), "tag": "v1", "branch": "same"}[spelled]
    code, out = review(u, "--base", base)
    got = [out, *shown_as(u)]
    last = side(u)["rounds"][-1]
    check(f"a first --base that is HEAD ({spelled}) never passes clean",
          code == 0 and all("REVIEW-PASS" in g and LABEL in g for g in got), got)
    check(f"and its round and packet say it saw HEAD only ({spelled})",
          last.get("head_base") is True and "compared with HEAD only" in packet_of(u), last)
code, out = closes(u)
check("the roadmap write that closes it says so too", code == 0 and LABEL in out, out)
pin = side(u)["rounds"][-1]["base_sha"]
for what, out in (("names HEAD", as_old(u, "HEAD")), ("noted HEAD", as_old(u, "same", head=pin))):
    check(f"an old record that {what} gets the label", "REVIEW-PASS" in out and LABEL in out, out)

u = in_main("r304-older")
code, out = review(u, "--base", "HEAD~1")
got = [out, *shown_as(u)]
check("an older --base that shows the commit still passes clean",
      code == 0 and "| # one" in packet_of(u) and "REVIEW-PASS" in out and not any(LABEL in g for g in got), got)


# the label of a HEAD-only pass is only lifted by a stamp that stands for a review
def labelled_history(name):
    """In main: a.py and b.py committed after `start`, then a HEAD-only round on the edits."""
    root = fresh_repo(name)
    start = dc_review._git(root, "rev-parse", "HEAD").strip()
    put(root, "a.py", A_PY + "# one\n")
    commit(root)
    mid = dc_review._git(root, "rev-parse", "HEAD").strip()
    put(root, "b.py", "B = 2\n")
    commit(root)
    put(root, "a.py", A_PY + "# one\n# two\n")
    put(root, "c.py", "C = 2\n")
    review(root, "--base", "HEAD")
    review(root, "--base", start, "--only", "b.py;c.py")  # narrowed away from a.py
    return root, mid


def as_stamped_whole(root):
    """The last round as an older version wrote it: every packet file stamped, nothing left out."""
    path = dc_review.dc_project.sidecar_path(root / ".agent")
    data = json.loads(path.read_text(encoding="utf-8"))
    last = data["review"]["rounds"][-1]
    last.update(left_out=[], unbased=[], coverage="full",
                stamp={**last["stamp"], **last["packet_stamp"]})
    path.write_text(json.dumps(data), encoding="utf-8")
    return last


def still_labelled(name, root):
    out = passed(name + ": passes", root)
    check(name + ": keeps the label", dc_review.HEAD_ONLY in out, out)


u, mid = labelled_history("s-old-unshown")
still_labelled("a narrowed file", u)
path = dc_review.dc_project.sidecar_path(u / ".agent")
data = json.loads(path.read_text(encoding="utf-8"))
data["review"]["rounds"][-1]["stamp"]["a.py"] = dc_review._hash(u, "a.py")  # older records stamped unshown files
path.write_text(json.dumps(data), encoding="utf-8")
still_labelled("an old stamp of a file no packet showed", u)

u, mid = labelled_history("s-old-late")
review(u, "--base", mid, "--only", "a.py;b.py")  # after the commit to a.py
still_labelled("a --base after the commit", u)
last = as_stamped_whole(u)
check("the old record does stamp the late file", "a.py" in last["stamp"], last)
still_labelled("an old stamp behind a late --base", u)

# a plain --only round without --base after a full one stays normal
u = on_branch("s-plain-only")
put(u, "a.py", A_PY + "# one\n# two\n")
review(u)
passed("the full round passes", u)
put(u, "a.py", A_PY + "# one\n# two\n# three\n")
review(u, "--only", "a.py")
out = passed("a plain --only round after it passes", u)
check("and carries no label", dc_review.HEAD_ONLY not in out, out)
check("and shows the edit", "| # three" in packet_of(u), packet_of(u))


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
