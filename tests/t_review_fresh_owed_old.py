"""Gate 6 checks for dc_review.py: what a HEAD-only round, a round without a base and an old record still owe."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import shutil
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"
from review_fixtures import (  # noqa: E402
    check, commit, dc_review, fails, fresh_repo, git, green, put, review, rv, sha, side, state)
import dc_state  # noqa: E402
from old_repo import build  # noqa: E402
from owed_fixtures import FILL, ONE, TWO, branch, merge, seen, owed, fixed, noted, later  # noqa: E402


def old(name, version, case, first="main"):
    """A rebuilt old repo with the record that version really wrote, byte for byte (E is A's repo).
    Another `first` commit message gives other commit ids."""
    u = fresh_repo(name).with_name(name + "-rec")
    build(u, {"E": "A", "F": "C"}.get(case, case), first)
    (u / ".agent").mkdir()
    shutil.copyfile(os.path.join(os.path.dirname(os.path.abspath(__file__)), "old_records", f"{version}-{case}.json"),
                    u / ".agent" / "drainclamp-project.json")
    road = "| id | goal | files | status | deps |\n|---|---|---|---|---|\n| m1 | add the parser | a.py | pending | |"
    text = dc_state.template_text().replace(
        "<!-- DC:ROADMAP -->\n| id | goal | files | status |\n|---|---|---|---|\n",
        f"<!-- DC:ROADMAP -->\n{road}\n")
    (u / ".agent" / "drainclamp-state.md").write_text(text, encoding="utf-8")
    return u


# i: a first round that saw HEAD only held no commit
u = fresh_repo("o-head")
put(u, "a.py", FILL)
commit(u, "fill")
start = sha(u)
put(u, "a.py", ONE)
commit(u, "one")
put(u, "a.py", TWO)
review(u)
check("case i set-up: the first round saw HEAD only", side(u)["rounds"][-1].get("head_only"), side(u)["rounds"][-1])
commit(u, "two")
put(u, "c.py", "c = 1\n")
commit(u, "c")
review(u, "--base", start, "--only", "c.py")
got = seen(u)
check("case i set-up: round finished, committed line in the packet: False", got == (True, False), got)
code, out = state(u)
check("case i: then narrowed away from a real base, the pass is labelled and names the file",
      code == 0 and "uncommitted changes only" in out and "a.py" in out, out)


def old_record(u, paths=("a.py",)):
    """The last round as an older version wrote it: a.py stamped, no note of what it left out."""
    path = u / ".agent" / "drainclamp-project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    r = data["review"]["rounds"][-1]
    for key in ("left_out", "unbased", "owed", "record"):
        r.pop(key, None)
    r["stamp"].update(dc_review._stamps(u, list(paths)))
    path.write_text(json.dumps(data), encoding="utf-8")


# j: an old late base
u, fork = branch("o-old")
put(u, "a.py", TWO)
review(u, "--base", "HEAD")
code, out = state(u)
check("case j set-up: a current record that showed a.py says nothing of an old record",
      "can't be shown" not in out, out)
old_record(u)
check("case j set-up: an old record that stamped a.py",
      "a.py" in side(u)["rounds"][-1]["stamp"] and not noted(u), side(u)["rounds"][-1])
merge(u)
later(u)
got = seen(u)
check("case j set-up: round finished, committed line in the packet: False", got == (True, False), got)
code, out = state(u)
check("case j: an old late base, merged, then narrowed away: labelled, a.py named as not showable",
      code == 0 and "uncommitted changes only" in out and "can't be shown, old record: a.py" in out, out)

# m: a later round from the true start settles what it shows, and only that
u, fork = branch("o-settled")
put(u, "a.py", TWO)
put(u, "b.py", "b = 1\n")
review(u, "--base", "HEAD")
old_record(u, ("a.py", "b.py"))
check("case m set-up: an old record that stamped a.py and b.py",
      {"a.py", "b.py"} <= set(side(u)["rounds"][-1]["stamp"]) and not noted(u), side(u)["rounds"][-1])
merge(u)
commit(u, "after")
review(u, "--base", fork, "--only", "a.py")
code, out = state(u)
lost = out.partition("can't be shown, old record:")[2].partition(")")[0]
check("case m: a later round from the true start showed a.py: labelled, only b.py still not showable",
      code == 0 and "uncommitted changes only" in out and "b.py" in lost and "a.py" not in lost, out)

# k: written by a fix, never in the packet
u, fork = branch("o-unread")
c1 = sha(u)
put(u, "b.py", "b = 1\n")
commit(u, "b")
fixed(u, "R1", c1, TWO)
r = side(u)["rounds"][-1]
check("case k set-up: a.py stamped, not in the packet", "a.py" in r["stamp"] and "a.py" not in r["files"], r)
later(u)
owed("case k: written by a fix, never shown", u)

# l: an aborted round
u, fork = branch("o-abort")
green(u)
got = [rv(u, "packet", "--milestone", "m1", "--base", fork)]
got.append(rv(u, "abort", "--round", "R1", "--reason", "fixture"))
check("case l set-up: aborted", got[0][0] == 0 and side(u)["rounds"][-1].get("aborted"), got)
put(u, "a.py", TWO)
review(u, "--base", "HEAD")
owed("case l: an aborted round", u)

# r: REAL records written by old versions (tests/old_records), loaded unedited
def stays_labelled(name, u):
    code, out = state(u)
    check(name + " is labelled and names a.py",
          "uncommitted changes only" in out and "a.py" in out, out)


for version in ("1.21.4", "1.23.0"):
    stays_labelled(f"case r {version} B", old(f"r-{version}-B", version, "B"))
    for case in "AD":
        u = old(f"r-{version}-{case}", version, case)
        start = dc_review._git(u, "rev-parse", "main")
        code, out = state(u)
        check(f"case r {version} {case} on its branch is not a pass and names a.py and the --base",
              code != 0 and "REVIEW-PASS" not in out and "a.py" in out
              and "--base " + str(start).strip()[:12] in out, out)
        if case == "A":
            commit(u, "edit")
        review(u, "--base", "main")
        code, out = state(u)
        check(f"case r {version} {case}, then a round from the true start: a plain pass",
              code == 0 and "REVIEW-PASS" in out and "uncommitted changes only" not in out
              and "can't be shown" not in out, out)
    u = old(f"r-{version}-C", version, "C")
    code, out = state(u)
    check(f"case r {version} C is not a pass and names a.py",
          code != 0 and "REVIEW-PASS" not in out and "a.py" in out, out)
    u = old(f"r-{version}-Dm", version, "D")
    merge(u)
    stays_labelled(f"case r {version} D after a merge", u)

# s: a later narrow round from a late base never cleans an old record
for version in ("1.21.4", "1.23.0"):
    for case in "AB":
        u = old(f"s-{version}-{case}", version, case)
        commit(u, "two")
        merge(u)
        put(u, "c.py", "c = 1\n")
        review(u, "--base", sha(u), "--only", "c.py")
        code, out = state(u)
        check(f"case s {version} {case}, then a late-base round without a.py: no clean pass, a.py named",
              "a.py" in out and (code != 0 or "uncommitted changes only" in out), out)

# t: the control, an old round from main over every changed file stays clean
u = old("t-clean", "1.21.4", "E")
code, out = state(u)
check("case t: a 1.21.4 --base main record over all changed files is a plain pass before a merge",
      code == 0 and "REVIEW-PASS" in out and "uncommitted changes only" not in out
      and "can't be shown" not in out, out)

# u: the same clean record where its base commit does not exist: git cannot answer
u = old("u-gone", "1.21.4", "E", first="another first commit")
pin = side(u)["rounds"][-1]["base_sha"]
code, out = state(u)
start = dc_review._git(u, "rev-parse", "main").strip()
check("case u: an old record whose base commit is not in the repo is not a pass; a.py and --base named",
      dc_review._git(u, "cat-file", "-t", pin) is None and code != 0 and "REVIEW-PASS" not in out
      and "a.py" in out and "--base " + start[:12] in out, out)
review(u, "--base", "main")
code, out = state(u)
check("case u, then a round from main: passes with the soft label only",
      code == 0 and "REVIEW-PASS (an old record can't be checked)" in out
      and "uncommitted changes only" not in out and "may never have been shown" not in out, out)
u = old("u-gone-merged", "1.21.4", "E", first="another first commit")
start = dc_review._git(u, "rev-parse", "main").strip()
commit(u, "one")
merge(u)
code, out = state(u)
check("case u merged: not a pass, a new round is asked for",
      code != 0 and "REVIEW-PASS" not in out and "review again" in out, out)
review(u, "--base", start)
code, out = state(u)
check("case u merged, then a round from the start: passes with the soft label only",
      code == 0 and "REVIEW-PASS (an old record can't be checked)" in out
      and "uncommitted changes only" not in out, out)
# w: F's base is late (b.py changed after it); C is rightly based and narrowed to b.py
for case in "FC":
    u = old(f"w-{case}", "1.21.4", case)
    code, out = state(u)
    check(f"case w {case} on its branch is not a pass and names a.py",
          code != 0 and "REVIEW-PASS" not in out and "a.py" in out, out)
    start = dc_review._git(u, "rev-parse", "main").strip()
    merge(u)
    code, out = state(u)
    if case == "C":  # its own base is right, so a.py is still seen as left out until a round shows it
        check("case w C merged: not a pass, names a.py",
              code != 0 and "REVIEW-PASS" not in out and "a.py" in out, out)
        review(u, "--base", start)
        code, out = state(u)
    check(f"case w {case} merged{', then a round from the start' if case == 'C' else ''}: labelled, b.py and the sentence",
          code == 0 and "can't be shown, old record: b.py" in out
          and "old record: files changed before its base were not recorded and may never have been shown" in out, out)

# x: F's base is after the fork, HEAD still on its branch; a round from the fork shows only a.py
u = old("x-F", "1.21.4", "F")
review(u, "--base", "main", "--only", "a.py")
code, out = state(u)
check("case x F on its branch, then a round for a.py only: labelled, b.py and the sentence",
      code == 0 and "can't be shown, old record: b.py" in out
      and "old record: files changed before its base were not recorded and may never have been shown" in out, out)
review(u, "--base", "main")
code, out = state(u)
check("case x F, then a round for all files: passes without a label",
      code == 0 and "REVIEW-PASS" in out and "uncommitted changes only" not in out
      and "old record" not in out, out)

# v: the fork moved past an old late base: merged, then a new branch
for version, case in (("1.21.4", "D"), ("1.23.0", "D"), ("1.21.4", "E")):
    u = old(f"v-{version}-{case}", version, case)
    merge(u)
    git(u, "checkout", "-q", "-b", "next")
    put(u, "z.py", "z = 1\n")
    commit(u, "z")
    review(u, "--base", "main", "--only", "z.py")
    code, out = state(u)
    check(f"case v {version} {case}, merged, new branch, z.py only: labelled, a.py named",
          "uncommitted changes only" in out and "can't be shown, old record: a.py" in out, out)


# y: a repository without a commit: an old record's packet showed every file, but only git can prove that
def unborn(name):
    u = fresh_repo(name)
    os.replace(u / ".git", u.parent / f"{name}-had-commits")
    git(u, "init", "-q", "-b", "main")
    review(u)
    old_record(u, ("a.py", "b.py", "c.py"))
    return u


def clean(out):
    return "REVIEW-PASS" in out and "uncommitted changes only" not in out and "old record" not in out


def unproven(u):
    """The files the old record cannot answer for: `check` may refuse for another reason first."""
    return dc_review._unshowable(u, side(u), "m1")[0]


u = unborn("y-none")
code, out = state(u)
check("case y no commit was ever made: an old record passes without a label", code == 0 and clean(out), out)

u = unborn("y-broken")
(u / ".git" / "refs" / "heads" / "main").write_text("1" * 40 + "\n", encoding="utf-8")
code, out = state(u)
check("case y git cannot say whether there are commits: no clean pass", not clean(out), out)
check("case y git cannot say whether there are commits: the record stays unproven", "b.py" in unproven(u), unproven(u))

u = unborn("y-lost")
commit(u, "start")
(u / ".git" / "refs" / "heads" / "main").unlink()
check("case y lost ref set-up: git lists no commit", dc_review._git(u, "rev-list", "--all") == "")
code, out = state(u)
check("case y a commit is stored but its ref is lost: no clean pass", not clean(out), out)

u = unborn("y-orphan")
commit(u, "start")
git(u, "checkout", "-q", "--orphan", "other")
code, out = state(u)
check("case y a new branch without a commit, commits on main: no clean pass", not clean(out), out)

u = fresh_repo("y-again")
put(u, "a.py", TWO)
review(u)
old_record(u, ("a.py", "b.py", "c.py"))
os.replace(u / ".git", u.parent / "y-again-had-commits")
git(u, "init", "-q", "-b", "main")
code, out = state(u)
check("case y the record's base is a commit, the repository was started again: no clean pass", not clean(out), out)
check("case y the record's base is a commit, the repository was started again: the record stays unproven",
      "b.py" in unproven(u), unproven(u))


# z: a first round before any commit, then a debt from git's empty tree: the advised --base pays it
EMPTY = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
for name, main, spelt in (("z-main", "main", EMPTY[:12]), ("z-nomain", "trunk", EMPTY)):
    u = fresh_repo(name)
    git(u, "update-ref", "-d", "HEAD")
    git(u, "rm", "-q", "-r", "--cached", ".")
    (u / "b.py").unlink(missing_ok=True)
    git(u, "symbolic-ref", "HEAD", "refs/heads/" + main)
    review(u)
    commit(u, "a")
    put(u, "b.py", "b = 1\n")
    commit(u, "b")
    put(u, "a.py", (u / "a.py").read_text(encoding="utf-8") + "z = 1\n")
    review(u, "--base", "HEAD", "--only", "a.py")
    commit(u, "a again")
    r = side(u)["rounds"][-1]
    check(f"case {name} set-up: b.py is owed from the empty tree", r.get("owed") == {"b.py": EMPTY}, r)
    review(u, "--base", spelt)
    r = side(u)["rounds"][-1]
    check(f"case {name}: the round pins the whole empty tree", r.get("base_sha") == EMPTY and not r.get("owed"), r)
    code, out = state(u)
    check(f"case {name}: and the debt is paid", code == 0 and "REVIEW-PASS" in out, out)

# z0: a first round before any commit with git's empty tree as --base shows every file: a plain pass
u = fresh_repo("z0")
git(u, "update-ref", "-d", "HEAD")
git(u, "rm", "-q", "-r", "--cached", ".")
review(u, "--base", EMPTY)
code, out = state(u)
check("case z0: a pass from the empty tree before any commit has no head-only label",
      code == 0 and "REVIEW-PASS" in out and "uncommitted changes only" not in out, out)


print(f"\n{len(fails)} failed" + (": " + "; ".join(fails) if fails else ""))
sys.exit(1 if fails else 0)
