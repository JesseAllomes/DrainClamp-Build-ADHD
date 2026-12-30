"""What DrainClamp keeps about a check names no folder of the user's machine.

A project once pushed its sidecar with log paths under `records_at` that held the Windows user
name. The fixture's folders stand in for the user's: neither may appear in the files DrainClamp
keeps about a project.
"""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
sys.path.insert(0, str(SCRIPTS))
import dc_project  # noqa: E402
import dc_review  # noqa: E402
import dc_state  # noqa: E402
import dc_verify  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + str(detail) if detail else ''}")
    if not cond:
        fails.append(name)


tmp = Path(tempfile.mkdtemp(prefix="dcrec-")).resolve()
root, outside = tmp / "repo", tmp / "elsewhere"
agent = root / ".agent"
(root / "logs").mkdir(parents=True)
agent.mkdir()
outside.mkdir()


def git(*args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root,
                   check=True, capture_output=True)


def script(name, *args, stdin=None, cwd=None):
    p = subprocess.run([sys.executable, "-B", str(SCRIPTS / name), "--root", str(root), *args],
                       capture_output=True, text=True, input=stdin, cwd=cwd)
    return p.returncode, p.stdout + p.stderr


git("init", "-q")
(root / ".gitignore").write_text(".agent/\nlogs/\n", encoding="utf-8")
(root / "tool.py").write_text("x = 1\n", encoding="utf-8")
git("add", ".")
git("commit", "-qm", "base")
(agent / "drainclamp-state.md").write_text(dc_state.template_text(), encoding="utf-8")
entries = [{"id": i, "argv": ["./check.sh", i], "cwd": ".", "tier": "milestone"}
           for i in ("inside", "outside", "typed", "old")]
(agent / "entries.json").write_text(json.dumps(entries), encoding="utf-8")
rc, out = script("dc_state.py", "--set", "VERIFY", "--file", str(agent / "entries.json"))
assert rc == 0, out
(agent / "entries.json").unlink()


def record(rid, log, status="pass", cwd=None):
    entry = next(e for e in entries if e["id"] == rid)
    rc, out = script("dc_verify.py", "--record", rid, "--status", status, "--log", str(log),
                     "--digest", dc_verify.digest_for(entry["argv"], "."), cwd=cwd)
    assert rc == 0, out


def records():
    return dc_verify.load_records(agent)


def strings(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from strings(k)
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)
    elif isinstance(value, str):
        yield value


def leaks():
    """The kept files that hold a folder of this machine."""
    out = []
    for name in ("drainclamp-project.json", "drainclamp-state.md", "verify-records.json"):
        path = agent / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        found = strings(json.loads(text)) if name.endswith(".json") else [text]
        if any(tmp.name.casefold() in s.casefold() for s in found):
            out.append(name)
    return out


def review_block():
    dc_project.mutate(agent, lambda data: {**data, "review": {
        "rounds": [{"id": "R1", "milestone": "m1", "runs": []}],
        "findings": [{"id": "F1", "status": "fixing", "milestone": "m1", "file": "tool.py",
                      "line": 1, "claim": "c", "severity": "low"}]}})


def fix():
    return dc_project.load(agent)["review"]["rounds"][0]["fix"]


def ticket():
    rc, out = script("dc_review.py", "ticket", "--round", "R1", "--id", "F1", "--allow", "tool.py",
                     "--file", "-", stdin="TICKET F1\n")
    assert rc == 0, out


# 1. a new record and a new ticket
(root / "logs" / "in.log").write_text("assert 1 == 2\n", encoding="utf-8")
(outside / "out.log").write_text("x\n", encoding="utf-8")
record("inside", root / "logs" / "in.log", "fail")
record("outside", outside / "out.log")
record("typed", "in.log", cwd=root / "logs")
got = records()
check("a log inside the project is kept relative to it", got["inside"]["log"] == "logs/in.log", got["inside"]["log"])
check("a log outside is kept as its file name", got["outside"]["log"] == "out.log", got["outside"]["log"])
check("a typed relative log is kept from the project root", got["typed"]["log"] == "logs/in.log", got["typed"]["log"])
row = dc_verify.run_entry(entries[0], root, agent)
check("the failure is still read from a relative log", row.get("fail_key") == "assert 1 == 2", row)

# two different failures in logs outside the project are not the same failure
keys = []
for text in ("assert 1 == 2\n", "assert 3 == 4\n", "assert 3 == 4\n"):
    (outside / "bad.log").write_text(text, encoding="utf-8")
    record("outside", outside / "bad.log", "fail")
    keys.append(dc_verify.run_entry(entries[1], root, agent).get("fail_key"))
check("failures in outside logs are told apart", keys[0] != keys[1] and keys[1] == keys[2], keys)
check("their text is not kept", "assert" not in json.dumps(records()["outside"]), records()["outside"])
(root / ".git" / "info" / "exclude").write_text("bad.log\n", encoding="utf-8")  # not part of the tree
(root / "bad.log").write_text("assert 5 == 6\n", encoding="utf-8")
row = dc_verify.run_entry(entries[1], root, agent)
(root / "bad.log").unlink()
check("a log of the same name in the project is not read for it", row.get("fail_key") == keys[2], row)
record("outside", outside / "out.log")

# a Windows path in a record read on another system keeps its file name only
win_log = str(root / "logs" / "in.log") if os.name == "nt" else "D:" + chr(92) + "work" + chr(92) + "in.log"
real_path, dc_verify.Path = dc_verify.Path, PurePosixPath
try:
    kept = dc_verify.stored_log(root, win_log)
finally:
    dc_verify.Path = real_path
check("a Windows log path read elsewhere is kept as its file name", kept == "in.log", kept)

review_block()
ticket()
check("no kept file names a folder after a record and a ticket", not leaks(), leaks())
kept = fix()["records_at"]
check("records_at keeps only tree, status and when",
      kept and all(set(v) == {"tree", "status", "when"} for v in kept.values()), kept)


# 2. files an older release wrote: whole records, absolute paths, pins over them
def raw_pin(rec):
    return hashlib.sha256(json.dumps(rec, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def old_files():
    """Records and an open fix as 1.21.4 left them; the records are for an older tree."""
    old = {rid: {"digest": dc_verify.digest_for(["./check.sh", rid], "."), "tree": "0" * 40,
                 "status": "fail", "when": "2026-01-01T00:00:00+00:00", "log": str(root / "logs" / "in.log")}
           for rid in ("inside", "old")}
    (agent / "verify-records.json").write_text(json.dumps(old), encoding="utf-8")
    (agent / "drainclamp-project.json").unlink()
    review_block()
    ticket()
    data = json.loads((agent / "drainclamp-project.json").read_text(encoding="utf-8"))
    was = data["review"]["rounds"][0]["fix"]
    was["records_at"] = old
    was["records"] = {rid: raw_pin(rec) for rid, rec in old.items()}
    (agent / "drainclamp-project.json").write_text(json.dumps(data), encoding="utf-8")
    return old


old_files()
row = dc_verify.run_entry({**entries[3], "id": "old"}, root, agent)
check("an old record with a full path still reads", row.get("stale") is not None, row)
rc, out = script("dc_review.py", "scope", "--round", "R1")
check("an old open fix passes scope with nothing changed", rc == 0, out)
check("its sidecar loses the paths at that write", "drainclamp-project.json" not in leaks(), leaks())

current = records()
current["old"] = {**current["old"], "tree": dc_verify.tree_fingerprint(root), "log": str(root / "logs" / "in.log")}
(agent / "verify-records.json").write_text(json.dumps(current), encoding="utf-8")
row = dc_verify.run_entry(entries[3], root, agent)
check("an old full log path is still read", row.get("fail_key") == "assert 1 == 2", row)

old_files()
record("outside", outside / "out.log")  # a real run in the fix window rewrites the records file
check("an old records file loses the paths at the next record", "verify-records.json" not in leaks(), leaks())
rc, out = script("dc_review.py", "scope", "--round", "R1")
check("dropping old paths is not a forged record", rc == 0, out)

old_files()
dc_project.mutate(agent, lambda data: data)  # any other write of the sidecar
check("any sidecar write drops the old paths", "drainclamp-project.json" not in leaks(), leaks())
rc, out = script("dc_review.py", "scope", "--round", "R1")
check("and the fix still passes scope", rc == 0, out)

data = records()
data["old"]["status"] = "pass"
(agent / "verify-records.json").write_text(json.dumps(data), encoding="utf-8")
rc, out = script("dc_review.py", "scope", "--round", "R1")
check("a flipped status is still a breach", rc == 4 and "old" in out, out)

# 3. a check that never got its turn during a fix is not a forged record; a null tree is no pass
ms = dc_verify.TIER_RECORD_PREFIX + "milestone"
records_file = agent / "verify-records.json"


def breach_after(was, **now):
    """The breach list when the milestone record goes from `was` (None: absent) to `now`."""
    base = {"digest": "d", "when": "2026-01-01T00:00:00+00:00", "log": ""}
    records_file.write_text(json.dumps({ms: {**base, **was}} if was else {}), encoding="utf-8")
    pins, old = dc_review.record_pins(root), dc_verify.load_records(agent)
    records_file.write_text(json.dumps({ms: {**base, "when": "2026-01-01T00:00:02+00:00", **now}}),
                            encoding="utf-8")
    return dc_review.record_breach(root, pins, old)


passed = {"status": "pass", "tree": dc_verify.tree_fingerprint(root)}
for label, was in (("new", None), ("replaced", passed)):
    got = breach_after(was, status="not-run", tree=None)
    check(f"a {label} not-run record with no tree is no breach", got == [], got)
    got = breach_after(was, status="pass", tree=None)
    check(f"a {label} pass with no tree is a breach", got == [ms], got)
for label, now in (("a fail with no tree", {"status": "fail", "tree": None}),
                   ("a not-run record naming another tree", {"status": "not-run", "tree": "0" * 40}),
                   ("a record with no tree key", {"status": "not-run"}),
                   ("an odd spelling of not-run", {"status": "NOT-RUN", "tree": None})):
    got = breach_after(passed, **now)
    check(f"{label} is a breach", got == [ms], got)
got = breach_after(passed, status="not-run", tree=None, when="2000-01-01T00:00:00+00:00")
check("a not-run record older than the pin is a breach", got == [ms], got)
got = breach_after(passed, status="fail", tree=None, never_ran=True)
check("a fail with no tree from a run where a check never ran is no breach", got == [], got)
got = breach_after(passed, status="fail", tree=None, never_ran=True, when="2000-01-01T00:00:00+00:00")
check("the same fail older than the pin is a breach", got == [ms], got)

records_file.unlink()
old_files()
dc_verify.save_record(agent, ms, dc_verify.verify_digest(root), "not-run", "verify.log", None)
rc, out = script("dc_review.py", "scope", "--round", "R1")
check("scope passes after a run that never got its turn", rc == 0, out)
check("and that record holds", dc_verify.record_hold(root).startswith("NOT RUN: the milestone check"),
      dc_verify.record_hold(root))


# 4. the same through `scope`: a fix pinned now, and one pinned before `records_at` kept `when`
def pinned_fix(slim: bool):
    """A new ticket over a passing milestone record; `slim` cuts its pins as 1.23.0 left them."""
    records_file.write_text(json.dumps({ms: {
        "digest": dc_verify.verify_digest(root), "tree": dc_verify.tree_fingerprint(root), "status": "pass",
        "when": "2026-01-01T00:00:00+00:00", "log": ""}}), encoding="utf-8")
    (agent / "drainclamp-project.json").unlink()
    review_block()
    ticket()
    if slim:
        data = json.loads((agent / "drainclamp-project.json").read_text(encoding="utf-8"))
        was = data["review"]["rounds"][0]["fix"]
        was["records_at"] = {rid: {"tree": r["tree"], "status": r["status"]} for rid, r in was["records_at"].items()}
        (agent / "drainclamp-project.json").write_text(json.dumps(data), encoding="utf-8")


def scope():
    return script("dc_review.py", "scope", "--round", "R1")


def put(**changes):
    now = json.loads(records_file.read_text(encoding="utf-8"))
    now[ms].update(changes)
    records_file.write_text(json.dumps(now), encoding="utf-8")


pinned_fix(False)
put(status="not-run", tree=None, when="2000-01-01T00:00:00+00:00")
rc, out = scope()
check("scope takes no not-run record older than its pin", rc == 4 and ms in out, out)

for slim, kind in ((False, "a new pin"), (True, "a pin with no time")):
    pinned_fix(slim)
    first, second = scope(), scope()
    check(f"{kind}: unchanged records pass scope, twice", first[0] == 0 and second[0] == 0, (first, second))
    check(f"{kind}: keeps its shape", all(("when" in r) != slim for r in fix()["records_at"].values()),
          fix()["records_at"])
    pinned_fix(slim)
    dc_verify.save_record(agent, ms, dc_verify.verify_digest(root), "not-run", "", None)
    rc, out = scope()
    check(f"{kind}: a real not-run record after it is no breach, and still holds",
          rc == 0 and dc_verify.record_hold(root).startswith("NOT RUN: the milestone check"), out)
    pinned_fix(slim)
    dc_verify.save_record(agent, ms, dc_verify.verify_digest(root), "pass", "", dc_verify.tree_fingerprint(root))
    rc, out = scope()
    check(f"{kind}: a real pass after it is no breach", rc == 0, out)
    for label, changes in (("a flipped status", {"status": "fail"}), ("a pass with no tree", {"tree": None})):
        pinned_fix(slim)
        put(**changes)
        rc, out = scope()
        check(f"{kind}: {label} is a breach", rc == 4 and ms in out, out)

print()
print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
