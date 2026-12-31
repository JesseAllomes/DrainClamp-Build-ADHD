"""`dc_review.py apply`: the guards on the journal, the paths, the saved edits and the guard pin."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import subprocess
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry

from review_fixtures import (  # noqa: E402
    check, fails, side, LOOP, SUM, apply, dr, hand, journal, made, tree)
import dc_review  # noqa: E402

# the apply process dies on its second project file: no handler runs, as with a real kill
KILLED = """
import os, sys
sys.path.insert(0, sys.argv[1])
import dc_review
real, seen = os.replace, []
def replace(src, dst):
    if os.path.basename(str(src)).startswith("new-"):
        seen.append(dst)
        if len(seen) == 2:
            os._exit(9)
    real(src, dst)
os.replace = replace
sys.argv = ["dc_review.py", "--root", sys.argv[2], "apply", "--round", "R1"]
sys.exit(dc_review.main())
"""


def run(call, *args):
    """A crash is a failed case, not the end of the suite."""
    try:
        return call(*args)
    except Exception as got:
        return 99, repr(got)


def killed(name):
    g = made(name, [LOOP, {"file": "b.py", "old": "X = 1", "new": "X = 2"}], allow="a.py;b.py")
    old = tree(g)
    done = subprocess.run([sys.executable, "-c", KILLED, os.path.dirname(dc_review.__file__), str(g)],
                          capture_output=True, text=True, timeout=60)
    check(f"{name}: the kill left a journal and one file replaced",
          done.returncode == 9 and journal(g).is_file() and tree(g) != old, (done.returncode, done.stderr[-300:]))
    for lock in (g / ".agent").rglob("*.lock"):  # the dead process's own; it would go stale only later
        lock.unlink()
    return g


def held(folder):
    """Every file beside the journal, with its bytes."""
    return {p.name: p.read_bytes() for p in folder.iterdir()} if folder.is_dir() else {}


def untouched(name, g, said, call, *args):
    before, kept = tree(g), held(journal(g).parent)
    rc, out = run(call, *args)
    check(name, rc not in (0, 99) and said in out and tree(g) == before and held(journal(g).parent) == kept,
          (rc, out))


# -- r383: a saved old copy that changed ----------------------------------------------------------
g = killed("damaged")
(journal(g).parent / "old-0").write_bytes(b"not the old file\n")
untouched("r383 a damaged saved copy: nothing touched", g,
          "the saved copy of a.py is damaged; nothing touched", apply, g)

# -- r384: a journal that cannot be used ----------------------------------------------------------
g = killed("journal")
whole = journal(g).read_text(encoding="utf-8")
no_files = json.loads(whole)
del no_files["files"]
for name, text in (("truncated", whole[:len(whole) // 2]), ("without files", json.dumps(no_files))):
    journal(g).write_text(text, encoding="utf-8")
    untouched(f"r384 journal {name}: apply refuses", g, "cannot use apply/journal.json", apply, g)
    # a truncated journal has no readable apply id, and still counts as an unfinished write
    untouched(f"r384 journal {name}: scope refuses", g, "was broken off", dr, g, "scope", "--round", "R1")

# -- r385: one new file is a folder of another ----------------------------------------------------
g = made("file-folder", [{"file": "n/x", "create": True, "new": "1\n"}],
         [{"file": "n", "create": True, "new": "2\n"}], allow="n/x;n")
untouched("r385 create n/x then n: refused before anything is written", g,
          "a file is where a folder is needed", apply, g)
check("r385 no journal and nothing recorded",
      not journal(g).parent.exists() and "applied" not in side(g)["rounds"][0])

# -- r386: a path that only shows .git or .agent once resolved ------------------------------------
g = made("resolved", [{"file": "sub/x.py", "create": True, "new": "1\n"}], allow="sub/x.py")
real_realpath = os.path.realpath
for hidden in (".git", ".agent"):
    def realpath(path, *a, **k):
        got = real_realpath(path, *a, **k)
        tail = os.sep + os.path.join("sub", "x.py")
        return got[:-len(tail)] + os.path.join(os.sep + hidden, "x.py") if got.endswith(tail) else got

    os.path.realpath = realpath
    try:
        untouched(f"r386 resolves into {hidden}: refused", g,
                  "bad path 'sub/x.py': inside .git or .agent", apply, g)
    finally:
        os.path.realpath = real_realpath
    check(f"r386 {hidden}: no file made", not (g / "sub").exists() and not (g / hidden / "x.py").exists())

# -- r387: a saved edit that lost a key, the count kept -------------------------------------------
g = made("edit-keys", [LOOP], None)
saved = g / ".agent" / "review" / "R1" / "edits" / "r1.json"
edit = json.loads(saved.read_text(encoding="utf-8"))[0]
for name, changed in (("no old", {k: v for k, v in edit.items() if k != "old"}),
                      ("no new", {k: v for k, v in edit.items() if k != "new"}),
                      ("not an object", "text")):
    saved.write_text(json.dumps([changed]), encoding="utf-8")
    untouched(f"r387 saved edit, {name}: refused as changed", g,
              "r1 edit 1 (a.py): the edits file differs from the recorded sha256", apply, g)

# -- r388: an apply folder left by a kill before its journal --------------------------------------
g = made("no-journal", [LOOP], None)
folder = journal(g).parent
folder.mkdir(parents=True)
(folder / "new-0").write_bytes(b"half staged")
rc, out = run(apply, g)
check("r388 a leftover folder without a journal: apply works and cleans it",
      rc == 0 and LOOP["new"].encode() in (g / "a.py").read_bytes() and not folder.exists(), (rc, out))

# -- r389: a fixer ran first, so the script does not pin the guard again --------------------------
g = made("fixer-first", [LOOP], None)
rc, out = dr(g, "run", "--round", "R1", "--role", "fixer", "--model", "sonnet")
assert rc == 0, out
pin = side(g)["rounds"][0]["fix"]["guard"]
hand(g, lambda r: r["config"].update(max_findings_per_agent=9))
rc, out = run(apply, g)
check("r389 apply after a fixer run keeps the old pin",
      rc == 0 and side(g)["rounds"][0]["fix"]["guard"] == pin, (rc, out))
rc, out = dr(g, "scope", "--round", "R1")
check("r389 scope still reports the .agent change", rc == 4 and ".agent/" in out, (rc, out))

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
