"""`dc_review.py apply`: what goes in, the Gate 6 steps after it, and a write broken off."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry

from review_fixtures import (  # noqa: E402
    A_PY, check, fails, green, set_roadmap, side, LOOP, SUM, RESOLVED, apply, dr, hand,
    journal, made, refused, tree)
import _dcio  # noqa: E402
import dc_edits  # noqa: E402
import dc_review  # noqa: E402

# -- what goes in ---------------------------------------------------------------------------------
g = made("order", [LOOP, {"file": "b.py", "old": "X = 1", "new": "X = 2"}],
         [{"file": "a.py", "old": "len(items))", "new": "len(items) + 0)"}])
refused("the wrong order", g, ["r2 edit 1", "not there"], "r2", "r1")
rc, out = apply(g)
check("two tickets on one file, in stored order",
      rc == 0 and "R1 applied by script: r1 r2 (3 edits, 2 files); no agent run used" in out
      and (g / "a.py").read_bytes() == A_PY.replace("len(items) - 1)", "len(items) + 0)").encode()
      and (g / "b.py").read_bytes().replace(b"\r\n", b"\n") == b"X = 2\n", (rc, out))
rnd = side(g)["rounds"][0]
a = (rnd.get("applied") or [{}])[0]
check("recorded as applied by the script, not as a run",
      a.get("id") == "P1" and a["by"] == "script" and a["ids"] == ["r1", "r2"] and a["edits"] == 3 and a["at"]
      and a["files"] == {p: dc_review._hash(g, p) for p in ("a.py", "b.py")}
      and [r["role"] for r in rnd["runs"]] == ["critic-a", "refuter"] and not journal(g).parent.exists(), a)
rc, out = dr(g, "status", "--milestone", "m1")
check("status shows a line", "applied R1 P1 by script: r1 r2 (3 edits, 2 files)" in out, out)
for name, said, ids in (("applied already", ["r1", "already"], ("r1",)), ("nothing left", ["nothing to apply"], ())):
    before = tree(g)
    rc, out = apply(g, *ids)
    check(f"refused: {name}", rc != 0 and all(s in out for s in said) and tree(g) == before, out)

g = made("leftover", [LOOP], None)
rc, out = apply(g)
check("the default leaves plain tickets and names them", rc == 0 and "dca-fixer: r2" in out
      and "r1 (1 edits, 1 files)" in out, out)

g = made("bytes", [{"file": "b.py", "old": "one\ntwo", "new": "1\n2\n3"},
                   {"file": "n/m/c.py", "create": True, "new": "p\r\nq"},
                   {"file": "n/m/c.py", "old": "q", "new": "r"},
                   {"file": "a.py", "old": "def parse", "new": "def parsed"}],
         allow="a.py;b.py;n/m/c.py")
(g / "b.py").write_bytes(b"\xef\xbb\xbfone\r\ntwo\r\nend")
os.chmod(g / "b.py", 0o754)
mode = os.stat(g / "b.py").st_mode
rc, out = apply(g)
check("CRLF and BOM kept, no last newline added", rc == 0
      and (g / "b.py").read_bytes() == b"\xef\xbb\xbf1\r\n2\r\n3\r\nend", (rc, out))
check("a new file and its folders, then edited",
      (g / "n" / "m" / "c.py").is_file() and (g / "n" / "m" / "c.py").read_bytes() == b"p\r\nr", out)
check("LF stays LF", (g / "a.py").read_bytes() == A_PY.replace("def parse", "def parsed").encode())
check("the file mode is kept", os.stat(g / "b.py").st_mode == mode)

if os.name == "nt":
    g = made("cased", [LOOP, {**SUM, "file": "A.py"}])
    rc, out = apply(g)
    check("two spellings of one file are one file", rc == 0 and "(2 edits, 1 files)" in out, out)

g = made("cap", [LOOP])
hand(g, lambda r: r["rounds"][0]["runs"].extend(dict(r["rounds"][0]["runs"][0]) for _ in range(4)))
runs = side(g)["rounds"][0]["runs"]
rc, out = apply(g)
check("a full cap (6/6) still applies, runs unchanged",
      len(runs) == 6 and rc == 0 and side(g)["rounds"][0]["runs"] == runs, out)

# -- the gate goes on as before -------------------------------------------------------------------
g = made("flow", [LOOP], [SUM])
# the orchestrator's own .agent write after the tickets is pinned again just before the write
hand(g, lambda r: r["config"].update(max_findings_per_agent=9))
rc, out = apply(g)
rc2, out2 = set_roadmap(g, "done")
check("a state write is refused after apply", rc == 0 and rc2 != 0 and "R1" in out2, (rc2, out2))
rc, out = dr(g, "resolve", "--round", "R1", "--file", "-", stdin=RESOLVED)
check("resolve is refused without scope", rc != 0 and "scope" in out, (rc, out))
rc, out = dr(g, "scope", "--round", "R1")
check("scope is ok: the guard was pinned again by apply", rc == 0 and "scope ok" in out, out)
dr(g, "run", "--round", "R1", "--role", "recheck", "--model", "sonnet")
rc, out = dr(g, "resolve", "--round", "R1", "--file", "-", stdin=RESOLVED)
check("then re-check and resolve", rc == 0 and "2 fixed" in out, out)
green(g)
rc, out = dr(g, "finish", "--round", "R1")
check("and finish passes", rc == 0 and "REVIEW-PASS" in out, out)

g = made("fixer-after", [LOOP], None)
apply(g)
pin = side(g)["rounds"][0]["fix"]["guard"]
hand(g, lambda r: r["config"].update(max_findings_per_agent=9))
dr(g, "run", "--round", "R1", "--role", "fixer", "--model", "sonnet")
check("a fixer after the script does not pin again", side(g)["rounds"][0]["fix"]["guard"] == pin)
rc, out = dr(g, "scope", "--round", "R1")
check("so a change in between is a breach", rc == 4 and ".agent/" in out, out)

g = made("after-scope", [LOOP], [SUM])
apply(g, "r1")
dr(g, "scope", "--round", "R1")
pin = side(g)["rounds"][0]["fix"]["guard"]
hand(g, lambda r: r["config"].update(max_findings_per_agent=9))
apply(g, "r2")
fix = side(g)["rounds"][0]["fix"]
check("a second apply does not pin again, and asks for a new scope",
      fix["guard"] == pin and fix["scope"] is None, fix)

# -- broken off -----------------------------------------------------------------------------------
BOTH = [LOOP, {"file": "n/x.py", "create": True, "new": "N\n"}, {"file": "b.py", "old": "X = 1", "new": "X = 2"}]
ALLOW = "a.py;b.py;n/x.py"
real_replace, real_restore, real_atomic = os.replace, dc_edits.restore, _dcio.atomic_write


def broken(root, on, exc, killed=False):
    """apply with `exc` raised at the `on`th project file; `killed` leaves the journal, as a kill does."""
    seen = []

    def replace(src, dst):
        if os.path.basename(str(src)).startswith("new-"):
            seen.append(dst)
            if len(seen) == on:
                raise exc
        real_replace(src, dst)

    os.replace = replace
    if killed:
        dc_edits.restore = lambda *a: []
    try:
        return apply(root)
    except BaseException as got:  # an interrupt goes on up to run_cli
        return 99, repr(got)
    finally:
        os.replace, dc_edits.restore = real_replace, real_restore


for name, exc in (("os-error", OSError("disk")), ("interrupt", KeyboardInterrupt())):
    g = made(name, BOTH, allow=ALLOW)
    before = tree(g)
    rc, out = broken(g, 2, exc)
    check(f"{name} on the 2nd file: everything put back",
          rc == 99 and tree(g) == before and not journal(g).exists()
          and "applied" not in side(g)["rounds"][0], (rc, out, sorted(tree(g))))
    rc, out = broken(g, 3, exc)
    check(f"{name} on the 3rd file: the made file and folder are gone too",
          rc == 99 and tree(g) == before and not journal(g).exists(), (rc, out, sorted(tree(g))))

g = made("save-fails", BOTH, allow=ALLOW)
before = tree(g)


def atomic(path, text):
    if path.name == "drainclamp-project.json":
        raise OSError("disk full")
    real_atomic(path, text)


_dcio.atomic_write = atomic
try:
    rc, out = apply(g)
except OSError as got:
    rc, out = 99, repr(got)
finally:
    _dcio.atomic_write = real_atomic
check("a failed sidecar save also restores", rc == 99 and tree(g) == before and not journal(g).exists(), (rc, out))


def killed(name):
    g = made(name, BOTH, allow=ALLOW)
    before = tree(g)
    broken(g, 3, OSError("killed"), killed=True)
    assert journal(g).exists() and tree(g) != before
    return g, before


g, before = killed("killed")
rc, out = dr(g, "scope", "--round", "R1")
check("scope refuses while a journal is there", rc != 0 and "broken off" in out, out)
rc, out = apply(g)
check("the next apply puts the old files back first, then applies",
      rc == 0 and "undone first: a.py, n/x.py" in out and "3 edits, 3 files" in out
      and (g / "n" / "x.py").read_bytes() == b"N\n" and not journal(g).exists(), (rc, out))

g, before = killed("killed-refused")
hand(g, lambda r: r["rounds"][0].update(aborted="x"))
rc, out = apply(g)
check("the files come back even when the apply is then refused",
      rc != 0 and "closed" in out and "undone first" in out and tree(g) == before, (rc, out))

g, before = killed("killed-then-edited")
(g / "n" / "x.py").write_text("mine\n", encoding="utf-8")
mine = tree(g)
rc, out = apply(g)
check("a third content: refused, the file named, nothing touched",
      rc != 0 and "n/x.py is neither" in out and tree(g) == mine and journal(g).exists(), (rc, out))

g = made("recorded", BOTH, allow=ALLOW)
real_finish = dc_edits.finish
dc_edits.finish = lambda folder: None
apply(g)
dc_edits.finish = real_finish
after = tree(g)
assert journal(g).exists()
rc, out = apply(g)
check("a journal of a recorded apply is only removed",
      rc != 0 and "nothing to apply" in out and tree(g) == after and not journal(g).exists(), (rc, out))

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
