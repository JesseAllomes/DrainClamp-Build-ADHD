"""Shared helpers for the t_review*.py suites. Not a suite: the runner takes t_*.py only.

A suite sets DRAINCLAMP_HOME before it imports this. Each process gets one temporary folder of its own.
"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import _dcio  # noqa: E402
import dc_project  # noqa: E402
import dc_review  # noqa: E402
import dc_state  # noqa: E402
import dc_testrepo  # noqa: E402
import dc_verify  # noqa: E402

fails = []


def check(name, cond, detail=""):
    detail = str(detail) if detail else ""
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


tmp = Path(tempfile.mkdtemp(prefix="dcreview-"))
ROADMAP = ("| id | goal | files | status | deps |\n|---|---|---|---|---|\n"
           "| m1 | add the parser | a.py | pending | |\n"
           "| m2 | later work | b.py | pending | m1 |")
A_PY = ("def parse(items):\n"
        "    total = 0\n"
        "    for i in range(len(items) - 1):\n"
        "        total += items[i]\n"
        "    return total\n"
        "\n"
        "\n"
        "def caller():\n"
        "    return parse([1, 2, 3])\n")


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


seeds = {}


def seed(sub) -> Path:
    """A repository with b.py committed as `base`, made once per `sub`; make_repo copies it without starting git."""
    if sub not in seeds:
        top = dc_testrepo.copy(tmp / f"seed-{len(seeds)}")
        config = top / ".git" / "config"
        # no autocrlf line: the system's line endings apply, as after `git init`
        config.write_text(config.read_text(encoding="utf-8").replace(
            dc_testrepo.CONFIG, "[user]\n\temail = t@example.com\n\tname = t\n"
            "[gc]\n\tauto = 0\n[maintenance]\n\tauto = false\n"), encoding="utf-8", newline="\n")
        (top / ".git" / "hooks").mkdir()
        (top / ".git" / "info").mkdir()
        (top / sub).mkdir(parents=True, exist_ok=True)
        (top / sub / "b.py").write_text("X = 1\n", encoding="utf-8")
        git(top / sub, "add", "b.py")
        git(top / sub, "commit", "-q", "--amend", "--reset-author", "-m", "base")
        seeds[sub] = top
    return seeds[sub]


def make_repo(name, sub="") -> Path:
    root = tmp / name / sub
    (root / ".agent").mkdir(parents=True)
    shutil.copytree(seed(sub), tmp / name, dirs_exist_ok=True)
    if sub:
        (root / ".drainclamp-project").write_bytes(b"")
    text = dc_state.template_text().replace(
        "<!-- DC:ROADMAP -->\n| id | goal | files | status |\n|---|---|---|---|\n",
        f"<!-- DC:ROADMAP -->\n{ROADMAP}\n")
    text = text.replace("<!-- DC:DECISIONS -->\n", "<!-- DC:DECISIONS -->\n"
                        "- Parser totals -> the parser deliberately skips trailing items of the list (user)\n")
    (root / ".agent" / "drainclamp-state.md").write_text(text, encoding="utf-8")
    (root / "a.py").write_text(A_PY, encoding="utf-8", newline="\n")
    return root


built = {}


def ready(key, name, build, start=None):
    """A copy of the repository `build` made, built once per `key`. The built one is never handed out or changed."""
    if key not in built:
        root = (start or make_repo)("ready-" + name)
        built[key] = (root, build(root))
    shutil.copytree(built[key][0], tmp / name)
    return tmp / name


def rv(root, *args, stdin=None):
    p = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_review.py"), "--root", str(root), *args],
                       capture_output=True, text=True, input=stdin)
    return p.returncode, p.stdout + p.stderr


def st(root, *args):
    p = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_state.py"), "--root", str(root), *args],
                       capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


def green(root):
    """A passing Gate 3 record for the current tree, as dc_verify writes it."""
    dc_verify.save_record(root / ".agent", dc_verify.TIER_RECORD_PREFIX + "milestone", dc_verify.verify_digest(root), "pass",
                          "verify.log", dc_verify.tree_fingerprint(root))


def set_roadmap(root, status_m1):
    f = tmp / "rm.md"
    f.write_text(ROADMAP.replace("| a.py | pending |", f"| a.py | {status_m1} |"), encoding="utf-8")
    return st(root, "--set", "ROADMAP", "--file", str(f))


def side(root):
    return dc_review.review_of(dc_project.load(root / ".agent"))


def finding(cl, ev, line=3, sev="high", cat="correctness", file="a.py", decision=""):
    return json.dumps({"severity": sev, "category": cat, "file": file, "line": line, "symbol": "parse",
                       "claim": cl, "scenario": "parse([1,2,3]) -> 3, expected 6", "evidence": ev,
                       "confidence": 0.8, "decision": decision})

FIX = A_PY.replace("range(len(items) - 1)", "range(len(items))")


def fixing_repo(name, *batch):
    """A repo whose round R1 holds critic-a's findings, confirmed and decided `fix`."""
    def build(root):
        rv(root, "config", "--mode", "milestone")
        green(root)
        rv(root, "packet", "--milestone", "m1")
        rv(root, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
        rv(root, "run", "--round", "R1", "--role", "refuter", "--model", "sonnet")
        rv(root, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="\n".join(batch))
        ids = [f["id"] for f in side(root)["findings"]]
        rv(root, "adjudicate", "--round", "R1", "--file", "-",
           stdin="\n".join(json.dumps({"id": i, "verdict": "CONFIRMED", "note": "fixture"}) for i in ids))
        rv(root, "decide", *[a for i in ids for a in ("--set", f"{i}=fix")])
    return ready(("fixing", *batch), name, build)


def clean_round(name):
    """A repo whose round R1 has one critic run without findings and is not finished."""
    def build(root):
        rv(root, "config", "--mode", "milestone")
        green(root)
        packet = rv(root, "packet", "--milestone", "m1")
        rv(root, "run", "--round", "R1", "--role", "critic-a", "--model", "test")
        rv(root, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
        return packet
    root = ready("clean", name, build)
    rc, out = built["clean"][1]
    check(name + " packet created", rc == 0 and [r["id"] for r in side(root)["rounds"]] == ["R1"], out)
    return root


def put(root, rel, text):
    (root / rel).write_text(text, encoding="utf-8", newline="\n")


def commit(root, note="work"):
    git(root, "add", "-A", "--", ".", ":(exclude).agent")
    git(root, "commit", "-q", "-m", note)


def sha(root):
    return dc_review._git(root, "rev-parse", "HEAD").strip()


def fresh_repo(name):
    """a.py, b.py and c.py committed on main."""
    def build(root):
        put(root, "c.py", "C = 1\n")
        commit(root, "start")
        git(root, "branch", "-M", "main")
        rv(root, "config", "--mode", "milestone")
    return ready("fresh", name, build)


def review(root, *args, mid="m1", packet_exit=0):
    """One round, packet to finish. A set-up step that exits wrong fails by name, or later checks pass on nothing."""
    green(root)
    code, out = rv(root, "packet", "--milestone", mid, *args)
    if code != packet_exit:
        check(f"setup: review() packet exit {code}, wanted {packet_exit}", False, out)
    if code:
        return code, out
    rid = side(root)["rounds"][-1]["id"]
    for step, more, stdin in (("run", ("--model", "sonnet"), None), ("ingest", ("--file", "-"), "NO FINDINGS\n")):
        c, o = rv(root, step, "--round", rid, "--role", "critic-a", *more, stdin=stdin)
        if c:
            check(f"setup: review() {step} exit {c}", False, o)
    code, done = rv(root, "finish", "--round", rid)
    return code, out + done


def state(root, mid="m1"):
    code, out = rv(root, "check", "--milestone", mid)
    return code, out


def listed(root, key="unreviewed"):
    out = rv(root, "check", "--milestone", "m1", "--json")[1]
    try:
        return json.loads(out).get(key)
    except ValueError:
        return out


def held(name, root, *files):
    code, out = rv(root, "check", "--milestone", "m1", "--json")
    try:
        got = json.loads(out)
    except ValueError:
        got = {}
    check(name, code == 6 and got.get("verdict") == "NOT-RUN" and got.get("unreviewed") == sorted(files),
          f"{got.get('verdict')} {got.get('detail')} {got.get('unreviewed')}")


def passed(name, root):
    code, out = state(root)
    check(name, code == 0 and "REVIEW-PASS" in out, out)
    return out


def transcript(name, agent_type, *messages, folder=None, usage=None):
    """A subagent transcript as Claude Code writes it: JSON lines plus a .meta.json."""
    folder = folder or tmp / "transcripts"
    folder.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "user", "message": {"role": "user", "content": "Gate 6 review."}}]
    for n, content in enumerate(messages):
        for block in content:   # Claude Code writes one line per content block of a message
            rows.append({"type": "assistant", "uuid": f"u{n}-{len(rows)}",
                         "message": {"id": f"msg{n}", "role": "assistant", "content": [block]}})
            if usage:   # every streamed line of a call repeats that call's usage
                rows[-1]["message"]["usage"] = dict(usage)
    path = folder / f"agent-{name}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    (folder / f"agent-{name}.meta.json").write_text(
        json.dumps({"agentType": f"drainclamp-build-adhd:{agent_type}"}), encoding="utf-8")
    return path


def on_branch(name):
    """a.py changed in a commit on a branch ahead of main."""
    root = fresh_repo(name)
    git(root, "checkout", "-q", "-b", "work")
    put(root, "a.py", A_PY + "# one\n")
    commit(root)
    return root


def verify(root, *args):
    p = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_verify.py"), "--root", str(root),
                        "--allow-no-state", *args], capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


ENTRY = {"id": "own", "argv": ["python", "check.py"], "cwd": ".", "tier": "milestone"}


def record(root, status):
    digest = dc_verify.digest_for(ENTRY["argv"], ".")
    return verify(root, "--record", "own", "--digest", digest, "--status", status)


def failing(name, sub="", crlf=False):
    """A project with an uncommitted file and a real recorded milestone fail on it."""
    root = make_repo(name, sub)
    block = root / ".agent" / "verify.json"
    block.write_text(json.dumps([ENTRY]), encoding="utf-8")
    st(root, "--set", "VERIFY", "--file", str(block))
    if crlf:
        git(root, "config", "core.autocrlf", "true")
    (root / "n.py").write_bytes(b"N = 1\r\n" if crlf else b"N = 1\n")
    record(root, "fail")
    verify(root, "--tier", "milestone")
    return root


def closes(root):
    return set_roadmap(root, "done")


# -- `dc_review.py apply`, for the t_review_apply*.py suites ---------------------------
ONE = finding("loop stops one item early", "for i in range(len(items) - 1):")
TWO = finding("sum ignores its list", "total += items[i]", line=4)
LOOP = {"file": "a.py", "old": "range(len(items) - 1)", "new": "range(len(items))"}
SUM = {"file": "a.py", "old": "total += items[i]", "new": "total = total + items[i]"}
NEW = {"file": "b.py", "create": True, "new": "Y\n"}
RESOLVED = "\n".join(json.dumps({"id": i, "verdict": "RESOLVED", "note": "ok"}) for i in ("r1", "r2"))


def dr(root, *args, stdin=None):
    """dc_review in this process: the same exit code and output as the command, without the start-up."""
    out = io.StringIO()
    old = sys.argv, sys.stdin
    sys.argv, sys.stdin = ["dc_review.py", "--root", str(root), *args], io.StringIO(stdin or "")
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                rc = dc_review.main() or 0
            except _dcio.DcError as exc:
                print(exc)
                rc = exc.code
    finally:
        sys.argv, sys.stdin = old
    return rc, out.getvalue()


def repo(name):
    return fixing_repo(name, ONE, TWO)


def ticket(root, fid, edits, allow="a.py;b.py"):
    """Store a ticket; `edits` None for a plain one."""
    args = ["ticket", "--round", "R1", "--id", fid, "--allow", allow, "--file"]
    body = f"TICKET {fid}\n"
    if edits is None:
        return dr(root, *args, "-", stdin=body)
    (root / ".agent" / "t.txt").write_text(body, encoding="utf-8")
    return dr(root, *args, str(root / ".agent" / "t.txt"), "--edits", "-",
              stdin=edits if isinstance(edits, str) else json.dumps(edits))


def made(name, *tickets, **kw):
    """A repo with r1, r2 decided `fix` and ticketed with the given edit lists, in order."""
    root = repo(name)
    for fid, edits in zip(("r1", "r2"), tickets):
        rc, out = ticket(root, fid, edits, **kw)
        assert rc == 0, out
    return root


def apply(root, *ids):
    return dr(root, "apply", "--round", "R1", *[a for i in ids for a in ("--id", i)])


def tree(root):
    """Every file and folder of the project outside .git and .agent, with its bytes."""
    found = {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", ".agent")]
        for n in dirs:
            found[os.path.relpath(os.path.join(folder, n), root)] = None
        for n in files:
            with open(os.path.join(folder, n), "rb") as fh:
                found[os.path.relpath(os.path.join(folder, n), root)] = fh.read()
    return found


def hand(root, change):
    path = root / ".agent" / "drainclamp-project.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data["review"])
    path.write_text(json.dumps(data), encoding="utf-8")


def journal(root):
    return root / ".agent" / "review" / "R1" / "apply" / "journal.json"


def refused(name, root, said, *ids):
    before = tree(root)
    rc, out = apply(root, *ids)
    check(f"refused: {name}", rc != 0 and all(s in out for s in said) and tree(root) == before
          and "applied" not in side(root)["rounds"][0] and not journal(root).exists(), (rc, out))


def link(at, to):
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(to)], check=True, capture_output=True)
    else:
        os.symlink(to, at)


def unlink(at):
    at.rmdir() if os.name == "nt" else at.unlink()
