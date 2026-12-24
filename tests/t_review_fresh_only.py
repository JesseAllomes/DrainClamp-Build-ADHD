"""Gate 6 checks for dc_review.py: a changed file no round reviewed is never a pass."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, ROADMAP, SCRIPTS, check, commit, dc_review, dc_verify, fails, fresh_repo, git, green, held, listed,
    make_repo, passed, put, ready, review, rv, set_roadmap, sha, side, st, state)
import dc_pushgate  # noqa: E402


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


# a fail is matched on file content, so a commit of the failed files does not lift it
def verify(root, *args):
    p = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_verify.py"), "--root", str(root),
                        "--allow-no-state", *args], capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


ENTRY = {"id": "own", "argv": ["python", "check.py"], "cwd": ".", "tier": "milestone"}


def record(root, status):
    digest = dc_verify.digest_for(ENTRY["argv"], ".")
    return verify(root, "--record", "own", "--digest", digest, "--status", status)


def failing(name, sub="", crlf=False):
    """A project with an uncommitted file and a real recorded milestone fail on it."""
    root = make_repo(name, sub)
    block = root / ".agent" / "verify.json"
    block.write_text(json.dumps([ENTRY]), encoding="utf-8")
    st(root, "--set", "VERIFY", "--file", str(block))
    if crlf:
        git(root, "config", "core.autocrlf", "true")
    (root / "n.py").write_bytes(b"N = 1\r\n" if crlf else b"N = 1\n")
    record(root, "fail")
    verify(root, "--tier", "milestone")
    return root


def closes(root):
    return set_roadmap(root, "done")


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


# an `earlier` no run wrote holds like an unknown fail until that tier passes
u = fresh_repo("h-odd")
agent = u / ".agent"


def odd(earlier, status="fail"):
    """A milestone record whose own fail has lapsed, with `earlier` as given."""
    rec = {"digest": "d", "tree": "0" * 40, "status": status, "when": "2999-01-01T00:00:00+00:00",
           "earlier": earlier}
    (agent / "verify-records.json").write_text(json.dumps({"tier:milestone": rec}), encoding="utf-8")


for value, status in (("x", "fail"), ([], "fail"), ([5], "fail"), ([{}], "fail"), ([{"content": 5}], "fail"),
                      ("x", "pass")):
    odd(value, status)
    check(f"a damaged `earlier` holds: {value!r} on a {status}",
          dc_review.check_hold(u).startswith("FAILED: the milestone"), dc_review.check_hold(u))
now_tree = dc_verify.tree_fingerprint(u)
odd("x")
dc_verify.save_record(agent, "tier:final", dc_verify.verify_digest(u), "pass", "", now_tree)
with patch.object(dc_pushgate, "status", lambda root, home: (True, [])):
    rc, lines = dc_pushgate.check(u, None)
code, out = closes(u)
check("an older final pass does not lift it, for the push or the close",
      dc_review.tier_record(u)[0] is None and rc != 0 and code != 0, (lines, out))
dc_verify.save_record(agent, "tier:milestone", "d", "not-run", "")
check("the next save carries it as an unknown fail",
      [f.get("unknown") for f in dc_verify.load_records(agent)["tier:milestone"].get("earlier", [])].count(True) == 1
      and dc_review.failed_tier(u) == "milestone", dc_verify.load_records(agent))
dc_verify.save_record(agent, "tier:milestone", "d", "pass", "", now_tree)
check("a pass of that tier lifts it", dc_review.failed_tier(u) == "", dc_verify.load_records(agent))

# during a fix window, only a run changes the kept fails
held_fail = {"tree": "1" * 40, "when": "2026-01-01T00:00:00+00:00"}
pinned = {"digest": "d", "tree": now_tree, "status": "fail", "when": "2026-01-02T00:00:00+00:00",
          "earlier": [held_fail]}


def breach(change=None, run=None):
    """What a scope check says after `change` by hand, or a real save of `run`."""
    path = agent / "verify-records.json"
    path.write_text(json.dumps({"tier:milestone": pinned}), encoding="utf-8")
    fix = {"records": dc_review.record_pins(u), "records_at": dc_verify.load_records(agent)}
    dc_verify.slim_fix(u, fix)
    dc_verify.slim_fix(u, fix)  # the scope check cuts it again
    if change:
        rec = {k: v for k, v in {**pinned, **change}.items() if v != "drop"}
        path.write_text(json.dumps({"tier:milestone": rec}), encoding="utf-8")
    if run:
        dc_verify.save_record(agent, "tier:milestone", "d", run, "", None if run == "not-run" else now_tree)
    return dc_review.record_breach(u, fix["records"], fix["records_at"])


for label, change in (("removed", {"earlier": "drop"}), ("added to", {"earlier": [held_fail, {"unknown": True}]}),
                      ("damaged", {"earlier": [held_fail, 5]}),
                      ("removed under a not-run", {"earlier": "drop", "status": "not-run", "tree": None,
                                                   "when": "2999-01-01T00:00:00+00:00"})):
    got = breach(change)
    check(f"kept fails {label} by hand are a breach", got == ["tier:milestone"], got)
pinned["tree"] = "2" * 40  # the fixer moved the files since the pin
for run in ("fail", "not-run", "pass"):
    got = breach(run=run)
    check(f"a real {run} in the window passes scope", got == [], got)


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


# main, no --base for the second milestone: a commit of exactly what this one passed links its stamp
def linked_repo(name, committed=b"C = 2\n", then=()):
    """m1 passes c.py = 2; `committed`, then `then`, is committed, edited again and reviewed by m2 without --base."""
    root = fresh_repo(name)
    put(root, "c.py", "C = 2\n")
    review(root, "--base", sha(root), "--only", "c.py")
    (root / "c.py").write_bytes(committed)
    git(root, "-c", "core.autocrlf=false", "add", "c.py")
    git(root, "commit", "-q", "-m", "work")
    for rel, later in then:
        (root / rel).write_bytes(later)
        commit(root)
    put(root, "c.py", "C = 3\n")
    review(root, mid="m2")
    return root


u = linked_repo("o-link")
passed("another milestone's round from the commit of what this one passed counts", u)
for label, data in (("one other byte", b"C = 4\n"), ("another line end", b"C = 2\r\n")):
    code, out = state(linked_repo("o-link-" + label.split()[-1], data))
    check(f"not when the commit it started from holds {label}", code == 5 and "changed since review: c.py" in out, out)

path = u / ".agent" / "drainclamp-project.json"
saved = path.read_text(encoding="utf-8")
for label, value, said in (("unreadable", "1" * 40, "git cannot read c.py at 111111111111"),
                           ("unrecorded", None, "recorded no commit its diff of c.py started from")):
    data = json.loads(saved)
    data["review"]["rounds"][1]["base_sha"] = value
    path.write_text(json.dumps(data), encoding="utf-8")
    code, out = state(u)
    check(f"an {label} start is STALE and says why", code == 5 and said in out, out)


# the saved records of that pair, one thing changed at a time
def doctored(change):
    data = json.loads(saved)
    change(data["review"])
    path.write_text(json.dumps(data), encoding="utf-8")
    return state(u)


def waived(mid, rel="c.py"):
    return lambda r: r["findings"].append(
        {"id": "F1", "round": "R1", "milestone": mid, "severity": "high", "file": rel, "status": "waived"})


path.write_text(saved, encoding="utf-8")
passed("the saved records read as counted", u)
for label, change in (("a waived finding of a third milestone on the file", waived("m3")),
                      ("a waived finding of this one on another file", waived("m1", "b.py"))):
    code, out = doctored(change)
    check(f"{label} keeps the link", code == 0 and "REVIEW-PASS" in out, out)
for label, change in (
        ("this one's round failed", lambda r: r["rounds"][0].update(verdict="FINDINGS 1")),
        ("this one's round has a waived finding", waived("m1")),
        ("this one's round saw it cut short", lambda r: r["rounds"][0]["link"].update(clipped=["c.py"])),
        ("this one's round left it out", lambda r: r["rounds"][0].update(left_out=["c.py"])),
        ("the other round has a waived finding", waived("m2")),
        ("the other round saw it cut short", lambda r: r["rounds"][1]["link"].update(clipped=["c.py"]))):
    code, out = doctored(change)
    check(f"no link when {label}", code == 5 and "changed since review: c.py" in out, out)
path.write_text(saved, encoding="utf-8")
# the stamp of a path git filters is a sha256 of its bytes, not an object id
for data, same in ((b"C = 2\n", True), (b"C = 4\n", False)):
    got = dc_review._holds(u, "HEAD", "c.py", hashlib.sha256(data).hexdigest()[:16])
    check(f"a sha256 stamp {'matches equal bytes' if same else 'misses one other byte'}", got is same, got)
# a later round of this one that never finished is its last, and it gives no link
green(u)
rv(u, "packet", "--milestone", "m1")
last = side(u)["rounds"][-1]
code, out = state(u)
check("no link while this one's last round is open",
      last["milestone"] == "m1" and not last["finished"] and code == 5 and "changed since review: c.py" in out, out)

passed("commits that leave the file alone keep the link",
       linked_repo("o-link-by", then=[("b.py", b"X = 2\n"), ("b.py", b"X = 1\n")]))
code, out = state(linked_repo("o-link-aba", then=[("c.py", b"C = 9\n"), ("c.py", b"C = 2\n")]))
check("changed and put back between the two is STALE", code == 5 and "changed since review: c.py" in out, out)


def chain(name, committed):
    """m1 passes c.py = 2, m2 goes on from the commit of `committed`, m3 from the commit of what m2 passed."""
    root = fresh_repo(name)
    put(root, "c.py", "C = 2\n")
    review(root, "--base", sha(root), "--only", "c.py")
    (root / "c.py").write_bytes(committed)
    commit(root)
    put(root, "c.py", "C = 3\n")
    review(root, "--base", sha(root), "--only", "c.py", mid="m2")  # without --base: head-only, no link
    commit(root)
    put(root, "c.py", "C = 4\n")
    (root / ".agent" / "rm.md").write_text(ROADMAP + "\n| m3 | last work | c.py | pending | m2 |", encoding="utf-8")
    st(root, "--set", "ROADMAP", "--file", str(root / ".agent" / "rm.md"))
    review(root, mid="m3")
    assert [r["milestone"] for r in side(root)["rounds"]] == ["m1", "m2", "m3"]
    return root


passed("a chain of three with every link good counts", chain("o-chain", b"C = 2\n"))
code, out = state(chain("o-chain-cut", b"C = 9\n"))
check("not when its middle link does not hold", code == 5 and "changed since review: c.py" in out, out)


# the caller's GIT_DIR and the like never reach a suite or its children
u = fresh_repo("e-gitdir")
held_sha = sha(u)
hostile = {"GIT_DIR": str(u / ".git"), "GIT_WORK_TREE": str(u), "GIT_INDEX_FILE": str(u / ".git" / "index")}
here = tempfile.mkdtemp(prefix="dcenv-")
for label, load in (("the suites", "import home_guard"), ("dc_selftest", "import dc_selftest; dc_selftest.drop_git_env()")):
    code = (f"import sys; sys.path[:0] = [{str(Path(__file__).parent)!r}, {str(SCRIPTS)!r}]; {load}\n"
            "import subprocess\n"
            "for a in (['init', '-q'], ['-c', 'user.name=t', '-c', 'user.email=t@example.com', 'commit', '-q',"
            " '--allow-empty', '-m', 'x']):\n    subprocess.run(['git', *a], check=True)\n")
    p = subprocess.run([sys.executable, "-B", "-c", code], cwd=tempfile.mkdtemp(dir=here), capture_output=True,
                       text=True, env={**os.environ, **hostile})
    check(f"an inherited GIT_DIR leaves that repository alone: {label}",
          p.returncode == 0 and sha(u) == held_sha, p.stderr)


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
