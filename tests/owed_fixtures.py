"""Helpers of t_review_fresh_owed.py and t_review_fresh_owed_old.py: a branch, a merge, a late base, a fixed round."""
from review_fixtures import (  # noqa: E402
    check, commit, finding, fresh_repo, git, green, put, review, rv, sha, side, state)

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


def later(u):
    """Commit, then a late round that does not hold a.py."""
    commit(u, "after")
    c2 = sha(u)
    put(u, "c.py", "c = 1\n")
    commit(u, "c")
    review(u, "--base", c2, "--only", "c.py")
