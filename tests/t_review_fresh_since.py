"""Gate 6 checks for dc_review.py: what the packet shows of committed work, and what it never stamps."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import re
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, check, commit, dc_review, fails, fresh_repo, git, make_repo, passed, put, ready, review,
    rv, sha, side, state)


def packet_of(root):
    return (root / ".agent" / "review" / side(root)["rounds"][-1]["id"] / "packet.md").read_text(encoding="utf-8")


# on main there is no fork point: earlier rounds' pins show what was committed since
def left(root, name="a.py"):
    last = side(root)["rounds"][-1]
    return name in last["left_out"] and last["coverage"] == "partial" and name not in (last["stamp"] or {})


def added(root, line):
    """The packet marks `line` as added, not merely as context beside another edit."""
    return any(x.startswith("+") and x.endswith("| " + line) for x in packet_of(root).splitlines())


def rounded(name):
    """On main: one finished round holding an edit to c.py."""
    def build(root):
        put(root, "c.py", "C = 2\n")
        review(root)
    return ready("rounded", name, build, start=fresh_repo)


u = rounded("m-both")
put(u, "a.py", A_PY + "# one\n")
commit(u)
put(u, "a.py", A_PY + "# one\n# two\n")
review(u)
check("on main a commit shows beside an uncommitted edit",
      added(u, "# one") and added(u, "# two"), packet_of(u))
u = rounded("m-committed")
put(u, "a.py", A_PY + "# one\n")
commit(u)
review(u, "--only", "a.py")
check("on main an only-committed file is shown", added(u, "# one"), packet_of(u))
u = rounded("m-two")
put(u, "a.py", A_PY + "# one\n")
commit(u)
put(u, "c.py", "C = 3\n")
review(u, "--only", "c.py")
put(u, "a.py", A_PY + "# one\n# two\n")
commit(u)
review(u, "--only", "a.py")
rounds = side(u)["rounds"]
check("the oldest unreviewed commit shows, not only the last pin's", added(u, "# one")
      and len(rounds) == 3 and rounds[1]["base_sha"] != rounds[0]["base_sha"]
      and f"unreviewed commits: from {side(u)['rounds'][0]['base_sha'][:12]}" in packet_of(u), packet_of(u))
u = rounded("m-uncommitted")
put(u, "a.py", A_PY + "# one\n")
review(u, "--only", "a.py")
check("an uncommitted-only edit on main keeps its normal packet",
      "| # one" in packet_of(u) and "unreviewed commits" not in packet_of(u) and not left(u), packet_of(u))

def said(root):
    """The packet's line on why files are left out."""
    return next((x for x in packet_of(root).splitlines() if x.startswith("NO BASE:")), "")


def not_passed(name, root, done):
    code, out = state(root)
    check(name, "REVIEW-PASS" not in done and code != 0 and "REVIEW-PASS" not in out
          and "no usable base" in out and "a.py" in out, done + out)


def repinned(root, pin, at=0):
    path = root / ".agent" / "drainclamp-project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["review"]["rounds"][at]["base_sha"] = pin
    path.write_text(json.dumps(data), encoding="utf-8")


# a pin that cannot be used: every file HEAD holds is left out, also one with only an uncommitted edit
for label in ("gone", "not an ancestor"):
    u = rounded("m-pin-" + label[0])
    start = sha(u)
    pin = "1" * 40 if label == "gone" else dc_review._git(u, "commit-tree", "-m", "side", "-p", start,
                                                          "HEAD^{tree}").strip()
    put(u, "a.py", A_PY + "# one\n")
    commit(u)
    repinned(u, pin)
    put(u, "a.py", A_PY + "# one\n# two\n")
    put(u, "b.py", "X = 2\n")
    code, done = review(u)
    line = said(u)
    check(f"a pin that is {label} leaves the file out", left(u) and left(u, "b.py"), packet_of(u))
    want = ("which is gone", "git log --oneline") if label == "gone" else ("no ancestor of HEAD",)
    hint = re.search(r"--base ([0-9a-f]{12})", line)
    check(f"the packet says why ({label}) and which --base", all(w in line for w in want)
          and "R1" in line and "--base" in line and (label == "gone" or bool(hint) and start.startswith(hint[1])),
          line)
    not_passed(f"no pass while a {label} pin leaves files out", u, done)
    review(u, "--base", hint[1] if hint else start)
    check(f"the --base round takes the uncommitted-only file too ({label})",
          "### FILE b.py" in packet_of(u) and added(u, "# one"), packet_of(u))
    passed(f"a --base round then passes ({label})", u)
    if label == "gone":  # the --base round's own pin, the same as an older round's, is not answered
        record = u / ".agent" / "drainclamp-project.json"
        kept = record.read_bytes()
        repinned(u, pin, -1)
        code, out = state(u)
        check("a pin lost after the --base round is not a pass", code != 0 and "REVIEW-PASS" not in out, out)
        record.write_bytes(kept)
    put(u, "c.py", "C = 3\n")
    review(u)
    check(f"after it a plain round is normal again ({label})", not said(u) and added(u, "C = 3"), packet_of(u))

# a main with no merge base: what was committed cannot be told, from the first round on
u = fresh_repo("m-unrelated")
git(u, "checkout", "-q", "--orphan", "other")
commit(u)
start = sha(u)
put(u, "a.py", A_PY + "# one\n")
commit(u)
put(u, "a.py", A_PY + "# one\n# two\n")
code, done = review(u)
line = said(u)
check("with no merge base a committed file is not stamped", left(u), packet_of(u))
check("the packet says why (no merge base) and which --base",
      "no merge base" in line and "--base <commit>" in line and "git log --oneline" in line, line)
not_passed("no pass while no merge base leaves files out", u, done)
review(u, "--base", start)
passed("a --base round then passes with no merge base", u)

# pinned before the first commit: the empty tree is the oldest pin
u = make_repo("m-tree")
git(u, "checkout", "-q", "-B", "main")
git(u, "update-ref", "-d", "HEAD")
rv(u, "config", "--mode", "milestone")
put(u, "c.py", "C = 2\n")
review(u, "--only", "c.py")
commit(u)
put(u, "c.py", "C = 3\n")
review(u, "--only", "c.py")
put(u, "a.py", A_PY + "# one\n")
commit(u)
review(u, "--only", "a.py")
tree = side(u)["rounds"][0]["base_sha"]
check("the empty-tree pin counts as the oldest",
      (dc_review._git(u, "cat-file", "-t", tree) or "").strip() == "tree" and added(u, A_PY.splitlines()[0])
      and f"unreviewed commits: from {tree[:12]}" in packet_of(u), packet_of(u))

# no main branch at all: a clean tree has nothing to review without --base
u = fresh_repo("m-nomain")
git(u, "branch", "-M", "trunk")
start = sha(u)
put(u, "a.py", A_PY + "# one\n")
commit(u)
code, out = review(u, packet_exit=6)
check("with no main and a clean tree a plain round is not run", code != 0 and "no changed files" in out, out)
check("an empty packet says ignored files are not looked at", "Files git ignores are never looked at" in out, out)
review(u, "--base", start)
passed("with no main a --base round passes", u)
# --base names where committed work starts: uncommitted and untracked files still belong
put(u, "a.py", A_PY + "# one\n# two\n")
put(u, "n.py", "N = 1\n")
code, out = review(u, "--base", "HEAD")
check("a --base round takes the uncommitted and untracked files",
      code == 0 and added(u, "# two") and added(u, "N = 1"), out)
# and so does a skip
with (u / ".git" / "info" / "exclude").open("a", encoding="utf-8") as f:
    f.write("ignored.py\n")
put(u, "ignored.py", "I = 1\n")
code, out = rv(u, "skip", "--milestone", "m1", "--reason", "later", "--base", "HEAD")
got = side(u)["rounds"][-1]
check("a skip with --base stamps the uncommitted and untracked files, not the ignored one",
      code == 0 and got["verdict"] == "SKIPPED" and {"a.py", "n.py"} <= set(got["stamp"])
      and "ignored.py" not in got["stamp"] and got["changed"] == len(got["files"]), out)


# a skip is no review: with --base it answers for nothing an earlier round could not tell
u = rounded("s-skip")
start = sha(u)
put(u, "a.py", A_PY + "# one\n")
commit(u)
repinned(u, "1" * 40)
put(u, "a.py", A_PY + "# one\n# two\n")
review(u)
code, done = rv(u, "skip", "--milestone", "m1", "--reason", "later", "--base", start)
check("the skip with --base is recorded", code == 0 and side(u)["rounds"][-1]["verdict"] == "SKIPPED", done)
code, done = review(u)
code, out = state(u)
check("after a skip with --base a lost pin still gives no pass",
      code != 0 and "REVIEW-PASS" not in out and left(u), done + out)

# nor does it lift the no-merge-base verdict: only a real --base round does
u = fresh_repo("s-orphan")
git(u, "checkout", "-q", "--orphan", "other")
commit(u)
start = sha(u)
put(u, "a.py", A_PY + "# one\n")
commit(u)
put(u, "n.py", "N = 1\n")  # new, so the plain round shows it whole
review(u)
scode, sout = rv(u, "skip", "--milestone", "m1", "--reason", "later", "--base", start)
last = side(u)["rounds"][-1]
code, out = state(u)
check("a skip with --base does not lift the no-merge-base verdict",
      scode == 0 and last["verdict"] == "SKIPPED" and last["milestone"] == "m1"
      and code != 0 and "REVIEW-SKIPPED" not in out and "merge base" in out, sout + out)
review(u)
code, out = state(u)
check("after a skip with --base no merge base still gives no pass",
      code != 0 and "REVIEW-PASS" not in out and "merge base" in out, out)
review(u, "--base", start)
passed("and a real --base round lifts it", u)

# with no merge base, a --base round answers only for what it showed
u = fresh_repo("s-only")
git(u, "checkout", "-q", "--orphan", "other")
commit(u)
start = sha(u)
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
commit(u)
review(u, "--base", start, "--only", "c.py")
put(u, "a.py", A_PY + "# one\n# two\n")
code, done = review(u)
code, out = state(u)
check("a --base round narrowed away from a file does not answer for it",
      code != 0 and "REVIEW-PASS" not in out and left(u), done + out)

# a first round without --base on main sees HEAD only, and every printed pass says so
LIMIT = "REVIEW-PASS (uncommitted changes only; earlier commits were not shown, give --base to include them)"
u = fresh_repo("h-main")
start = sha(u)
put(u, "a.py", A_PY + "# one\n")
commit(u)
put(u, "c.py", "C = 2\n")
code, done = review(u)
code, out = state(u)
shown = rv(u, "status", "--milestone", "m1")[1]
check("finish, check and status put the limit on the pass line",
      code == 0 and all(LIMIT in x for x in (done, out, shown)), done + out + shown)
check("the packet says it too", "commits made before this round are not shown" in packet_of(u), packet_of(u))
def labelled():
    return dc_review.pass_label(u, side(u), "m1", "REVIEW-PASS")


review(u)
check("a later plain round keeps the limit", LIMIT in state(u)[1], state(u)[1])
scode, sout = rv(u, "skip", "--milestone", "m1", "--reason", "later", "--base", start)
last = side(u)["rounds"][-1]
check("a skip with --base never removes it",
      scode == 0 and last["verdict"] == "SKIPPED" and last["milestone"] == "m1" and labelled() == LIMIT,
      sout + labelled())
review(u, "--base", start)
code, out = state(u)
check("a --base round that covers the files removes it", code == 0 and "REVIEW-PASS" in out and LIMIT not in out, out)
# the limit goes only for a base from before the commit the first round saw
u = fresh_repo("h-pin")
start = sha(u)
put(u, "a.py", A_PY + "# one\n")
commit(u)  # no round ever shows this
put(u, "c.py", "C = 2\n")
review(u)
pin = sha(u)  # the commit the first round saw
put(u, "c.py", "C = 3\n")
commit(u)  # --base shows commits only: without one no second round is made
review(u, "--base", pin)
check("a base equal to that commit keeps the limit", len(side(u)["rounds"]) == 2 and labelled() == LIMIT, labelled())
put(u, "c.py", "C = 4\n")
review(u, "--base", "HEAD", "--only", "c.py")
check("so does --base HEAD --only", len(side(u)["rounds"]) == 3 and labelled() == LIMIT, labelled())
review(u, "--base", start)
check("an earlier commit as base removes it", labelled() == "REVIEW-PASS", labelled())
u = fresh_repo("h-nar")
start = sha(u)
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
commit(u)
put(u, "b.py", "X = 2\n")
review(u)
review(u, "--base", start, "--only", "a.py;b.py")
put(u, "c.py", "C = 3\n")
review(u, "--base", "HEAD", "--only", "c.py")
rounds = side(u)["rounds"]
check("a late base never answers for what the early one was narrowed away from",
      len(rounds) == 3 and all(r.get("finished") for r in rounds) and labelled() == LIMIT, (len(rounds), labelled()))

for label, branch, args in (("on a branch with a fork point", "topic", ()), ("with --base", "", ("--base", "HEAD"))):
    u = fresh_repo("h-" + label[:2] + label[-2:])
    if branch:
        git(u, "checkout", "-q", "-b", branch)
        put(u, "a.py", A_PY + "# one\n")
        commit(u)
    if branch:
        put(u, "c.py", "C = 2\n")
        args = ("--only", "a.py;c.py")
    else:
        begin = sha(u)
        put(u, "c.py", "C = 2\n")
        commit(u)
        args = ("--base", begin)
    code, done = review(u, *args)
    code, out = state(u)
    shown = rv(u, "status", "--milestone", "m1")[1]
    check(f"no limit {label}", code == 0 and "REVIEW-PASS" in done
          and not any("earlier commits were not shown" in x for x in (done, out, shown))
          and "are not shown" not in packet_of(u), done + out + shown)


u = fresh_repo("m-ignored")
with (u / ".git" / "info" / "exclude").open("a", encoding="utf-8") as f:
    f.write("ig.py\n")
put(u, "ig.py", "I = 1\n")
code, out = review(u, "--only", "ig.py")
check("a named file git ignores is said to be one",
      "ignored by git: ig.py. Files git ignores are never looked at" in out and "REVIEW-PASS" not in out, out)

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
