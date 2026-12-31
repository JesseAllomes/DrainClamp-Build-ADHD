"""`dc_review.py apply`: UTF-8 piped under a legacy encoding, and the undo after a failed save."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry

from review_fixtures import (  # noqa: E402
    A_PY, SCRIPTS, check, fails, side, LOOP, apply, journal, made, repo, tree)
import _dcio  # noqa: E402
import dc_edits  # noqa: E402
import dc_project  # noqa: E402

# -- stdin is UTF-8, whatever the locale says -----------------------------------------------------
LEGACY = dict(os.environ, PYTHONUTF8="0", PYTHONIOENCODING="cp1252")
NEW = "range(len(items))  # caf\u00e9 \u2013 na\u00efve"


def piped(g, data):
    """The real command, `ticket --edits -`, with `data` as the bytes on its stdin."""
    (g / ".agent" / "t.txt").write_text("TICKET r1\n", encoding="utf-8")
    run = subprocess.run(
        [sys.executable, str(SCRIPTS / "dc_review.py"), "--root", str(g), "ticket", "--round", "R1", "--id", "r1",
         "--allow", "a.py", "--file", str(g / ".agent" / "t.txt"), "--edits", "-"],
        input=data, capture_output=True, env=LEGACY)
    return run.returncode, (run.stdout + run.stderr).decode("utf-8", "replace")


payload = json.dumps([{**LOOP, "new": NEW}], ensure_ascii=False).replace("\n", "\r\n").encode("utf-8")
want = A_PY.replace("range(len(items) - 1)", NEW).encode("utf-8")
for name, data in (("plain", payload), ("with a BOM", b"\xef\xbb\xbf" + payload)):
    g = repo(name.replace(" ", "-"))
    rc, out = piped(g, data)
    rc2, out2 = apply(g) if rc == 0 else (rc, out)
    check(f"UTF-8 on stdin, {name}: the file gets those bytes",
          rc2 == 0 and (g / "a.py").read_bytes() == want, (rc2, out2, (g / "a.py").read_bytes()))

g = repo("not-utf8")
before = side(g)
rc, out = piped(g, payload.decode("utf-8").encode("cp1252"))
check("stdin that is not UTF-8 is refused, nothing stored",
      rc != 0 and "not UTF-8" in out and "Traceback" not in out and side(g) == before, (rc, out))


# -- the undo after a failed save -----------------------------------------------------------------
def failed_apply(g, meanwhile=None):
    """`apply` whose sidecar save fails; `meanwhile` runs once the lock is free, before any undo."""
    real, write = dc_project.mutate, _dcio.atomic_write

    def boom(path, text, *a, **kw):
        if Path(path).name == dc_project.sidecar_path(g / ".agent").name:
            raise _dcio.DcError("the save failed")
        write(path, text, *a, **kw)

    def failing(*a, **kw):
        _dcio.atomic_write = boom
        try:
            return real(*a, **kw)
        except _dcio.DcError:
            _dcio.atomic_write = write
            if meanwhile:
                meanwhile()
            raise
        finally:
            _dcio.atomic_write = write

    dc_project.mutate = failing
    try:
        return apply(g)
    finally:
        dc_project.mutate = real


g = made("lone", [LOOP])
before = tree(g)
rc, out = failed_apply(g)
check("a failed save still puts the files back",
      rc != 0 and "the save failed" in out and tree(g) == before and not journal(g).exists(), (rc, out))

g = made("second", [LOOP])
old = (g / "a.py").read_bytes()
theirs = old + b"# the second apply\n"


def second():
    """Another apply takes the lock: it undoes ours, then writes its own under the same id."""
    folder = journal(g).parent
    dc_edits.restore(g, folder)
    dc_edits.write(g, folder, "P1", {"a.py": {"file": "a.py", "old": old, "new": theirs}})


rc, out = failed_apply(g, second)
check("a second apply's files and journal are left alone",
      rc != 0 and (g / "a.py").read_bytes() == theirs and journal(g).exists(), (rc, out, (g / "a.py").read_bytes()))

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
