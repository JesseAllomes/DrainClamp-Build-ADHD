"""Gate 6 checks for dc_review.py: scope run again, and what a re-check's verdict covers."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import hashlib
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, FIX, check, fails, finding, fixing_repo, green, rv, side)
import dc_project  # noqa: E402
import dc_review  # noqa: E402


# -- resolve's own write is no breach: scope can be run again after it ----------------------------
def passed_scope(name, *batch):
    """R1 with every finding ticketed, the fix applied to a.py and a passing scope check."""
    root = fixing_repo(name, *batch)
    for f in side(root)["findings"]:
        rv(root, "ticket", "--round", "R1", "--id", f["id"], "--allow", "a.py", "--file", "-", stdin="TICKET\n")
    put(root, FIX)
    rv(root, "scope", "--round", "R1")
    return root


def put(root, text):
    """a.py as exactly these bytes: write_text would turn LF into CRLF on Windows."""
    (root / "a.py").write_bytes(text.encode("utf-8"))


def hand(root, change):
    path = root / ".agent" / "drainclamp-project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data["review"])
    path.write_text(json.dumps(data), encoding="utf-8")


def rescope(name, root, passes, rid="R1"):
    rc, out = rv(root, "scope", "--round", rid)
    check(name, (rc == 0 and "scope ok" in out) if passes else (rc == 4 and ".agent/" in out), out)


ONE = finding("loop stops one item early", "for i in range(len(items) - 1):")
TWO = finding("sum ignores its list", "total += items[i]", line=4)

s1 = passed_scope("rescope-one", ONE)
check("the fixture's old bug is LF bytes, so putting it back is byte-identical",
      side(s1)["rounds"][0]["packet_stamp"]["a.py"] == hashlib.sha256(A_PY.encode("utf-8")).hexdigest()[:16],
      side(s1)["rounds"][0]["packet_stamp"])
before = side(s1)["rounds"][0]["fix"]
rv(s1, "resolve", "--id", "r1", "--fixed")
after = side(s1)["rounds"][0]["fix"]
check("resolve re-pins the guard and keeps what it judged: the scope evidence stays as it was",
      {k: v for k, v in after.items() if k not in ("guard", "judged")} == {k: v for k, v in before.items() if k != "guard"}
      and after.get("judged") == before["checked_hashes"] != {}, (before, after))
for how, text in (("the old bug put back", A_PY), ("one more edit", FIX + "# late\n")):
    put(s1, text)
    rc, out = rv(s1, "scope", "--round", "R1")
    check(f"{how} after the re-check is a breach", rc == 4 and "a.py (changed after the re-check)" in out, out)
    rc, out = rv(s1, "finish", "--round", "R1")
    check(f"{how}: the round can't finish", rc != 0 and "REVIEW-PASS" not in out, out)
put(s1, FIX)
rescope("scope is ok again after resolve --fixed", s1, True)
rc, out = rv(s1, "finish", "--round", "R1")
check("and the round finishes", rc == 0 and "REVIEW-PASS" in out, out)

s2 = passed_scope("rescope-batch", ONE, TWO)
rv(s2, "resolve", "--round", "R1", "--file", "-",
   stdin="\n".join([json.dumps({"id": "r1", "verdict": "RESOLVED", "note": "ok"}),
                    json.dumps({"id": "r2", "verdict": "NOT-RESOLVED", "note": "still skips"})]))
rescope("scope is ok again after a batch re-check that reopened one", s2, True)

s3 = passed_scope("rescope-old-pin", ONE)


def _old_pin(data):
    fx = data["review"]["rounds"][0]["fix"]
    del fx["records"], fx["records_at"]
    fx["guard"] = dc_review.guard_digest(s3, dc_review.review_of(data))
    return data


dc_project.mutate(s3 / ".agent", _old_pin)
rv(s3, "resolve", "--id", "r1", "--fixed")
rescope("a fix pinned with the whole records file is re-pinned the same way", s3, True)

# A later round's ticket for an earlier round's finding: the pin to move is not on f["round"].
s4 = passed_scope("rescope-later-round", ONE)
rv(s4, "resolve", "--id", "r1", "--reopen", "--note", "again")
rv(s4, "finish", "--round", "R1")
green(s4)
rv(s4, "packet", "--milestone", "m1", "--only", "a.py")
rv(s4, "decide", "--set", "r1=fix")
rv(s4, "ticket", "--round", "R2", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET\n")
(s4 / "a.py").write_text(FIX + "# second try\n", encoding="utf-8")
rescope("fix-diff round scope ok", s4, True, "R2")
rv(s4, "resolve", "--id", "r1", "--fixed")
rescope("scope is ok again for the round that holds the ticket", s4, True, "R2")

s5 = passed_scope("rescope-hand-flip", ONE)
hand(s5, lambda r: r["findings"][0].update(status="fixed"))
rescope("a hand flip to fixed is still a breach", s5, False)

s6 = passed_scope("rescope-hand-then-resolve", ONE, TWO)
hand(s6, lambda r: r["findings"][1].update(status="fixed"))
rv(s6, "resolve", "--id", "r1", "--fixed")
rescope("a hand edit is still a breach when a resolve follows it", s6, False)

s7 = passed_scope("rescope-decide", ONE, TWO)
rv(s7, "decide", "--set", "r2=dismiss:not a defect")
rv(s7, "resolve", "--id", "r1", "--fixed")
rescope("a decision made after scope is still a breach when a resolve follows it", s7, False)

# -- a re-check's verdict counts only for the files it was given ----------------------------------
RESOLVED = json.dumps({"id": "r1", "verdict": "RESOLVED", "note": "ok"})
for how, text in (("the old bug put back", A_PY), ("one more edit", FIX + "# late\n")):
    for again in (True, False):
        when = f"{how} after the re-check read the fix, scope {'run again' if again else 'not run again'}"
        s8 = passed_scope(f"before-resolve-{len(text)}-{again}", ONE)
        rv(s8, "run", "--round", "R1", "--role", "recheck", "--model", "sonnet")
        put(s8, text)
        if again:
            rescope(f"{when}: scope alone can't tell", s8, True)
        rc, out = rv(s8, "resolve", "--round", "R1", "--file", "-", stdin=RESOLVED)
        check(f"{when}: RESOLVED is refused", rc == 5 and "a.py" in out and "re-check" in out, (rc, out))
        rc, out = rv(s8, "resolve", "--id", "r1", "--fixed")
        check(f"{when}: --fixed by hand is refused too", rc == 5, (rc, out))
        rc, out = rv(s8, "finish", "--round", "R1")
        check(f"{when}: the round can't finish", rc != 0 and "REVIEW-PASS" not in out, out)
rv(s8, "scope", "--round", "R1")
rv(s8, "run", "--round", "R1", "--role", "recheck", "--model", "sonnet")
rc, out = rv(s8, "resolve", "--round", "R1", "--file", "-", stdin=RESOLVED)
check("a new re-check of the edited file is accepted", rc == 0 and "1 fixed" in out, out)
rc, out = rv(s8, "finish", "--round", "R1")
check("and that round finishes", rc == 0 and "REVIEW-PASS" in out, out)

s9 = passed_scope("before-resolve-reopen", ONE)
rv(s9, "run", "--round", "R1", "--role", "recheck", "--model", "sonnet")
put(s9, A_PY)
rc, out = rv(s9, "resolve", "--id", "r1", "--reopen", "--note", "put back")
check("a changed file never stops a reopen", rc == 0 and "reopened" in out, out)

s10 = passed_scope("before-resolve-no-recheck", ONE)
put(s10, A_PY)
rescope("with no re-check on record, scope passes on a put-back file", s10, True)
rc, out = rv(s10, "resolve", "--id", "r1", "--fixed")
check("with no re-check on record, a ticket whose files hold no change can't be fixed",
      rc == 5 and "a.py" in out, (rc, out))

# The ticket's own batch counts, not the newest one: r1 is resolved after r2's batch began.
s11 = fixing_repo("before-resolve-two-batches", ONE, TWO)
for fid, text in (("r1", FIX), ("r2", FIX + "# second batch\n")):
    rv(s11, "ticket", "--round", "R1", "--id", fid, "--allow", "a.py", "--file", "-", stdin="TICKET\n")
    put(s11, text)
    rescope(f"scope ok for {fid}'s batch", s11, True)
rv(s11, "run", "--round", "R1", "--role", "recheck", "--model", "sonnet")
rc, out = rv(s11, "resolve", "--round", "R1", "--file", "-",
             stdin=RESOLVED + "\n" + RESOLVED.replace("r1", "r2"))
check("one re-check after two batches resolves both", rc == 0 and "2 fixed" in out, out)

# -- a second try needs its own re-check; an edit scope never saw goes back to scope ---------------
def recheck(root):
    rv(root, "run", "--round", "R1", "--role", "recheck", "--model", "sonnet")


def ticket(root, allow, fid="r1"):
    return rv(root, "ticket", "--round", "R1", "--id", fid, "--allow", allow, "--file", "-", stdin="TICKET\n")


s12 = passed_scope("second-ticket-wider", ONE)
recheck(s12)
ticket(s12, "a.py;b.py")
put(s12, FIX + "# late\n")
rescope("a wider ticket's scope is ok", s12, True)
rc, out = rv(s12, "resolve", "--round", "R1", "--file", "-", stdin=RESOLVED)
check("a ticket newer than the re-check can't take its verdict", rc == 5 and "newer" in out, (rc, out))
recheck(s12)
rc, out = rv(s12, "resolve", "--round", "R1", "--file", "-", stdin=RESOLVED)
check("a new re-check of the wider ticket is accepted", rc == 0 and "1 fixed" in out, out)

for name, judged in (("rejected", True), ("no-recheck", False)):
    s13 = passed_scope(f"retry-blocked-{name}", ONE)
    if judged:
        recheck(s13)
    rv(s13, "resolve", "--id", "r1", "--reopen", "--note", "NOT-RESOLVED")
    rv(s13, "decide", "--set", "r1=fix")
    ticket(s13, "a.py")
    rescope(f"a retry that changed nothing passes scope ({name})", s13, True)
    rc, out = rv(s13, "resolve", "--id", "r1", "--fixed")
    check(f"a retry that changed nothing can't be marked fixed ({name})", rc == 5, (rc, out))

s14 = passed_scope("edit-before-recheck", ONE)
put(s14, FIX + "# late\n")
recheck(s14)
rc, out = rv(s14, "resolve", "--round", "R1", "--file", "-", stdin=RESOLVED)
check("an edit scope never saw is refused, and sent to scope", rc == 5 and "since scope" in out, (rc, out))
rescope("scope takes the edit", s14, True)
rc, out = rv(s14, "resolve", "--round", "R1", "--file", "-", stdin=RESOLVED)
check("the re-check read that content, so it still counts", rc == 0 and "1 fixed" in out, out)
rc, out = rv(s14, "finish", "--round", "R1")
check("and the round finishes, not stuck", rc == 0 and "REVIEW-PASS" in out, out)

s15 = passed_scope("reopen-after-edit", ONE)
recheck(s15)
put(s15, FIX + "# late\n")
rv(s15, "resolve", "--id", "r1", "--reopen", "--note", "edited")
rescope("scope is ok after a reopen that fixed nothing", s15, True)
rv(s15, "decide", "--set", "r1=fix")
rc, out = ticket(s15, "a.py")
check("and the finding takes a new ticket", rc == 0 and "stored" in out, out)


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
