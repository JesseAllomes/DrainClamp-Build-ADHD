"""Gate 6 checks for dc_review.py: kept fails in a fix window, and stamps linked through commits."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import hashlib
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
    ROADMAP, SCRIPTS, check, closes, commit, dc_review, dc_verify, fails, fresh_repo, git, green, passed, put, review,
    rv, sha, side, st, state)
import dc_pushgate  # noqa: E402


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
      dc_review.tier_record(u)[0] is None and rc != 0 and code != 0 and "FAILED: the milestone" in out,
      (lines, out))
dc_verify.save_record(agent, "tier:milestone", "d", "not-run", "")
check("the next save carries it as an unknown fail",
      [f.get("unknown") for f in dc_verify.load_records(agent)["tier:milestone"].get("earlier", [])].count(True) == 1
      and dc_review.failed_tier(u) == "milestone", dc_verify.load_records(agent))
dc_verify.save_record(agent, "tier:milestone", "d", "pass", "", now_tree)
check("a pass of that tier lifts it", dc_review.failed_tier(u) == "", dc_verify.load_records(agent))

# a verdict names ten paths, then counts the rest
many = [f"p{i}.py" for i in range(12)]
check("a list past the cap ends with the count of the rest",
      dc_review._names(many) == ", ".join(many[:10]) + " (+2)"
      and dc_review._names(many[:10]) == ", ".join(many[:10]), dc_review._names(many))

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
other = side(u)["rounds"][1]
check("and it does though that round is HEAD-only, in main", other.get("head_only") is True, other)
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
        ("the other round has a waived finding", waived("m2")),
        ("the other round saw it cut short", lambda r: r["rounds"][1]["link"].update(clipped=["c.py"]))):
    code, out = doctored(change)
    check(f"no link when {label}", code == 5 and "changed since review: c.py" in out, out)
# a stamp on a left-out file is a fix's, no review: the file reads as never reviewed, not as moved
code, out = doctored(lambda r: r["rounds"][0].update(left_out=["c.py"]))
check("no link when this one's round left it out", code == 6 and "left out" in out and "c.py" in out, out)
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


# The link also needs this one's own stamp to count: not one from a --base that came after a commit
# to the file which no review showed. A packet leaves such a file out now; older records may not.
u = fresh_repo("o-link-late")
put(u, "b.py", "X = 2\n")
start = sha(u)
review(u, "--base", start, "--only", "b.py")
put(u, "c.py", "C = 5\n")
commit(u)
late = sha(u)
put(u, "c.py", "C = 2\n")
review(u, "--base", start, "--only", "c.py")
commit(u)
put(u, "c.py", "C = 3\n")
review(u, mid="m2")
passed("an own stamp from a base early enough links", u)
path = u / ".agent" / "drainclamp-project.json"
data = json.loads(path.read_text(encoding="utf-8"))
data["review"]["rounds"][1].update(base=late, base_sha=late)
path.write_text(json.dumps(data), encoding="utf-8")
code, out = state(u)
check("an own stamp from a --base that is too late links nothing", code == 5 and "changed since review: c.py" in out, out)
# an earlier HEAD-only round of another milestone holds what that base does: judging either asks the other
blob = dc_review._git(u, "rev-parse", f"{late}:c.py").strip()
back = {**data["review"]["rounds"][2], "id": "R9", "head_only": True, "stamp": {"c.py": f"git:{blob}"}}
data["review"]["rounds"].insert(1, back)
path.write_text(json.dumps(data), encoding="utf-8")
code, out = state(u)
check("two milestones whose rounds point at each other end, with no pass",
      code in (5, 6) and "c.py" in out and "Traceback" not in out, out)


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
