"""Shared helpers for the t_review*.py suites. Not a suite: the runner takes t_*.py only.

A suite sets DRAINCLAMP_HOME before it imports this. Each process gets one temporary folder of its own.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
sys.path.insert(0, str(SCRIPTS))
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
            dc_testrepo.CONFIG, "[user]\n\temail = t@example.com\n\tname = t\n"), encoding="utf-8", newline="\n")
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
    root = make_repo(name)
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
    return root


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
