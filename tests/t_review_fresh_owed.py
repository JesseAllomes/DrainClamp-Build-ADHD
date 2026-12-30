"""Gate 6 checks for dc_review.py: a file a round left out stays owed until a packet shows it."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"
from review_fixtures import (  # noqa: E402
    check, commit, dc_review, fails, finding, fresh_repo, git, green, put, review, rv, sha, side, state)

FILL = "".join(f"x{i} = {i}\n" for i in range(900))
ONE = "one = 1\n" + FILL
TWO = ONE + "two = 2\n"


def branch(name):
    """(repo on `work` with a.py's change committed, the fork point)"""
    u = fresh_repo(name)
    put(u, "a.py", FILL)
    commit(u, "fill")
    fork = sha(u)
    git(u, "checkout", "-q", "-b", "work")
    put(u, "a.py", ONE)
    commit(u, "one")
    return u, fork


def merge(u):
    git(u, "branch", "-f", "main", "HEAD")


def seen(u):
    """(last round finished, its packet holds the committed line)"""
    r = side(u)["rounds"][-1]
    text = (u / ".agent" / "review" / r["id"] / "packet.md").read_text(encoding="utf-8")
    return bool(r.get("finished")), "one = 1" in text


def owed(name, u, base="", holds=False):
    """Not a pass, and the file is named; with `base`, so is the --base that shows it."""
    got = seen(u)
    check(name + " set-up: round finished, committed line in the packet: " + str(holds), got == (True, holds), got)
    code, out = state(u)
    check(name + " is not a pass and names the file" + (" and --base" if base else ""),
          code != 0 and "REVIEW-PASS" not in out and "a.py" in out and (not base or "--base " + base[:12] in out), out)


def passes(name, u, holds):
    got = seen(u)
    check(name + " set-up: round finished, committed line in the packet: " + str(holds), got == (True, holds), got)
    code, out = state(u)
    check(name + " passes without a label",
          code == 0 and "REVIEW-PASS" in out and "uncommitted changes only" not in out, out)


def left_out(name):
    """a.py committed and edited, `--base HEAD` on the branch leaves it out, then merged."""
    u, fork = branch(name)
    put(u, "a.py", TWO)
    review(u, "--base", "HEAD")
    owed(name + " on the branch", u)
    merge(u)
    return u, fork


# 1: the same round again after the merge
u, fork = left_out("o-same")
review(u, "--base", "HEAD")
owed("case 1: merged, same late base", u, fork)
# 6: the debt paid from the needed base
review(u, "--base", fork)
passes("case 6: then shown from the needed base", u, True)

# 2: a plain second round
u, fork = left_out("o-plain")
review(u)
owed("case 2: merged, plain round", u, fork)

# 3: narrowed away, then another milestone's late base
u, fork = branch("o-narrow")
c1 = sha(u)
put(u, "b.py", "b = 1\n")
commit(u, "b")
review(u, "--base", c1)
merge(u)
put(u, "a.py", TWO)
review(u, "--base", c1, mid="m2")
owed("case 3: narrowed, merged, m2 from a late base", u, fork)

# 4: a checked fix writes the narrowed file
u, fork = branch("o-fix")
c1 = sha(u)
put(u, "b.py", "b = 1\n")
commit(u, "b")
green(u)
steps = [rv(u, "packet", "--milestone", "m1", "--base", c1)]
for role in ("critic-a", "refuter"):
    steps.append(rv(u, "run", "--round", "R1", "--role", role, "--model", "sonnet"))
steps.append(rv(u, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-",
                stdin=finding("b is wrong", "b = 1", line=1, file="b.py")))
fid = side(u)["findings"][0]["id"]
steps.append(rv(u, "adjudicate", "--round", "R1", "--file", "-",
                stdin='{"id": "%s", "verdict": "CONFIRMED", "note": "fixture"}' % fid))
steps.append(rv(u, "decide", "--set", fid + "=fix"))
steps.append(rv(u, "ticket", "--round", "R1", "--id", fid, "--allow", "a.py;b.py", "--file", "-",
                stdin=f"TICKET {fid}\n"))
put(u, "a.py", TWO)
put(u, "b.py", "b = 2\n")
steps.append(rv(u, "scope", "--round", "R1"))
green(u)
steps.append(rv(u, "resolve", "--id", fid, "--fixed", "--note", "fixture"))
steps.append(rv(u, "finish", "--round", "R1"))
check("case 4 set-up: every step ran", all(c == 0 for c, _ in steps[:-1]), [s for s in steps if s[0]])
owed("case 4: a checked fix writes a narrowed file", u)
merge(u)
owed("case 4: merged", u, fork)

# 7: the user's skip stands, and a later round from a late base does not turn it into a pass
u, fork = left_out("o-skip")
c, out = rv(u, "skip", "--milestone", "m1", "--reason", "fixture")
code, now = state(u)
check("case 7: a skip after a file was left out reads as skipped", c == 0 and code == 0 and "REVIEW-SKIPPED" in now, (out, now))
put(u, "a.py", TWO + "three = 3\n")
review(u, "--base", "HEAD")
owed("case 7: then a round from a late base", u, fork)

# 5: nothing owed
u, fork = branch("o-clean")
review(u, "--base", fork)
passes("case 5: shown on the branch", u, True)
put(u, "b.py", "b = 1\n")
commit(u, "b")
review(u, "--base", fork, "--only", "b.py")
passes("case 5: a narrowed round after it was shown", u, False)
merge(u)
passes("case 5: merged", u, False)
put(u, "b.py", "b = 2\n")
review(u, "--base", "HEAD")
passes("case 5: a later small round in main", u, False)

def fixed(u, rid, base, after):
    """A round whose checked fix writes a.py (to `after`) and b.py."""
    green(u)
    steps = [rv(u, "packet", "--milestone", "m1", "--base", base)]
    for role in ("critic-a", "refuter"):
        steps.append(rv(u, "run", "--round", rid, "--role", role, "--model", "sonnet"))
    steps.append(rv(u, "ingest", "--round", rid, "--role", "critic-a", "--file", "-",
                    stdin=finding("b is wrong", "b = 1", line=1, file="b.py")))
    fid = side(u)["findings"][-1]["id"]
    steps.append(rv(u, "adjudicate", "--round", rid, "--file", "-",
                    stdin='{"id": "%s", "verdict": "CONFIRMED", "note": "fixture"}' % fid))
    steps.append(rv(u, "decide", "--set", fid + "=fix"))
    steps.append(rv(u, "ticket", "--round", rid, "--id", fid, "--allow", "a.py;b.py", "--file", "-",
                    stdin=f"TICKET {fid}\n"))
    put(u, "a.py", after)
    put(u, "b.py", "b = 2\n")
    steps.append(rv(u, "scope", "--round", rid))
    green(u)
    steps.append(rv(u, "resolve", "--id", fid, "--fixed", "--note", "fixture"))
    steps.append(rv(u, "finish", "--round", rid))
    check(rid + " " + u.name + " set-up: every step ran", all(c == 0 for c, _ in steps[:-1]),
          [s for s in steps if s[0]])


def noted(u):
    return "a.py" in (side(u)["rounds"][-1].get("owed") or {})


THREE = TWO + "three = 3\n"

# a: a labelled pass names the owed file; the same debt without a label is no pass
u = fresh_repo("o-label")
put(u, "a.py", FILL)
commit(u, "fill")
start = sha(u)
put(u, "a.py", ONE)
commit(u, "one")  # before any round: a commit after the labelled one would leave it stale
put(u, "a.py", TWO)
put(u, "c.py", "c = 1\n")
review(u)  # sees HEAD only: the label
review(u, "--base", start, "--only", "c.py")  # from before the commit, narrowed away from a.py
code, out = state(u)
check("case a set-up: the late round noted the debt", noted(u), side(u)["rounds"][-1])
check("case a: a labelled pass stands and names the file",
      code == 0 and "REVIEW-PASS" in out and "uncommitted changes only" in out and "still owed: a.py" in out, out)
u, fork = left_out("o-nolabel")
check("case a set-up: debt noted without a label", noted(u), side(u)["rounds"][-1])
owed("case a: the same debt without a label", u)

# b: a packet from the needed base before the owing round
u, fork = branch("o-before")
put(u, "a.py", TWO)
review(u, "--base", fork)
review(u, "--base", "HEAD")
check("case b set-up: the late round noted the debt", noted(u), side(u)["rounds"][-1])
passes("case b: shown by an earlier packet", u, False)
put(u, "a.py", THREE)
review(u, "--base", "HEAD")
owed("case b: then the bytes changed", u)

# c: another milestone's packet
u, fork = left_out("o-other")
review(u, "--base", fork, mid="m2")
passes("case c: m2 from the needed base", u, True)
u, fork = left_out("o-other-late")
review(u, "--base", "HEAD", mid="m2")
owed("case c: m2 from a late base", u, fork)

# d: a fix's stamp. Never shown that way is case 4; shown by the same round:
u, fork = branch("o-own-fix")
put(u, "b.py", "b = 1\n")
commit(u, "b")
fixed(u, "R1", fork, TWO)
check("case d set-up: same round showed a.py", "a.py" in side(u)["rounds"][-1]["files"], side(u)["rounds"][-1])
passes("case d: shown and fixed by one round", u, True)


def earlier(name, between):
    """R1 shows a.py from the needed base, R2 leaves it out and its fix writes it."""
    u, fork = branch(name)
    put(u, "a.py", TWO)
    review(u, "--base", fork)
    put(u, "b.py", "b = 1\n")
    git(u, "add", "b.py")
    git(u, "commit", "-qm", "b")
    if between:
        put(u, "a.py", between)
    fixed(u, "R2", sha(u), THREE)
    check(name + " set-up: R2 noted the debt", noted(u), side(u)["rounds"][-1])
    return u, fork


u, fork = earlier("o-carry", "")
# A fix never stamps a file its own packet left out, so an earlier round's word ends here.
owed("case d: shown earlier, then written by the fix of a round that left it out", u)
review(u, "--base", fork)
passes("case d: and a packet from the needed base shows it again", u, True)
u, fork = earlier("o-gap", TWO + "gap = 1\n")
owed("case d: changed between the showing round and the fix", u)

# e: put back to the base content when the round is cut
u, fork = branch("o-back")
put(u, "b.py", "b = 1\n")
commit(u, "b")
c1 = sha(u)
put(u, "a.py", FILL)
review(u, "--base", c1)
check("case e set-up: a.py was not in the packet", "a.py" not in side(u)["rounds"][-1]["files"]
      or "a.py" in side(u)["rounds"][-1]["left_out"], side(u)["rounds"][-1])
check("case e: put back, no debt noted", not noted(u), side(u)["rounds"][-1])
put(u, "a.py", ONE)
code, out = state(u)
check("case e: committed content restored without a round is no clean pass",
      not (code == 0 and "REVIEW-PASS" in out and "uncommitted changes only" not in out), out)

# f: shown whole, narrowed away, then edited and the edit shown: the first packet still counts
u, fork = branch("o-kept")
review(u, "--base", fork)
c1 = sha(u)
put(u, "b.py", "b = 1\n")
commit(u, "b")
review(u, "--base", c1)
put(u, "a.py", TWO)
review(u, "--base", "HEAD")
passes("case f: shown whole, narrowed away, then edited", u, False)


def later(u):
    """Commit, then a late round that does not hold a.py."""
    commit(u, "after")
    c2 = sha(u)
    put(u, "c.py", "c = 1\n")
    commit(u, "c")
    review(u, "--base", c2, "--only", "c.py")


def resolved(name, reopen):
    """R1 shows a.py from the needed base and its checked fix writes it."""
    u, fork = branch(name)
    put(u, "b.py", "b = 1\n")
    commit(u, "b")
    fixed(u, "R1", fork, TWO)
    if reopen:
        fid = side(u)["findings"][-1]["id"]
        got = [rv(u, "resolve", "--id", fid, "--reopen", "--note", "fixture"),
               rv(u, "decide", "--set", fid + "=waive:fixture")]
        check(name + " set-up: reopened, then waived, so only a debt can block",
              all(c == 0 for c, _ in got) and side(u)["findings"][-1]["status"] == "waived", got)
    later(u)
    return u, fork


u, fork = resolved("o-resolved", False)
passes("case g: fixed and resolved by the showing round, then narrowed away", u, False)
u, fork = resolved("o-reopened", True)
owed("case g: the showing round's ticket was reopened", u, fork)

# h: a skip holds no packet
u, fork = branch("o-skipped")
got = rv(u, "skip", "--milestone", "m1", "--base", fork, "--reason", "fixture")
check("case h set-up: skipped", got[0] == 0, got)
put(u, "a.py", TWO)
review(u, "--base", "HEAD")
owed("case h: a skip, then a late base on the branch", u)
merge(u)
review(u, "--base", "HEAD")
owed("case h: merged, same late base again", u, fork)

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
    for key in ("left_out", "unbased", "owed"):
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

print(f"\n{len(fails)} failed" + (": " + "; ".join(fails) if fails else ""))
sys.exit(1 if fails else 0)
