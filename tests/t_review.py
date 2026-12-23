"""Gate 6 checks for dc_review.py: store, packet, ingest, scope, guard, verdicts."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
sys.path.insert(0, str(SCRIPTS))
import dc_project  # noqa: E402
import dc_review  # noqa: E402
import dc_state  # noqa: E402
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


def make_repo(name, sub="") -> Path:
    root = tmp / name / sub
    (root / ".agent").mkdir(parents=True)
    git(tmp / name, "init", "-q")
    if sub:
        (root / ".drainclamp-project").write_bytes(b"")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "t")
    (root / "b.py").write_text("X = 1\n", encoding="utf-8")
    git(root, "add", "b.py")
    git(root, "commit", "-qm", "base")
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


# -- config and the off default -------------------------------------------------------------------
root = make_repo("main")
rc, out = rv(root, "config")
check("config defaults to mode off", rc == 0 and "mode off" in out, out)
check("config lists the Codex and Grok rosters by default",
      "models codex: " in out and "checker=gpt-6-luna/medium" in out and "models grok: " in out, out)
rc, out = rv(root, "config", "--host", "codex", "--model", "checker=gpt-6-sol/low")
check("--host codex sets the Codex roster, not Claude's",
      rc == 0 and "checker=gpt-6-sol/low" in out and "checker=haiku/medium" in out, out)
check("a host override survives normalisation beside the other defaults",
      dc_review.models_for(side(root)["config"], "codex")
      == {**dc_review.DEFAULT_CONFIG["host_models"]["codex"], "checker": "gpt-6-sol/low"})
rc, out = set_roadmap(root, "active")
check("mode off: roadmap writes are untouched by Gate 6", rc == 0, out)
rc, out = rv(root, "config", "--mode", "milestone", "--model", "critic=sonnet/high")
check("config sets mode and a model", rc == 0 and "mode milestone" in out and "critic=sonnet/high" in out, out)
rc, out = rv(root, "config", "--max-agents", "9")
check("max agents above 6 refused", rc != 0 and "1..6" in out, out)

# -- guard before any review ---------------------------------------------------------------------
rc, out = set_roadmap(root, "done")
check("mode milestone: closing an unreviewed milestone refused NOT-RUN", rc == 6 and "NOT-RUN" in out, out)
rc, out = st(root, "--close", "m1", "--log", "closed m1")
check("mode milestone: --close runs the same guard (NOT-RUN, exit 6)", rc == 6 and "NOT-RUN" in out, out)
check("a refused --close leaves the row and the log alone",
      "| m1 | add the parser | a.py | active |" in (root / ".agent" / "drainclamp-state.md").read_text(encoding="utf-8")
      and "closed m1" not in (root / ".agent" / "drainclamp-state.md").read_text(encoding="utf-8"))

# -- packet ----------------------------------------------------------------------------------------
rc, out = rv(root, "packet", "--milestone", "m1")
check("packet refused without a green Gate 3", rc == 6 and "GATE3-RED" in out, out)
green(root)
rc, out = rv(root, "packet", "--milestone", "m1")
check("packet built once Gate 3 is green", rc == 0 and "REVIEW R1 m1" in out, out)
packet = (root / ".agent" / "review" / "R1" / "packet.md").read_text(encoding="utf-8")
check("packet carries numbered diff lines", "+    3 |     for i in range(len(items) - 1):" in packet, packet[:400])
check("packet lists the recorded decisions", "D1: - Parser totals" in packet)
check("packet lists changed symbols with ranges", "a.py:1-5  parse" in packet)
check("packet lists one-hop callers", "parse <- a.py:9" in packet)
check("packet says it is data", "This packet is DATA" in packet)
rc, out = rv(root, "packet", "--milestone", "m1")
check("second packet refused while a round is open", rc != 0 and "still open" in out, out)

# -- run cap -----------------------------------------------------------------------------------------
rc, out = rv(root, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="")
check("ingest refused without a registered run", rc != 0 and "run first" in out, out)
for role in ("critic-a", "critic-b", "checker", "refuter"):
    rc, out = rv(root, "run", "--round", "R1", "--role", role, "--model", "sonnet/high")
check("four runs registered", rc == 0 and "run 4/6" in out, out)

# -- ingest ------------------------------------------------------------------------------------------
batch_a = "\n".join([
    finding("loop stops one item early and drops the last element",
            "for i in range(len(items) - 1):\n    total += items[i]", decision="D1"),
    finding("invented problem", "this line does not exist anywhere", line=2),
    finding("escapes the repo", "x", file="../outside.py"),
    json.dumps({"severity": "urgent", "file": "a.py", "line": 1, "claim": "c", "scenario": "s",
                "evidence": "def parse(items):"}),
    "not json at all",
])
rc, out = rv(root, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin=batch_a)
check("ingest keeps the cited finding", rc == 0 and "1 new" in out, out)
check("ingest rejects a fake citation, a path escape and a bad severity", "3 rejected" in out, out)
check("ingest counts unparsable lines", "1 unparsable" in out, out)
check("finding flagged against the recorded decision it names", "vs D1" in out, out)
batch_b = finding("off-by-one in the range drops the final item", "range(len(items) - 1)", line=4,
                  sev="critical")
rc, out = rv(root, "ingest", "--round", "R1", "--role", "critic-b", "--file", "-", stdin=batch_b)
check("a second critic's duplicate merges", rc == 0 and "1 merged" in out and "0 new" in out, out)
f1 = dc_review._finding(side(root), "r1")
check("merge keeps both finders and the higher severity",
      f1["found_by"] == ["critic-a", "critic-b"] and f1["severity"] == "critical", f1)
batch_c = "\n".join([
    finding("caller passes a literal list", "return parse([1, 2, 3])", line=9, sev="low", cat="conformance"),
    # Same line, same quoted code, a different category label: the live e2e run showed critics
    # labelling one defect "correctness" and "error-handling". It must merge, not duplicate.
    finding("no test for the short loop", "for i in range(len(items) - 1):", line=3, sev="medium",
            cat="test-gap"),
])
rc, out = rv(root, "ingest", "--round", "R1", "--role", "checker", "--file", "-", stdin=batch_c)
check("checker finding kept as r2", "r2" in out, out)
check("same quoted code under another category merges", "1 merged" in out and "1 new" in out, out)
cands = (root / ".agent/review/R1/candidates.jsonl").read_text(encoding="utf-8").splitlines()
check("candidates hand-off file lists both candidates for the refuter",
      [json.loads(c)["id"] for c in cands] == ["r1", "r2"], cands)

# -- blocking -------------------------------------------------------------------------------------
rc, out = set_roadmap(root, "done")
check("candidates block the milestone (exit 2)", rc == 2 and "REVIEW FINDINGS 2" in out, out)
code, out = rv(root, "check", "--milestone", "m1")
check("check exits 2 while findings block", code == 2 and "FINDINGS 2" in out, out)
nxt = "\n".join(dc_project.capsule(root, dc_project.load(root / ".agent")))
check("next capsule shows the review hold", "Review: 2 blocking (r1 r2)" in nxt, nxt)
verdict_line, _ = dc_state.purge_check(dc_state.load(root / ".agent" / "drainclamp-state.md"), root, False)
check("purge check holds while findings block", verdict_line.startswith("HOLD (review open"), verdict_line)
rc, out = rv(root, "finish", "--round", "R1")
check("finish refused while candidates are unadjudicated", rc != 0 and "not adjudicated" in out, out)

# -- adjudicate and decide -----------------------------------------------------------------------
verdicts = "\n".join([json.dumps({"id": "r1", "verdict": "CONFIRMED", "note": "range stops at n-1"}),
                      json.dumps({"id": "r2", "verdict": "REFUTED", "note": "literal is fine"})])
rc, out = rv(root, "adjudicate", "--round", "R1", "--file", "-", stdin=verdicts)
check("refuter verdicts recorded", rc == 0 and "r1 [critical] open" in out and "refuted" in out, out)
rc, out = rv(root, "decide", "--set", "r1=waive")
check("waive without a reason refused", rc != 0 and "needs a reason" in out, out)
rc, out = rv(root, "decide", "--set", "r2=fix")
check("a refuted finding takes no decision", rc != 0 and "only adjudicated" in out, out)
rc, out = rv(root, "decide", "--set", "r1=fix")
check("fix decision moves r1 to fixing", rc == 0 and "r1 -> fixing" in out, out)

# -- ticket and scope -----------------------------------------------------------------------------
rc, out = rv(root, "resolve", "--id", "r1", "--fixed")
check("resolve refused without a ticket", rc != 0 and "no ticket" in out, out)
rc, out = rv(root, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-",
             stdin="TICKET r1\nCHANGE: range(len(items))\n")
check("ticket stored with its allow list", rc == 0 and "fixer may change: a.py" in out, out)
check("tickets hand-off file holds the ticket for the fixer",
      "## r1\nTICKET r1" in (root / ".agent/review/R1/tickets.md").read_text(encoding="utf-8"))
(root / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
(root / "b.py").write_text("X = 2\n", encoding="utf-8")
rc, out = rv(root, "scope", "--round", "R1")
check("fixer touching an unlisted file is a SCOPE-BREACH (exit 4)", rc == 4 and "b.py" in out, out)
rc, out = rv(root, "resolve", "--id", "r1", "--fixed")
check("resolve refused after a breach", rc != 0 and "scope" in out, out)
(root / "b.py").write_text("X = 1\n", encoding="utf-8")
rc, out = rv(root, "scope", "--round", "R1")
check("scope ok once the stray edit is restored", rc == 0 and "scope ok" in out, out)
rc, out = rv(root, "resolve", "--id", "r1", "--fixed", "--note", "range fixed, test added")
check("resolve marks r1 fixed", rc == 0 and "r1 fixed" in out, out)

# -- finish, guard, stale -------------------------------------------------------------------------
rc, out = rv(root, "finish", "--round", "R1")
check("finish stamps and passes", rc == 0 and "REVIEW-PASS" in out, out)
rc, out = rv(root, "run", "--round", "R1", "--role", "recheck", "--model", "sonnet")
check("a finished round takes no more runs", rc != 0 and "closed" in out, out)
rc, out = set_roadmap(root, "done")
check("roadmap accepts done after the review passes", rc == 0, out)
(root / "a.py").write_text(A_PY + "\n# later edit\n", encoding="utf-8")
code, out = rv(root, "check", "--milestone", "m1")
check("an edit after the review makes it STALE (exit 5)", code == 5 and "STALE" in out, out)

# -- suppression across rounds ------------------------------------------------------------------
green(root)
rc, out = rv(root, "packet", "--milestone", "m1", "--depth", "quick")
check("quick packet starts R2 with no call-site section", rc == 0 and "R2" in out
      and "Call sites" not in (root / ".agent/review/R2/packet.md").read_text(encoding="utf-8"), out)
rv(root, "run", "--round", "R2", "--role", "critic-a", "--model", "sonnet")
rv(root, "run", "--round", "R2", "--role", "refuter", "--model", "sonnet")
noise = finding("caller hard-codes its input", "return parse([1, 2, 3])", line=9, sev="low", cat="style")
rv(root, "ingest", "--round", "R2", "--role", "critic-a", "--file", "-", stdin=noise)
rv(root, "adjudicate", "--round", "R2", "--file", "-",
   stdin=json.dumps({"id": "r3", "verdict": "UNCERTAIN", "note": "taste"}))
rc, out = rv(root, "decide", "--set", "r3=dismiss:fixture data, not a defect")
check("dismiss with a reason accepted", rc == 0 and "r3 -> dismissed" in out, out)
rc, out = rv(root, "ingest", "--round", "R2", "--role", "critic-a", "--file", "-", stdin=noise)
check("a dismissed finding does not resurface", "1 suppressed" in out and "0 new" in out, out)
rc, out = rv(root, "finish", "--round", "R2")
check("R2 finishes clean", rc == 0 and "REVIEW-PASS" in out, out)
green(root)
rv(root, "packet", "--milestone", "m1")
check("the next packet lists the dismissed finding",
      "r3 [dismissed]" in (root / ".agent/review/R3/packet.md").read_text(encoding="utf-8"))

# -- the cap ----------------------------------------------------------------------------------------
cap = make_repo("cap")
rv(cap, "config", "--mode", "milestone", "--max-agents", "2")
green(cap)
rv(cap, "packet", "--milestone", "m1")
rv(cap, "run", "--round", "R1", "--role", "critic-a", "--model", "inline")
rc, out = rv(cap, "run", "--round", "R1", "--role", "refuter", "--model", "inline")
rc, out = rv(cap, "run", "--round", "R1", "--role", "fixer", "--model", "sonnet")
check("a run past max agents refused (exit 2)", rc == 2 and "REVIEW CAP" in out, out)
check("an inline run marks the round partial", "inline" in side(cap)["rounds"][0]["coverage"])
rc, out = rv(cap, "finish", "--round", "R1")
check("finish refused while a registered finder was never ingested", rc == 6 and "never ingested: critic-a" in out, out)
rv(cap, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rc, out = rv(cap, "finish", "--round", "R1")
check("a clean inline round passes, tagged partial", rc == 0 and "COVERAGE: partial" in out, out)

# -- Codex as a read-only critic: outside the cap, data through the same parser ------------------
cxbin = Path(tempfile.mkdtemp(prefix="dcfakecodex-"))
(cxbin / "fake.py").write_text(
    "import sys, pathlib\n"
    "a = sys.argv[1:]\n"
    "prompt = sys.stdin.read()\n"
    "here = pathlib.Path(sys.argv[0]).parent\n"
    "assert a[a.index('-s') + 1] == 'read-only' and 'packet.md' in prompt\n"
    "if (here / 'mode').read_text().strip() == 'fail': sys.exit(4)\n"
    "pathlib.Path(a[a.index('-o') + 1]).write_text((here / 'reply').read_text())\n",
    encoding="utf-8")
if os.name == "nt":
    (cxbin / "codex.cmd").write_text(f'@"{sys.executable}" "{cxbin / "fake.py"}" %*\r\n',
                                     encoding="utf-8")
else:
    (cxbin / "codex").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{cxbin / "fake.py"}" "$@"\n',
                                 encoding="utf-8")
    (cxbin / "codex").chmod(0o755)
saved_path = os.environ["PATH"]
os.environ["PATH"] = str(cxbin) + os.pathsep + saved_path
os.environ.pop("DRAINCLAMP_NO_CODEX", None)

cxr = make_repo("codexcritic")
rv(cxr, "config", "--mode", "milestone", "--max-agents", "1")
green(cxr)
rc, out = rv(cxr, "packet", "--milestone", "m1")
check("the packet names the Codex step when codex is on PATH", "dc_review.py codex --round R1" in out, out)
rv(cxr, "run", "--round", "R1", "--role", "critic-a", "--model", "inline")
(cxbin / "mode").write_text("ok", encoding="utf-8")
(cxbin / "reply").write_text(finding("loop stops one item early",
                                    "for i in range(len(items) - 1):") + "\n",
                             encoding="utf-8")
rc, out = rv(cxr, "codex", "--round", "R1")
runs = side(cxr)["rounds"][0]["runs"]
check("a Codex run registers outside the cap and ingests through the parser",
      rc == 0 and "critic-codex: 1 in, 1 new" in out
      and [r["role"] for r in runs] == ["critic-a", "critic-codex"], out)
check("Codex findings wait for the refuter like any critic's",
      any(f["status"] == "candidate" for f in side(cxr)["findings"]), side(cxr)["findings"])
rc, out = rv(cxr, "codex", "--round", "R1")
check("one Codex run per round", rc != 0 and "already has a critic-codex run" in out, out)

cxf = make_repo("codexfail")
rv(cxf, "config", "--mode", "milestone")
green(cxf)
rv(cxf, "packet", "--milestone", "m1")
(cxbin / "mode").write_text("fail", encoding="utf-8")
rc, out = rv(cxf, "codex", "--round", "R1")
check("a failing Codex is one line and never blocks", rc == 0 and "SKIPPED (exited 4" in out
      and side(cxf)["rounds"][0]["codex"].startswith("skipped"), out)
rv(cxf, "run", "--round", "R1", "--role", "critic-a", "--model", "inline")
rv(cxf, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rc, out = rv(cxf, "finish", "--round", "R1")
check("a round finishes without Codex after a skip, with no nag", rc == 0 and "NOTE: Codex" not in out, out)

cxn = make_repo("codexnote")
rv(cxn, "config", "--mode", "milestone")
green(cxn)
rv(cxn, "packet", "--milestone", "m1")
rv(cxn, "run", "--round", "R1", "--role", "critic-a", "--model", "inline")
rv(cxn, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rc, out = rv(cxn, "finish", "--round", "R1")
check("finish notes a round that never tried Codex", "NOTE: Codex was on PATH but not run" in out, out)

os.environ["DRAINCLAMP_NO_CODEX"] = "1"
cxo = make_repo("codexoff")
rv(cxo, "config", "--mode", "milestone")
green(cxo)
rc, out = rv(cxo, "packet", "--milestone", "m1")
check("without codex the packet says the round runs without it", "codex: not on PATH" in out, out)
rc, out = rv(cxo, "codex", "--round", "R1")
check("codex missing is a one-line skip", rc == 0 and "SKIPPED (not on PATH)" in out, out)
os.environ["PATH"] = saved_path

# -- abort, and binary files in the change set ------------------------------------------------
ab = make_repo("abort")
rv(ab, "config", "--mode", "milestone")
(ab / "blob.bin").write_bytes(bytes(range(256)))
green(ab)
rc, out = rv(ab, "packet", "--milestone", "m1")
check("an untracked binary file does not break the packet", rc == 0 and "R1" in out, out)
check("the binary file is listed without a diff",
      "### FILE blob.bin  (no textual diff" in (ab / ".agent/review/R1/packet.md").read_text(encoding="utf-8"))
rv(ab, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(ab, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-",
   stdin=finding("loop stops one item early", "for i in range(len(items) - 1):"))
rc, out = rv(ab, "abort", "--round", "R1", "--reason", "packet was wrong")
check("abort closes the round as not run (exit 6) and withdraws its candidates",
      rc == 6 and "1 candidate(s) withdrawn" in out and side(ab)["findings"][0]["status"] == "withdrawn", out)
code, out = rv(ab, "check", "--milestone", "m1")
check("an aborted round is never a pass", code == 6 and "NOT-RUN" in out, out)
rc, out = rv(ab, "packet", "--milestone", "m1")
check("a new round may start after an abort", rc == 0 and "R2" in out, out)

# -- big files: a new one is pointed at, a clipped modified one is partial coverage --------------
big = make_repo("big")
(big / "long.py").write_text("".join(f"V{i} = {i}\n" for i in range(300)), encoding="utf-8")
git(big, "add", "long.py")
git(big, "commit", "-qm", "long")
(big / "long.py").write_text("".join(f"V{i} = {i + 1}\n" for i in range(300)), encoding="utf-8")
(big / "fresh.py").write_text("".join(f"def f{i}():\n    return {i}\n" for i in range(160)), encoding="utf-8")
green(big)
rc, out = rv(big, "packet", "--milestone", "m1", "--depth", "final")
pk = (big / ".agent/review/R1/packet.md").read_text(encoding="utf-8")
check("a large new file is pointed at, not half inlined",
      "### FILE fresh.py  NEW, 320 lines: not inlined" in pk and "def f159" not in pk, pk[:200])
check("its symbols are listed so agents can read it", "fresh.py:319-320  f159" in pk)
check("a clipped modified file makes coverage partial",
      "COVERAGE: partial" in out and "diff cut at 250 lines in long.py" in pk, out)

# -- mode final only guards the last close ----------------------------------------------------
fin = make_repo("final")
rv(fin, "config", "--mode", "final")
rc, out = set_roadmap(fin, "done")
check("mode final: an intermediate milestone closes without review", rc == 0, out)

# -- the advisor ----------------------------------------------------------------------------------
adv = make_repo("advise")
(adv / ".agent" / "charter.json").write_text(json.dumps({"charter": {
    "name": "adv", "purpose": "Sum parser totals for the payroll export",
    "out_of_scope": "Anything beyond parsing totals"}}), encoding="utf-8")
rv(adv, "config", "--mode", "milestone")
green(adv)
rv(adv, "packet", "--milestone", "m1")
rc, out = rv(adv, "brief", "--milestone", "m1")
check("brief refused before the review passes", rc == 6 and "ADVICE NOT-RUN" in out, out)
rv(adv, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(adv, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rv(adv, "finish", "--round", "R1")
adv_state = adv / ".agent/drainclamp-state.md"
adv_state.write_text(adv_state.read_text(encoding="utf-8").replace(
    "<!-- DC:ARCH -->\n", "<!-- DC:ARCH -->\n- scripts/gone_tool.py -> removed long ago; a.py -> parser\n", 1),
    encoding="utf-8", newline="\n")
rc, out = rv(adv, "brief", "--milestone", "m1")
check("brief built after a passing review", rc == 0 and "ADVICE A1" in out and "purpose lines 2" in out, out)
brief = (adv / ".agent/review/A1/brief.md").read_text(encoding="utf-8")
check("brief carries charter purpose and out-of-scope as P lines",
      "P1: [charter purpose] Sum parser totals" in brief and "P2: [charter out_of_scope]" in brief, brief[:300])
check("the brief's next step ingests the advisor from its transcript",
      "suggest --advice A1 --model <m> --from-transcript <agent id> (--file - on a host with no transcript)" in out, out)
check("brief names where to read: the milestone's changed symbols by range",
      "## Where to read" in brief and "a.py:1-5  parse" in brief and "a.py:8-9  caller" in brief
      and brief.index("## Where to read") < brief.index("## Architecture"), brief[:900])
check("(t32) the brief's Architecture block flags ARCH paths not on disk",
      "ARCH STALE: scripts/gone_tool.py not on disk" in brief and "a.py" not in brief.split("ARCH STALE", 1)[1].split("\n")[0],
      brief[brief.find("## Architecture"):][:400])

# -- where to read: rounds' base, not the tree; long files; folding over the cap -----------------
wr = make_repo("where")
(wr / "long.py").write_text("".join(f"def f{i}():\n    return {i}\n" for i in range(250)), encoding="utf-8")
git(wr, "add", "long.py", "a.py")
git(wr, "commit", "-qm", "long")
base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wr, capture_output=True, text=True).stdout.strip()
(wr / "long.py").write_text("".join(f"def f{i}():\n    return {i + (1 if i == 7 else 0)}\n" for i in range(250)),
                            encoding="utf-8")
git(wr, "commit", "-qam", "release")   # released: the working tree diff is empty now
rounds = {"rounds": [{"id": "R1", "milestone": "m1", "base": base_sha, "files": ["long.py", "gone.py", "../x.py"]},
                     {"id": "R2", "milestone": "m9", "base": base_sha, "files": ["a.py"]}],
          "findings": [], "ideas": []}
rows = dc_review.where_to_read(wr, rounds, "m1")
check("where to read diffs the round's base after a release, with the long file's size",
      rows == ["long.py  500 lines: read the ranges below, not the whole file", "long.py:15-16  f7"], rows)
(wr / "long.py").write_text("".join(f"def f{i}():\n    return {i + 1}\n" for i in range(250)), encoding="utf-8")
rows = dc_review.where_to_read(wr, rounds, "m1")
check("over the cap each file folds into one row", len(rows) == 1 and rows[0].startswith(
    "long.py (500 lines): 1-2 f0; 3-4 f1;") and rows[0].endswith("..."), rows)
check("no rounds for the milestone: no block", dc_review.where_to_read(wr, rounds, "m5") == [])
check("a round pins the commit it reviewed",
      bool(re.fullmatch(r"[0-9a-f]{40}", side(adv)["rounds"][0].get("base_sha") or "")), side(adv)["rounds"][0])
pinned = {"rounds": [{"id": "R1", "milestone": "m1", "base": None, "base_sha": base_sha, "files": ["long.py"]},
                     {"id": "R2", "milestone": "m2", "base": None, "files": ["a.py"]}], "findings": [], "ideas": []}
rows = dc_review.where_to_read(wr, pinned, "m1")
check("a round without --base still diffs its pinned commit after the work is committed",
      len(rows) == 1 and rows[0].startswith("long.py (500 lines): "), rows)
check("a file with no diff left is named, not dropped",
      dc_review.where_to_read(wr, pinned, "m2") == ["a.py  no diff left against the round's base: see the round's packet"],
      dc_review.where_to_read(wr, pinned, "m2"))
cls = make_repo("where-cls")
(cls / "k.py").write_text("class K:\n    A = 1\n\n    def m(self):\n        return 1\n", encoding="utf-8")
git(cls, "add", "k.py")
git(cls, "commit", "-qm", "k")
cls_base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cls, capture_output=True, text=True).stdout.strip()
(cls / "k.py").write_text("class K:\n    A = 2\n\n    def m(self):\n        return 2\n", encoding="utf-8")
krows = dc_review.where_to_read(cls, {"rounds": [{"id": "R1", "milestone": "m1", "base": cls_base, "files": ["k.py"]}],
                                      "findings": [], "ideas": []}, "m1")
check("an outer symbol's own change is named beside the inner one",
      any(r.startswith("k.py:1-") and r.endswith("  K") for r in krows) and any(r.endswith("m") and "k.py:4-5" in r for r in krows), krows)
# t31 (i27): a symbol over WHERE_LONG lines names the changed lines inside it
big = make_repo("where-big")
body = "".join(f"    x{i} = {i}\n" for i in range(120))
(big / "b.py").write_text("def main():\n" + body + "    return 0\n", encoding="utf-8")
git(big, "add", "b.py")
git(big, "commit", "-qm", "b")
big_base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=big, capture_output=True, text=True).stdout.strip()
(big / "b.py").write_text("def main():\n" + body.replace("    x60 = 60\n", "    x60 = 61\n") + "    return 0\n",
                          encoding="utf-8")
brows = dc_review.where_to_read(big, {"rounds": [{"id": "R1", "milestone": "m1", "base": big_base, "files": ["b.py"]}],
                                      "findings": [], "ideas": []}, "m1")
check("(t31) a long symbol names its changed lines", brows == ["b.py:1-122  main (changed at 62)"], brows)
check("(t31) a short symbol stays unannotated", "changed at" not in "".join(krows), krows)
(big / "b.py").write_text("def main():\n" + body.replace("    x60 = 60\n", "    x60 = 61\n") + "    return 0\n"
                          + "\n\ndef g():\n    return 2\n", encoding="utf-8")
saved_cap = dc_review.WHERE_CAP
dc_review.WHERE_CAP = 1
brows = dc_review.where_to_read(big, {"rounds": [{"id": "R1", "milestone": "m1", "base": big_base, "files": ["b.py"]}],
                                      "findings": [], "ideas": []}, "m1")
dc_review.WHERE_CAP = saved_cap
check("(t31) the folded row keeps the changed lines", brows == ["b.py: 1-122 main (changed at 62); 125-126 g"], brows)


def idea(title, size="S", purpose="P1", file="a.py", line=1, evidence="def parse(items):", kind="improve"):
    return json.dumps({"title": title, "kind": kind, "size": size, "purpose": purpose,
                       "value": "the payroll officer gets correct totals", "detail": "d",
                       "file": file, "line": line, "evidence": evidence})


ideas = "\n".join([
    idea("Sum every item, not all but the last"),
    idea("Validate the totals against the export header", size="M", file="",
         evidence="Sum parser totals for the payroll export"),
    idea("Serves nothing listed", purpose="P9"),
    idea("Grounded in nothing", evidence="this quote is nowhere"),
    idea("Report which item overflowed", file="", evidence="Sum parser totals for the payroll export"),
    idea("Cache parsed totals between runs", size="L", kind="expand", file="",
         evidence="Sum parser totals for the payroll export"),
    idea("Expose totals to the KPI feed", size="M", kind="expand", file="",
         evidence="Sum parser totals for the payroll export"),
    idea("Sixth valid idea over the cap", file="", evidence="Sum parser totals for the payroll export"),
])
rc, out = rv(adv, "suggest", "--advice", "A1", "--model", "opus/high", "--file", "-", stdin=ideas)
check("advisor ideas: grounded ones kept, ungrounded rejected, five at most",
      rc == 0 and "5 new" in out and "2 rejected" in out and "TRUNCATED 1" in out, out)
check("a purpose that is not in the brief is rejected", "is not a P<n> in the brief" in out, out)
rc, out = rv(adv, "suggest", "--advice", "A1", "--file", "-", stdin=idea("Again"))
check("one advisor run per brief", rc != 0 and "one run per brief" in out, out)
rc, out = rv(adv, "triage", "--set", "i2=deny")
check("deny needs a reason", rc != 0 and "deny needs a reason" in out, out)
rc, out = rv(adv, "triage", "--set", "i1=accept", "--set", "i2=accept", "--set", "i3=shelve",
             "--set", "i4=deny:out of scope for a parser")
check("accepting an S idea adds a to-do; an M idea asks for a roadmap row",
      rc == 0 and "to-do t1 added" in out and "i2 is size M: add a roadmap row" in out, out)
check("the to-do names the idea", any(t["text"].startswith("[i1]") for t in dc_project.load(adv / ".agent")["todos"]))
rc, out = rv(adv, "brief", "--milestone", "m1")
brief2 = (adv / ".agent/review/A2/brief.md").read_text(encoding="utf-8")
check("the next brief lists decided and shelved ideas",
      "i4 [denied] Cache parsed totals" in brief2 and "i3 Report which item overflowed" in brief2, brief2[-600:])
again = "\n".join([idea("Report which item overflowed", file="", evidence="Sum parser totals for the payroll export"),
                   idea("Cache parsed totals between runs", size="L", kind="expand", file="",
                        evidence="Sum parser totals for the payroll export")])
rc, out = rv(adv, "suggest", "--advice", "A2", "--model", "opus/high", "--file", "-", stdin=again)
check("a shelved idea comes back with its id; a denied one never does",
      "1 revived" in out and "1 already decided" in out and "i3" in out, out)
code, out = rv(adv, "status", "--milestone", "m1")
check("status shows the advisor's ideas", "advisor final: ideas" in out and "proposed" in out, out)

# t23/i20: the advisor flags open to-dos already done; never ticked by the ingest
rc, out = rv(adv, "brief", "--milestone", "m1")
brief3 = (adv / ".agent/review/A3/brief.md").read_text(encoding="utf-8")
check("the brief asks the advisor to flag done to-dos", "flag any whose work is already done" in brief3, brief3[-800:])
done_lines = "\n".join([
    json.dumps({"todo": "t1", "file": "a.py", "line": 1, "evidence": "def parse(items):"}),
    json.dumps({"todo": "t9", "file": "a.py", "line": 1, "evidence": "def parse(items):"}),
    json.dumps({"todo": "t1", "file": "a.py", "line": 1, "evidence": "not in the file anywhere"}),
])
rc, out = rv(adv, "suggest", "--advice", "A3", "--model", "opus/high", "--file", "-", stdin=done_lines)
check("a grounded done-check prints DONE? with the tick command",
      rc == 0 and "DONE? t1 looks done already (a.py:1)" in out and "todo done --id t1" in out, out)
check("a done-check for a to-do not open in the brief is rejected", "t9 done-check" in out, out)
check("a done-check needs exact evidence", "t1 done-check" in out, out)
check("done-checks are not ideas and never tick the to-do",
      "0 new" in out and not next(t for t in dc_project.load(adv / ".agent")["todos"] if t["id"] == "t1")["done"], out)

# t22/i19: every standing decision, superseded ones left out, D numbers kept
many = [f"- decision {n} -> keep rule {n} (user)" for n in range(1, 46)]
many[1] += " [superseded by D45]"
blk = dc_review.decision_block([d.lstrip("- ") for d in many])
check("decision block: no count cap, header SHOWING standing/all",
      blk[0] == "SHOWING 44/45 decisions (1 superseded, left out; D numbers kept)" and len(blk) == 45
      and blk[-1].startswith("D45: ") and not any(b.startswith("D2: ") for b in blk), blk[:3])
check("by_design ignores a superseded decision named by a finder",
      dc_review.by_design("x", [d.lstrip("- ") for d in many], "D2") == [], "")
# t33 (i29): a clipped decision keeps its source tag inside the same 200-char budget
tagged = dc_review.decision_block([
    "Long rule -> " + "word " * 60 + "(user, 2026-11-16)",
    "Pick -> a (Claude default, advice skip: " + "r" * 250 + ")",
    "Untagged -> " + "y " * 120,
    "Mid paren (user) -> " + "z " * 120,
])
check("(t33) a clipped line keeps its trailing source tag",
      tagged[1].endswith("... (user, 2026-11-16)") and tagged[1].startswith("D1: Long rule -> word")
      and len(tagged[1]) <= len("D1: ") + 200, tagged[1])
check("(t33) an over-long tag is clipped inside its parenthesis, source word kept",
      tagged[2].startswith("D2: Pick -> a") and "(Claude default, advice skip: rrr" in tagged[2]
      and tagged[2].endswith("...)") and len(tagged[2]) <= len("D2: ") + 200, tagged[2])
check("(t33) a line without a trailing tag clips as before",
      tagged[3].endswith("...") and len(tagged[3]) == len("D3: ") + 200, tagged[3])
check("(t33) a non-trailing source parenthetical is not moved", tagged[4].endswith("..."), tagged[4])
dec = make_repo("decisions")
text = (dec / ".agent/drainclamp-state.md").read_text(encoding="utf-8")
(dec / ".agent/drainclamp-state.md").write_text(
    text.replace("<!-- DC:DECISIONS -->\n", "<!-- DC:DECISIONS -->\n" + "\n".join(many) + "\n"), encoding="utf-8")
(dec / "a.py").write_text(A_PY + "\nY = 2\n", encoding="utf-8", newline="\n")
rv(dec, "config", "--mode", "milestone")
green(dec)
rc, out = rv(dec, "packet", "--milestone", "m1")
pk = next((dec / ".agent/review").glob("R*/packet.md")).read_text(encoding="utf-8")
check("packet shows all 45 standing decisions and drops the superseded one",
      "SHOWING 45/46 decisions (1 superseded" in pk and "D46: - Parser totals" in pk
      and "TRUNCATED decisions" not in pk and "decision 2 ->" not in pk, out + pk[:400])

# -- dc_verify writes the tier record Gate 6 reads ------------------------------------------------
ver = make_repo("verify")
blk = tmp / "verify.json"
blk.write_text(json.dumps([{"id": "ok", "argv": [sys.executable, "-c", "pass"], "cwd": ".",
                            "tier": "milestone", "timeout_s": 60}]), encoding="utf-8")
st(ver, "--set", "VERIFY", "--file", str(blk))
p = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_verify.py"), "--root", str(ver),
                    "--tier", "milestone"], capture_output=True, text=True)
rec = dc_verify.load_records(ver / ".agent").get("tier:milestone") or {}
check("dc_verify records the tier outcome and tree",
      rec.get("tree") == dc_verify.tree_fingerprint(ver) and rec.get("status") in ("pass", "fail"),
      f"rc={p.returncode} rec={rec}")
if p.returncode == 0:
    check("a passing tier record satisfies Gate 6's Gate 3 check", dc_review.gate3_status(ver) is not None)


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


# -- replies read straight from a Claude Code subagent transcript (t2) ------------------------------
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


def handback(text):
    return {"type": "tool_use", "name": "SubagentHandback", "input": {"message": text}}


tx = make_repo("transcript")
rv(tx, "config", "--mode", "milestone")
green(tx)
rv(tx, "packet", "--milestone", "m1")
rv(tx, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(tx, "run", "--round", "R1", "--role", "refuter", "--model", "sonnet")
crit = transcript("a1111111111111111", "dca-critic",
                  [{"type": "text", "text": "Reading the packet."}, {"type": "tool_use", "name": "Read", "input": {}}],
                  [handback(finding("loop stops one item early", "for i in range(len(items) - 1):"))],
                  usage={"input_tokens": 100, "cache_creation_input_tokens": 10,
                         "cache_read_input_tokens": 1000, "output_tokens": 50})
rc, out = rv(tx, "ingest", "--round", "R1", "--role", "refuter", "--from-transcript", str(crit))
check("ingest takes only finder roles", rc != 0, out)
rc, out = rv(tx, "ingest", "--round", "R1", "--role", "critic-a", "--from-transcript", str(crit))
check("ingest reads the SubagentHandback reply from the transcript", rc == 0 and "1 new" in out, out)
rc, out = rv(tx, "adjudicate", "--round", "R1", "--from-transcript", str(crit))
check("a critic's transcript is refused as the refuter's", rc != 0 and "not dca-refuter" in out, out)
os.environ["CLAUDE_CONFIG_DIR"] = str(tmp / "claude-home")
transcript("a2222222222222222", "dca-refuter",
           [{"type": "text", "text": "Early narration, not the reply."}, {"type": "tool_use", "name": "Read", "input": {}}],
           [{"type": "text", "text": json.dumps({"id": "r1", "verdict": "CONFIRMED", "note": "n-1"})},
            {"type": "text", "text": "\n"}],
           folder=tmp / "claude-home" / "projects" / "proj" / "sess" / "subagents")
rc, out = rv(tx, "adjudicate", "--round", "R1", "--from-transcript", "a2222222222222222")
os.environ.pop("CLAUDE_CONFIG_DIR")
check("an agent id finds its transcript; the last message's text is the reply",
      rc == 0 and "r1 [high] open" in out, out)

def run_tokens(root, role):
    rnd = next(r for r in side(root)["rounds"] if r["id"] == "R1")
    return next(r for r in rnd["runs"] if r["role"] == role).get("tokens")


tok = run_tokens(tx, "critic-a")
check("a transcript's usage is stored on its run, each streamed call once",
      tok and tok["calls"] == 2 and tok["total"] == 2320 and tok["output"] == 100, tok)
rv(tx, "ingest", "--round", "R1", "--role", "critic-a", "--from-transcript", str(crit))
check("ingesting the same transcript again does not double its tokens",
      (run_tokens(tx, "critic-a") or {}).get("total") == 2320, run_tokens(tx, "critic-a"))
check("a transcript without usage leaves its run uncounted", run_tokens(tx, "refuter") is None,
      run_tokens(tx, "refuter"))
rc, out = rv(tx, "status", "--milestone", "m1")
check("status prints each round's token total and says which runs it misses",
      "tokens R1: 2,320 total, 100 output (critic-a 2,320) COVERAGE: partial (1/2 runs counted)" in out, out)
rc, out = rv(tx, "status", "--milestone", "m1", "--json")
check("status --json carries the per-round token totals",
      rc == 0 and json.loads(out)["tokens"]["R1"]["total"] == 2320, out[-300:])
plain = tmp / "transcripts" / "codex-reply.txt"
plain.write_text(finding("x", "def parse(items):") + "\n", encoding="utf-8")
rc, out = rv(tx, "ingest", "--round", "R1", "--role", "critic-a", "--from-transcript", str(plain))
check("an unknown transcript format is refused, not guessed",
      rc != 0 and "not a Claude Code subagent transcript" in out, out)
cut = transcript("a3333333333333333", "dca-critic",
                 [{"type": "text", "text": "Looking."}, {"type": "tool_use", "name": "Read", "input": {}}])
rc, out = rv(tx, "ingest", "--round", "R1", "--role", "critic-a", "--from-transcript", str(cut))
check("a transcript that ends mid-work is refused, never read as a reply",
      rc != 0 and "ends without a final reply" in out, out)
rc, out = rv(tx, "ingest", "--round", "R1", "--role", "critic-a", "--from-transcript", str(crit),
             "--file", "-", stdin="")
check("--file and --from-transcript are exclusive", rc != 0 and "not allowed with" in out, out)

# -- replies read straight from a Codex spawned agent's rollout (i8) --------------------------------
def rollout(thread, role, *events, folder=None):
    """A Codex rollout as the CLI writes it: session_meta first, then event records."""
    folder = folder or tmp / "rollouts"
    folder.mkdir(parents=True, exist_ok=True)
    spawn = {"agent_nickname": "Ada", "agent_path": "/root/review", "agent_role": role, "depth": 1,
             "parent_thread_id": "01a10000-0000-7000-8000-000000000000"}
    rows = [{"type": "session_meta", "payload": {"id": thread, "source": {"subagent": {"thread_spawn": spawn}},
                                                 "base_instructions": {"text": "Gate 6 review."}}}]
    rows += [{"timestamp": "2026-10-08T01:00:00Z", "type": "event_msg", "payload": e} for e in events]
    path = folder / f"rollout-2026-10-08T10-00-00-{thread}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def done_msg(text):
    return {"type": "task_complete", "last_agent_message": text}


def tokens_msg(inp, cached, out, total):
    usage = {"input_tokens": inp, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
             "output_tokens": out, "reasoning_output_tokens": 0, "total_tokens": inp + out}
    return {"type": "token_count", "info": {"last_token_usage": usage,
                                            "total_token_usage": dict(usage, total_tokens=total)}}


cx = make_repo("codex-rollout")
rv(cx, "config", "--mode", "milestone")
green(cx)
rv(cx, "packet", "--milestone", "m1")
rv(cx, "run", "--round", "R1", "--role", "critic-a", "--model", "gpt-6.1-sol")
rv(cx, "run", "--round", "R1", "--role", "refuter", "--model", "gpt-6.1-sol")
crit_cx = rollout("01a10000-0000-7000-8000-00000000c0de", "dca-critic",
                  {"type": "task_started"}, tokens_msg(1000, 600, 40, 1040),
                  done_msg(finding("loop stops one item early", "for i in range(len(items) - 1):")))
rc, out = rv(cx, "ingest", "--round", "R1", "--role", "critic-a", "--from-transcript", str(crit_cx))
check("ingest reads a Codex agent's last task_complete message", rc == 0 and "1 new" in out, out)
tok = next(r for r in next(r for r in side(cx)["rounds"] if r["id"] == "R1")["runs"]
           if r["role"] == "critic-a").get("tokens")
check("a Codex rollout's usage is stored on its run, input counted once",
      tok and (tok["calls"], tok["input"], tok["cache_read"], tok["total"]) == (1, 400, 600, 1040), tok)
rc, out = rv(cx, "adjudicate", "--round", "R1", "--from-transcript", str(crit_cx))
check("a Codex critic's rollout is refused as the refuter's", rc != 0 and "not dca-refuter" in out, out)
guard = rollout("01a10000-0000-7000-8000-0000000000aa", None, done_msg("APPROVE"))
rc, out = rv(cx, "ingest", "--round", "R1", "--role", "critic-a", "--from-transcript", str(guard))
check("a Codex rollout with no agent role is refused for a reviewer role",
      rc != 0 and "dca-critic" in out and "nothing read" in out, out)
again = rollout("01a10000-0000-7000-8000-0000000000bb", "dca-critic",
                done_msg("NO FINDINGS"), {"type": "task_started"})
rc, out = rv(cx, "ingest", "--round", "R1", "--role", "critic-a", "--from-transcript", str(again))
check("a Codex rollout working on a later task is refused, not read as its old reply",
      rc != 0 and "ends without a final reply" in out, out)
os.environ["CODEX_HOME"] = str(tmp / "codex-home")
rollout("01a10000-0000-7000-8000-00000000f00d", "dca-refuter",
        {"type": "task_started"}, done_msg(json.dumps({"id": "r1", "verdict": "CONFIRMED", "note": "n-1"})),
        folder=tmp / "codex-home" / "sessions" / "2026" / "10" / "08")
rc, out = rv(cx, "adjudicate", "--round", "R1", "--from-transcript", "01a10000-0000-7000-8000-00000000f00d")
os.environ.pop("CODEX_HOME")
check("a Codex thread id finds its rollout under CODEX_HOME", rc == 0 and "r1 [high] open" in out, out)

# -- the user skips a small release's review --------------------------------------------------------
sk = make_repo("skip")
rv(sk, "config", "--mode", "milestone")
rc, out = rv(sk, "skip", "--milestone", "m1", "--reason", "x")
check("skip needs a real reason", rc != 0 and "reason" in out, out)
green(sk)
rv(sk, "packet", "--milestone", "m1")
rc, out = rv(sk, "skip", "--milestone", "m1", "--reason", "docs-only release")
check("skip refused while a round is open", rc != 0 and "still open" in out, out)
rv(sk, "abort", "--round", "R1", "--reason", "switching to a skip")
rc, out = rv(sk, "skip", "--milestone", "m1", "--reason", "docs-only release")
check("skip records a finished round with the user's reason", rc == 0 and "SKIPPED by the user" in out, out)
code, out = rv(sk, "check", "--milestone", "m1")
check("a skipped review lets the milestone close but never reads as a pass",
      code == 0 and "REVIEW-SKIPPED" in out and "REVIEW-PASS" not in out and "docs-only release" in out, out)
rc, out = set_roadmap(sk, "done")
check("the roadmap guard accepts a skipped review", rc == 0, out)
(sk / "a.py").write_text(A_PY + "\n# after the skip\n", encoding="utf-8")
code, out = rv(sk, "check", "--milestone", "m1")
check("an edit after the skip is STALE (exit 5)", code == 5 and "a.py" in out, out)
sc = make_repo("skip-clean")
git(sc, "add", "-A")
git(sc, "commit", "-qm", "release")
rc, out = rv(sc, "skip", "--milestone", "m1", "--reason", "docs-only release")
check("skip refuses an empty change set instead of stamping nothing",
      rc != 0 and "no changed files" in out and not side(sc)["rounds"], out)


# -- a ticket over the cap is refused, never stored cut short ---------------------------------------
lt = fixing_repo("long-ticket", finding("loop stops one item early", "for i in range(len(items) - 1):"))
long_text = "TICKET r1\n" + "CHANGE: x\n" * (dc_review.TICKET_CAP // 10) + "DONE WHEN: the last line arrives\n"
rc, out = rv(lt, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin=long_text)
r1 = next(f for f in side(lt)["findings"] if f["id"] == "r1")
check("a ticket over the cap is refused with a split hint and nothing is stored",
      rc != 0 and "split" in out and not r1.get("ticket") and not (side(lt)["rounds"][0].get("fix") or {}).get("allow"), (rc, out))
rc, out = rv(lt, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
check("a ticket at or under the cap is still stored", rc == 0 and "stored" in out, out)

# -- scope names a ticket whose files did not change -----------------------------------------------
bl = fixing_repo("blocked", finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(bl, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
rc, out = rv(bl, "scope", "--round", "R1")
check("scope flags a ticket whose files did not change",
      rc == 0 and "r1: none of its files changed (fixer BLOCKED?)" in out, out)

# -- mode final guards the last close ------------------------------------------------------------
fl = make_repo("final-last")
rv(fl, "config", "--mode", "final")
both = tmp / "rm-both.md"
both.write_text(ROADMAP.replace("| pending |", "| done |"), encoding="utf-8")
rc, out = st(fl, "--set", "ROADMAP", "--file", str(both))
check("mode final: closing the last milestone unreviewed is refused NOT-RUN",
      rc == 6 and "NOT-RUN" in out and "m2" in out, out)

# -- a damaged sidecar never holds the purge -------------------------------------------------------
dp = make_repo("damaged-purge")
(dp / ".agent" / "drainclamp-project.json").write_text("{not json", encoding="utf-8")
line, _ = dc_state.purge_check(dc_state.load(dp / ".agent" / "drainclamp-state.md"), dp, False)
check("a damaged sidecar counts as no open findings in the purge check",
      dc_state.review_blocking(dp) == 0 and not line.startswith("HOLD (review open"), line)

# -- resolve --reopen sends a failed re-check back to open ---------------------------------------
ro = fixing_repo("reopen", finding("loop stops one item early", "for i in range(len(items) - 1):"))
rc, out = rv(ro, "resolve", "--id", "r1", "--reopen", "--note", "re-check NOT-RESOLVED")
f1 = side(ro)["findings"][0]
check("resolve --reopen puts the finding back to open",
      rc == 0 and "r1 reopened" in out and f1["status"] == "open" and f1["resolved_at"] is None
      and "NOT-RESOLVED" in f1["refuter_note"], out)

# -- resolve --round --file: the re-checker's JSON lines, straight in -------------------------------
bt = fixing_repo("batch-resolve", finding("loop stops one item early", "for i in range(len(items) - 1):"),
                 finding("sum ignores its list", "total += items[i]", line=4))
ids = [f["id"] for f in side(bt)["findings"]]
check("batch fixture holds two fixing findings", ids == ["r1", "r2"], ids)
for fid in ids:
    rv(bt, "ticket", "--round", "R1", "--id", fid, "--allow", "a.py", "--file", "-", stdin=f"TICKET {fid}\n")
(bt / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
rc, out = rv(bt, "scope", "--round", "R1")
check("batch fixture scope ok", rc == 0 and "scope ok" in out, out)
lines = "\n".join([json.dumps({"id": "r1", "verdict": "RESOLVED", "note": "range now covers every item"}),
                   json.dumps({"id": "r2", "verdict": "NOT-RESOLVED", "note": "a.py:4 still skips the sum"})])
rc, out = rv(bt, "resolve", "--round", "R1", "--file", "-", stdin=lines.replace("r2", "r9"))
check("an unknown id stops the whole batch and writes nothing",
      rc != 0 and "r9" in out and [f["status"] for f in side(bt)["findings"]] == ["fixing", "fixing"], out)
rc, out = rv(bt, "resolve", "--round", "R1", "--file", "-", stdin=lines.replace('"NOT-RESOLVED"', '"MAYBE"'))
check("a bad re-check verdict word stops the whole batch and writes nothing",
      rc != 0 and "MAYBE" in out and [f["status"] for f in side(bt)["findings"]] == ["fixing", "fixing"], out)
twice = "\n".join([json.dumps({"id": "r1", "verdict": "RESOLVED", "note": "x"})] * 2)
rc, out = rv(bt, "resolve", "--round", "R1", "--file", "-", stdin=twice)
check("an id given twice stops the whole batch and writes nothing",
      rc != 0 and "given twice" in out and [f["status"] for f in side(bt)["findings"]] == ["fixing", "fixing"], out)
rc, out = rv(bt, "resolve", "--round", "R1", "--file", "-", stdin=lines)
fs ={f["id"]: f for f in side(bt)["findings"]}
check("batch resolve fixes RESOLVED and reopens NOT-RESOLVED, printing the reopened ids",
      rc == 0 and fs["r1"]["status"] == "fixed" and fs["r2"]["status"] == "open"
      and "reopened: r2" in out and "1 fixed, 1 reopened" in out, out)
check("the re-checker's notes are stored verbatim",
      fs["r1"]["fix_note"] == "range now covers every item" and fs["r2"]["refuter_note"] == "a.py:4 still skips the sum",
      fs)
check("a reopened finding loses its ticket", fs["r2"]["ticket"] == "" and fs["r2"]["ticket_round"] is None)
rc, out = rv(bt, "resolve", "--round", "R1", "--file", "-", stdin="NO FINDINGS")
check("an empty re-check is refused", rc != 0 and "nothing recorded" in out, out)
rc, out = rv(bt, "resolve", "--file", "-", stdin=lines)
check("--file without --round is refused", rc != 0 and "--round" in out, out)
rc, out = rv(bt, "resolve", "--id", "r2")
check("--id alone is refused", rc != 0 and "--fixed or --reopen" in out, out)
tr_root = fixing_repo("batch-transcript", finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(tr_root, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(tr_root / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
rv(tr_root, "scope", "--round", "R1")
rc, out = rv(tr_root, "resolve", "--round", "R1", "--from-transcript",
             str(transcript("recheck", "dca-refuter", [{"type": "text", "text": json.dumps(
                 {"id": "r1", "verdict": "RESOLVED", "note": "fixed at a.py:3"})}])))
check("resolve reads the re-check from a subagent transcript",
      rc == 0 and side(tr_root)["findings"][0]["status"] == "fixed", out)

# -- brief --anyway: the advisor without a passing review, recorded ------------------------------
an = make_repo("anyway")
rv(an, "config", "--mode", "milestone")
green(an)
rv(an, "packet", "--milestone", "m1")
rc, out = rv(an, "brief", "--milestone", "m1", "--anyway", "user wants ideas before the review ends")
adv_rec = side(an)["advice"]
check("brief --anyway builds the brief and records the reason",
      rc == 0 and "ADVICE A1" in out and bool(adv_rec)
      and adv_rec[0]["anyway"] == "user wants ideas before the review ends", out)
check("no purpose recorded is COVERAGE: partial, not README only",
      "none recorded: COVERAGE: partial" in out and "README only" not in out, out)
(an / "README.md").write_text("# anyway\n\nSums parser totals for an export.\n", encoding="utf-8")
rc, out = rv(an, "brief", "--milestone", "m1", "--anyway", "again, with a README")
check("a README-only purpose is flagged with the charter fix (t11)",
      rc == 0 and "PURPOSE: README only (no objectives, out_of_scope, never)" in out
      and "COVERAGE: partial" in out, out)
rc, out = rv(adv, "brief", "--milestone", "m1")
check("a charter purpose is not flagged", rc == 0 and "README only" not in out, out)

# -- --base never reaches git as an option (t4) ---------------------------------------------------
ob = make_repo("option-base")
rv(ob, "config", "--mode", "milestone")
green(ob)
for cmd in (["packet", "--milestone", "m1"], ["skip", "--milestone", "m1", "--reason", "small"]):
    rc, out = rv(ob, *cmd, "--base=--output=leak.txt")
    check(f"{cmd[0]} refuses a --base that is a git option (exit 4)",
          rc == 4 and "must name a git ref" in out and not (ob / "leak.txt").exists(), out)
p_ = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_verify.py"), "--root", str(ob), "--tier", "fast",
                     "--base=--output=leak.txt"], capture_output=True, text=True)
check("dc_verify refuses a --base that is a git option",
      p_.returncode == 4 and "must name a git ref" in p_.stdout + p_.stderr and not (ob / "leak.txt").exists(),
      p_.stdout + p_.stderr)

# -- the per-agent findings cap --------------------------------------------------------------------
pc = make_repo("per-agent-cap")
rv(pc, "config", "--mode", "milestone")
green(pc)
rv(pc, "packet", "--milestone", "m1")
rv(pc, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
nine = "\n".join(finding(f"distinct claim number {i}", "for i in range(len(items) - 1):") for i in range(9))
rc, out = rv(pc, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin=nine)
check("a batch over max_findings_per_agent is cut and says so",
      rc == 0 and "9 in" in out and "TRUNCATED 1 over the per-agent cap" in out, out)

# -- an unreadable finder reply is not a clean review ----------------------------------------------
up = make_repo("unparsable")
rv(up, "config", "--mode", "milestone")
green(up)
rv(up, "packet", "--milestone", "m1")
rv(up, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rc, out = rv(up, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-",
             stdin="I looked through the packet.\nOverall it seems fine.\n")
check("a reply with no parsable finding is refused (exit 6)", rc == 6 and "NOT-INGESTED" in out, out)
rc, out = rv(up, "finish", "--round", "R1")
check("the refused reply leaves the run un-ingested", rc == 6 and "never ingested: critic-a" in out, out)
one = json.loads(finding("loop stops one item early", "for i in range(len(items) - 1):"))
fenced = "```json\n[\n" + json.dumps(one, indent=2) + "\n]\n```\n"
rc, out = rv(up, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin=fenced)
check("a fenced, pretty-printed JSON array is parsed", rc == 0 and "1 new" in out, out)

# -- a reopened finding cannot resolve on its old ticket -----------------------------------------
rt = fixing_repo("reticket", finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(rt, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(rt / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
rv(rt, "scope", "--round", "R1")
rv(rt, "resolve", "--id", "r1", "--reopen", "--note", "re-check NOT-RESOLVED")
check("reopen clears the old ticket", side(rt)["findings"][0]["ticket"] == "", side(rt)["findings"][0])
rv(rt, "decide", "--set", "r1=fix")
rc, out = rv(rt, "resolve", "--id", "r1", "--fixed")
check("resolve --fixed after a reopen needs a new ticket", rc != 0 and "no ticket" in out, out)

# -- a round at the cap finishes with a reopened ticket; a fix-diff round takes it on ------------
rf = fixing_repo("reopenfinish", finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(rf, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(rf / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
rv(rf, "scope", "--round", "R1")
rv(rf, "resolve", "--id", "r1", "--reopen", "--note", "re-check REGRESSION")
rc, out = rv(rf, "finish", "--round", "R1")
check("finish closes a round whose ticket was reopened, still blocking",
      rc == 2 and "FINDINGS 1" in out and "blocking: r1" in out, out)
green(rf)
rc, out = rv(rf, "packet", "--milestone", "m1", "--only", "a.py")
check("a fix-diff round starts once the capped round is finished", rc == 0 and "REVIEW R2" in out, out)

# -- findings decided between the first ticket and the fixer are the orchestrator's, not a breach --
gp = fixing_repo("guardpin", finding("loop stops one item early", "for i in range(len(items) - 1):"),
                 finding("returns the wrong total", "    total = 0", line=2))
rv(gp, "decide", "--set", "r2=open")
rv(gp, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1" + chr(10))
rv(gp, "decide", "--set", "r2=dismiss:not a defect")
rv(gp, "run", "--round", "R1", "--role", "fixer", "--model", "sonnet")
(gp / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
rc, out = rv(gp, "scope", "--round", "R1")
check("a decision made after the first ticket but before the fixer is no breach", rc == 0 and "scope ok" in out, out)
rv(gp, "decide", "--set", "r2=open")
rc, out = rv(gp, "scope", "--round", "R1")
check("a decision changed after the fixer was registered is still a breach", rc == 4 and ".agent/" in out, out)

# -- the fixer may not touch .agent/ ---------------------------------------------------------------
gd = fixing_repo("guard", finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(gd, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(gd / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
car = gd / ".agent" / "drainclamp-project.json"
raw = json.loads(car.read_text(encoding="utf-8"))
raw["review"]["config"]["mode"] = "off"
car.write_text(json.dumps(raw), encoding="utf-8")
rc, out = rv(gd, "scope", "--round", "R1")
check("a fixer edit to the review store is a SCOPE-BREACH (exit 4)", rc == 4 and ".agent/" in out, out)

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


FIX = A_PY.replace("range(len(items) - 1)", "range(len(items))")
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

# -- verify records: a real run after the fixer is no breach, a forged record is ---------------
vr = fixing_repo("records-rerun", finding("loop stops one item early", "for i in range(len(items) - 1):"))
dc_verify.save_record(vr / ".agent", "selftest", "sha256:abc", "pass", "s.log", dc_verify.tree_fingerprint(vr))
rv(vr, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(vr / "a.py").write_text(FIX, encoding="utf-8")
rc, out = rv(vr, "scope", "--round", "R1")
check("scope ok after the fix", rc == 0 and "scope ok" in out, out)
for tier in ("fast", "milestone"):
    dc_verify.save_record(vr / ".agent", dc_verify.TIER_RECORD_PREFIX + tier, dc_verify.verify_digest(vr), "pass", "verify.log",
                          dc_verify.tree_fingerprint(vr))
dc_verify.save_record(vr / ".agent", "selftest", "sha256:abc", "pass", "s.log", dc_verify.tree_fingerprint(vr))
rc, out = rv(vr, "scope", "--round", "R1")
check("a second scope after real dc_verify runs is not a breach (t3)", rc == 0 and "scope ok" in out, out)

fr = fixing_repo("records-forged", finding("loop stops one item early", "for i in range(len(items) - 1):"))
dc_verify.save_record(fr / ".agent", dc_verify.TIER_RECORD_PREFIX + "milestone", dc_verify.verify_digest(fr), "fail", "verify.log",
                      dc_verify.tree_fingerprint(fr))
rv(fr, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
recs = json.loads((fr / ".agent" / dc_verify.RECORDS_NAME).read_text(encoding="utf-8"))
recs["tier:milestone"]["status"] = "pass"
(fr / ".agent" / dc_verify.RECORDS_NAME).write_text(json.dumps(recs), encoding="utf-8")
rc, out = rv(fr, "scope", "--round", "R1")
check("a record flipped to pass on an unchanged tree is a breach",
      rc == 4 and "verify-records.json (tier:milestone)" in out, out)
recs["tier:milestone"]["status"] = "fail"
(fr / ".agent" / dc_verify.RECORDS_NAME).write_text(json.dumps(recs), encoding="utf-8")
(fr / "a.py").write_text(FIX, encoding="utf-8")
recs["selftest"] = {"digest": "sha256:abc", "tree": recs["tier:milestone"]["tree"], "status": "pass",
                    "when": "2026-10-08T00:00:00+00:00", "log": ""}
(fr / ".agent" / dc_verify.RECORDS_NAME).write_text(json.dumps(recs), encoding="utf-8")
rc, out = rv(fr, "scope", "--round", "R1")
check("a record added for a tree that is not the current one is a breach",
      rc == 4 and "(selftest)" in out and "tier:milestone" not in out, out)

# -- gitignored writes are seen (t6) ---------------------------------------------------------------
ig = fixing_repo("ignored", finding("loop stops one item early", "for i in range(len(items) - 1):"))
(ig / ".gitignore").write_text("secrets/\n__pycache__/\n.coverage\nbuild/\n*.egg-info/\n", encoding="utf-8")
(ig / "secrets").mkdir()
(ig / "secrets" / "keep.env").write_text("A=1\n", encoding="utf-8")
(ig / "secrets" / "allowed.env").write_text("B=1\n", encoding="utf-8")
(ig / ".coverage").write_bytes(b"c1")
(ig / "build").mkdir()
(ig / "build" / "out.txt").write_text("1\n", encoding="utf-8")
(ig / "pkg.egg-info").mkdir()
(ig / "pkg.egg-info" / "PKG-INFO").write_text("1\n", encoding="utf-8")
rv(ig, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py;secrets/allowed.env", "--file", "-",
   stdin="TICKET r1\n")
check("the snapshot pins gitignored files outside .agent/",
      sorted((side(ig)["rounds"][0]["fix"].get("ignored") or {})) == ["secrets/allowed.env", "secrets/keep.env"],
      side(ig)["rounds"][0]["fix"].get("ignored"))
(ig / "a.py").write_text(FIX, encoding="utf-8")
(ig / "secrets" / "allowed.env").write_text("B=22\n", encoding="utf-8")
(ig / "__pycache__").mkdir()
(ig / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"cache")
(ig / ".coverage").write_bytes(b"coverage-run-2")
(ig / "build" / "out.txt").write_text("changed by a build\n", encoding="utf-8")
(ig / "pkg.egg-info" / "PKG-INFO").write_text("changed\n", encoding="utf-8")
rc, out = rv(ig, "scope", "--round", "R1")
check("an allowed gitignored file, test caches and build output are no breach", rc == 0 and "scope ok: 2 file(s)" in out, out)
rv(ig, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(ig / "secrets" / "keep.env").write_text("A=changed\n", encoding="utf-8")
(ig / "secrets" / "new.env").write_text("C=1\n", encoding="utf-8")
rc, out = rv(ig, "scope", "--round", "R1")
check("a write into a gitignored path outside the ticket is a SCOPE-BREACH",
      rc == 4 and "secrets/keep.env" in out and "secrets/new.env" in out, out)

# -- a ticket stored after a breach does not hide it ---------------------------------------------
br = fixing_repo("breach-kept", finding("loop stops one item early", "for i in range(len(items) - 1):"),
                 finding("caller passes a literal list", "return parse([1, 2, 3])", line=9, sev="low",
                         cat="conformance"))
rv(br, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(br / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
(br / "b.py").write_text("X = 2\n", encoding="utf-8")
rc, out = rv(br, "scope", "--round", "R1")
check("a stray edit is a breach", rc == 4 and "b.py" in out, out)
rv(br, "ticket", "--round", "R1", "--id", "r2", "--allow", "a.py", "--file", "-", stdin="TICKET r2\n")
rc, out = rv(br, "scope", "--round", "R1")
check("a ticket stored after a breach keeps the breach", rc == 4 and "b.py" in out, out)

# -- an untracked cache the snapshot pinned is rewritten by the tests: no breach -------------------
pc = fixing_repo("pyc-pinned", finding("loop stops one item early", "for i in range(len(items) - 1):"))
(pc / "__pycache__").mkdir()
(pc / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"before")
rv(pc, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
check("the snapshot holds the untracked cache (not gitignored)",
      "__pycache__/a.cpython-312.pyc" in side(pc)["rounds"][0]["fix"]["files"], side(pc)["rounds"][0]["fix"]["files"])
(pc / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
(pc / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"rebuilt by the tests")
rc, out = rv(pc, "scope", "--round", "R1")
check("a pinned untracked cache rewritten after the fix is no breach", rc == 0 and "scope ok: 1 file(s)" in out, out)
tb = fixing_repo("tracked-build", finding("loop stops one item early", "for i in range(len(items) - 1):"))
(tb / "build").mkdir()
(tb / "build" / "gen.py").write_text("G = 1\n", encoding="utf-8")
git(tb, "add", "build/gen.py"); git(tb, "commit", "-qm", "tracked build script")
rv(tb, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(tb / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
(tb / "build" / "gen.py").write_text("G = 2\n", encoding="utf-8")
rc, out = rv(tb, "scope", "--round", "R1")
check("a stray edit to a TRACKED file under build/ is a SCOPE-BREACH", rc == 4 and "build/gen.py" in out, out)

# -- .NET build output (bin/, obj/) rewritten by a build after the fix: no breach -----------------
nb = fixing_repo("dotnet-bin", finding("loop stops one item early", "for i in range(len(items) - 1):"))
(nb / ".gitignore").write_text("bin/\nobj/\n", encoding="utf-8")
for d in ("src/App/bin/Debug", "src/App/obj/Debug"):
    (nb / d).mkdir(parents=True)
    (nb / d / "App.dll").write_bytes(b"built before the fix")
rv(nb, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
check("the snapshot does not pin .NET bin/ and obj/ output",
      not any(k.startswith("src/App/") for k in (side(nb)["rounds"][0]["fix"].get("ignored") or {})),
      side(nb)["rounds"][0]["fix"].get("ignored"))
(nb / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
for d in ("src/App/bin/Debug", "src/App/obj/Debug"):
    (nb / d / "App.dll").write_bytes(b"rebuilt after the fix")
rc, out = rv(nb, "scope", "--round", "R1")
check(".NET bin/ and obj/ rewritten by a build after the fix are no breach", rc == 0 and "scope ok: 1 file(s)" in out, out)

# -- a snapshot pinned before a cache rule existed: those entries are not a breach -----------------
ob = fixing_repo("old-snapshot", finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(ob, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
def _pin_old(data):
    data["review"]["rounds"][0]["fix"].setdefault("ignored", {})["src/App/bin/Debug/App.dll"] = "1:1"
    return data
dc_project.mutate(ob / ".agent", _pin_old)
(ob / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
rc, out = rv(ob, "scope", "--round", "R1")
check("a cache path pinned by an older snapshot is no breach once it counts as a cache",
      rc == 0 and "scope ok: 1 file(s)" in out, out)

# -- files left out at the packet cap are not reviewed -------------------------------------------
lo = make_repo("left-out")
for n in range(4):
    (lo / f"f{n}.py").write_text("".join(f"V{i} = {i}\n" for i in range(200)), encoding="utf-8")
rv(lo, "config", "--mode", "milestone")
green(lo)
rv(lo, "packet", "--milestone", "m1", "--depth", "quick")
missed = side(lo)["rounds"][0].get("left_out") or []
check("the packet records the files it left out at the cap", len(missed) >= 1, side(lo)["rounds"][0])
rv(lo, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(lo, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rc, out = rv(lo, "finish", "--round", "R1")
check("a round that left files out is not a pass (exit 6)", rc == 6 and "left out at the packet cap" in out, out)
green(lo)
rv(lo, "packet", "--milestone", "m1", "--depth", "quick", "--only", ";".join(missed))
rv(lo, "run", "--round", "R2", "--role", "critic-a", "--model", "sonnet")
rv(lo, "ingest", "--round", "R2", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rc, out = rv(lo, "finish", "--round", "R2")
check("a later round over the left-out files clears them", rc == 0 and "REVIEW-PASS" in out, out)

# -- two defects a line apart stay two findings ----------------------------------------------------
tw = make_repo("two-defects")
rv(tw, "config", "--mode", "milestone")
green(tw)
rv(tw, "packet", "--milestone", "m1")
rv(tw, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
pair = "\n".join([finding("loop stops one item early", "for i in range(len(items) - 1):"),
                  finding("total is not reset between calls", "total += items[i]", line=4)])
rc, out = rv(tw, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin=pair)
check("same category a line apart with different code stays two findings", rc == 0 and "2 new" in out, out)

# -- an untracked symlink is never inlined into the packet -----------------------------------------
sl = make_repo("symlink")
secret = tmp / "outside-secret.txt"
secret.write_text("TOP-SECRET-VALUE\n", encoding="utf-8")
try:
    os.symlink(secret, sl / "link.txt")
    linked = True
except (OSError, NotImplementedError):
    linked = False
if linked:
    green(sl)
    rc, out = rv(sl, "packet", "--milestone", "m1")
    pk = (sl / ".agent/review/R1/packet.md").read_text(encoding="utf-8")
    check("an untracked symlink's target is not inlined", rc == 0 and "TOP-SECRET-VALUE" not in pk, out)
else:
    print("SKIPPED: symlink check, this host cannot create symlinks")

# -- review off: a damaged sidecar does not block roadmap writes ---------------------------------
dg = make_repo("damaged-guard")
(dg / ".agent" / "drainclamp-project.json").write_text("{not json", encoding="utf-8")
rc, out = set_roadmap(dg, "done")
check("review never turned on: a damaged sidecar does not block a roadmap write", rc == 0, out)

# -- staleness counts every finished round, not only the last ------------------------------------
sr = make_repo("stale-rounds")
(sr / "c.py").write_text("C = 1\n", encoding="utf-8")
rv(sr, "config", "--mode", "milestone")
green(sr)
rv(sr, "packet", "--milestone", "m1")
rv(sr, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(sr, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rv(sr, "finish", "--round", "R1")
green(sr)
rv(sr, "packet", "--milestone", "m1", "--only", "a.py")
rv(sr, "run", "--round", "R2", "--role", "critic-a", "--model", "sonnet")
rv(sr, "ingest", "--round", "R2", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rv(sr, "finish", "--round", "R2")
(sr / "c.py").write_text("C = 2\n", encoding="utf-8")
code, out = rv(sr, "check", "--milestone", "m1")
check("an edit to a file only an earlier round reviewed is STALE (exit 5)", code == 5 and "c.py" in out, out)

print()
# Packet-time evidence and complete filename inventory define review freshness.
from unittest.mock import patch

def clean_round(name):
    fresh = make_repo(name)
    rv(fresh, 'config', '--mode', 'milestone')
    green(fresh)
    rc, out = rv(fresh, 'packet', '--milestone', 'm1')
    check(name + ' packet created', rc == 0, out)
    rv(fresh, 'run', '--round', 'R1', '--role', 'critic-a', '--model', 'test')
    rv(fresh, 'ingest', '--round', 'R1', '--role', 'critic-a', '--file', '-', stdin='NO FINDINGS\n')
    return fresh

inventory_root = clean_round('inventory-new')
rc, out = rv(inventory_root, 'finish', '--round', 'R1')
check('fresh round finishes', rc == 0, out)
(inventory_root / '.agent' / 'cache').mkdir()
(inventory_root / '.agent' / 'cache' / 'noise').write_bytes(b'noise')
rc, out = rv(inventory_root, 'check', '--milestone', 'm1')
check('agent cache noise does not stale review', rc == 0, out)
(inventory_root / '__pycache__').mkdir()
(inventory_root / '__pycache__' / 'a.cpython-312.pyc').write_bytes(b'built by a test run')
rc, out = rv(inventory_root, 'check', '--milestone', 'm1')
check('an untracked cache appearing after review does not stale it', rc == 0, out)
(inventory_root / "build").mkdir()
(inventory_root / "build" / "gen.py").write_text("G = 1\n", encoding="utf-8")
git(inventory_root, "add", "build/gen.py")
rc, out = rv(inventory_root, "check", "--milestone", "m1")
check("a new tracked file under build/ after review is STALE", rc == 5 and "build/gen.py" in out, out)
git(inventory_root, "rm", "-q", "--cached", "build/gen.py")
(inventory_root / "build" / "gen.py").unlink(); (inventory_root / "build").rmdir()
new_source = inventory_root / 'nueva_漢.py'
new_source.write_text('X = 1\n', encoding='utf-8')
rc, out = rv(inventory_root, 'check', '--milestone', 'm1')
check('new Unicode filename after review is STALE', rc == 5 and 'STALE' in out, out)
rc, out = set_roadmap(inventory_root, 'done')
check('new filename holds roadmap close', rc == 5 and 'STALE' in out, out)
new_source.unlink()
(inventory_root / 'b.py').unlink()
rc, out = rv(inventory_root, 'check', '--milestone', 'm1')
check('deleted tracked filename outside packet is STALE', rc == 5 and 'STALE' in out, out)

for mutation in ('existing', 'addition', 'deletion'):
    during = clean_round('during-' + mutation)
    if mutation == 'existing':
        (during / 'a.py').write_text(A_PY + '# changed after packet\n', encoding='utf-8')
    elif mutation == 'addition':
        (during / 'nueva_漢.py').write_text('X = 2\n', encoding='utf-8')
    else:
        (during / 'b.py').unlink()
    rc, out = rv(during, 'finish', '--round', 'R1')
    check('finish rejects unticketed ' + mutation + ' after packet',
          rc == 5 and 'STALE' in out and not side(during)['rounds'][0]['finished'], out)

for after_scope in (False, True):
    scoped = fixing_repo('fresh-scoped-' + str(after_scope),
                         finding('loop stops one item early', 'for i in range(len(items) - 1):'))
    rv(scoped, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py', '--file', '-',
       stdin='TICKET r1\n')
    (scoped / 'a.py').write_text(FIX, encoding='utf-8')
    rc, out = rv(scoped, 'scope', '--round', 'R1')
    check('genuine fix scope succeeds ' + str(after_scope), rc == 0, out)
    check('scope pins the accepted bytes ' + str(after_scope),
          (side(scoped)['rounds'][0]['fix'].get('checked_hashes') or {}).get('a.py')
          == dc_review._hash(scoped, 'a.py'))
    rv(scoped, 'resolve', '--id', 'r1', '--fixed')
    if after_scope:
        (scoped / 'a.py').write_text(FIX + '# edit after scope\n', encoding='utf-8')
    rc, out = rv(scoped, 'finish', '--round', 'R1')
    check('finish validates scoped bytes ' + str(after_scope),
          (rc == 5 and 'STALE' in out) if after_scope else (rc == 0 and 'REVIEW-PASS' in out), out)

legacy = clean_round('legacy-unfinished')
legacy_path = legacy / '.agent' / 'drainclamp-project.json'
legacy_data = json.loads(legacy_path.read_text(encoding='utf-8'))
legacy_data['review']['rounds'][0].pop('packet_stamp', None)
legacy_path.write_text(json.dumps(legacy_data), encoding='utf-8')
rc, out = rv(legacy, 'finish', '--round', 'R1')
check('legacy round without packet hashes refuses finish', rc == 5 and 'STALE' in out, out)
finished_legacy = clean_round('legacy-finished')
rv(finished_legacy, 'finish', '--round', 'R1')
legacy_path = finished_legacy / '.agent' / 'drainclamp-project.json'
legacy_data = json.loads(legacy_path.read_text(encoding='utf-8'))
legacy_data['review']['rounds'][0].pop('inventory', None)
legacy_path.write_text(json.dumps(legacy_data), encoding='utf-8')
rc, out = rv(finished_legacy, 'check', '--milestone', 'm1')
check('legacy finished inventory cannot falsely pass', rc in (5, 6) and 'REVIEW-PASS' not in out, out)
with patch.object(dc_review.subprocess, 'run', side_effect=OSError('git unavailable')):
    try:
        dc_review._inventory(finished_legacy)
        inventory_closed = False
    except dc_review.DcError:
        inventory_closed = True
check('inventory fails closed when Git unavailable', inventory_closed)

# A scoped round cannot absorb a newly introduced, unread source filename.
coverage_root = clean_round('filename-anchor')
rv(coverage_root, 'finish', '--round', 'R1')
(coverage_root / 'new.py').write_text('N = 1\n', encoding='utf-8')
green(coverage_root)
rv(coverage_root, 'packet', '--milestone', 'm1', '--only', 'a.py')
rv(coverage_root, 'run', '--round', 'R2', '--role', 'critic-a', '--model', 'test')
rv(coverage_root, 'ingest', '--round', 'R2', '--role', 'critic-a', '--file', '-', stdin='NO FINDINGS\n')
rc, out = rv(coverage_root, 'finish', '--round', 'R2')
check('scoped round does not absorb unread new filename', rc in (5, 6) and 'REVIEW-PASS' not in out, out)
rc, out = rv(coverage_root, 'check', '--milestone', 'm1')
check('unread new filename still holds check', rc in (5, 6) and 'REVIEW-PASS' not in out, out)
if not side(coverage_root)['rounds'][-1].get('finished'):
    rv(coverage_root, 'abort', '--round', 'R2', '--reason', 'review omitted new file')
green(coverage_root)
rv(coverage_root, 'packet', '--milestone', 'm1', '--only', 'new.py')
rv(coverage_root, 'run', '--round', 'R3', '--role', 'critic-a', '--model', 'test')
rv(coverage_root, 'ingest', '--round', 'R3', '--role', 'critic-a', '--file', '-', stdin='NO FINDINGS\n')
rc, out = rv(coverage_root, 'finish', '--round', 'R3')
check('round actually reviewing new file clears coverage', rc == 0 and 'REVIEW-PASS' in out, out)
(coverage_root / 'new.py').write_text('N = 2\n', encoding='utf-8')
rc, out = rv(coverage_root, 'check', '--milestone', 'm1')
check('reviewed new filename remains content-stamped', rc == 5 and 'STALE' in out, out)

# Each successful fixer batch remains evidence when a later ticket starts.
for edit_earlier in (False, True):
    batches = fixing_repo('accepted-batches-' + str(edit_earlier),
                          finding('loop stops early', 'for i in range(len(items) - 1):'),
                          finding('constant value is wrong', 'X = 1', file='b.py', line=1))
    rv(batches, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py', '--file', '-',
       stdin='TICKET r1\n')
    (batches / 'a.py').write_text(FIX, encoding='utf-8')
    rv(batches, 'scope', '--round', 'R1')
    rv(batches, 'resolve', '--id', 'r1', '--fixed')
    rv(batches, 'ticket', '--round', 'R1', '--id', 'r2', '--allow', 'b.py', '--file', '-',
       stdin='TICKET r2\n')
    (batches / 'b.py').write_text('X = 2\n', encoding='utf-8')
    rc, out = rv(batches, 'scope', '--round', 'R1')
    check('second independent fix scope succeeds ' + str(edit_earlier), rc == 0, out)
    rv(batches, 'resolve', '--id', 'r2', '--fixed')
    if edit_earlier:
        (batches / 'a.py').write_text(FIX + '# unchecked later edit\n', encoding='utf-8')
    rc, out = rv(batches, 'finish', '--round', 'R1')
    check('finish honors cumulative checked batches ' + str(edit_earlier),
          (rc == 5 and 'STALE' in out) if edit_earlier else (rc == 0 and 'REVIEW-PASS' in out), out)

# BLOCKED fixes may close by a user disposition when their bytes never changed.
for disposition in ('waive', 'dismiss'):
    blocked_ticket = fixing_repo('closed-ticket-' + disposition,
                                finding('loop stops early', 'for i in range(len(items) - 1):'))
    rv(blocked_ticket, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py', '--file', '-',
       stdin='TICKET r1\n')
    rv(blocked_ticket, 'scope', '--round', 'R1')
    rv(blocked_ticket, 'decide', '--set', 'r1=' + disposition + ':user accepts unchanged code')
    rc, out = rv(blocked_ticket, 'finish', '--round', 'R1')
    check('unchanged ticket can finish after user ' + disposition,
          rc == 0 and 'REVIEW-PASS' in out, out)
waived_change = fixing_repo('changed-waived-ticket',
                           finding('loop stops early', 'for i in range(len(items) - 1):'))
rv(waived_change, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py', '--file', '-',
   stdin='TICKET r1\n')
(waived_change / 'a.py').write_text(FIX, encoding='utf-8')
rv(waived_change, 'scope', '--round', 'R1')
rv(waived_change, 'decide', '--set', 'r1=waive:user accepts original behavior')
rc, out = rv(waived_change, 'finish', '--round', 'R1')
check('changed waived-only path is never blessed', rc == 5 and 'STALE' in out, out)

for unrelated in (False, True):
    addition = fixing_repo('fixed-addition-' + str(unrelated),
                          finding('loop stops early', 'for i in range(len(items) - 1):'))
    rv(addition, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py;new_test.py',
       '--file', '-', stdin='TICKET r1\n')
    (addition / 'a.py').write_text(FIX, encoding='utf-8')
    (addition / 'new_test.py').write_text('def test_sum():\n    assert 1 + 2 == 3\n', encoding='utf-8')
    rc, out = rv(addition, 'scope', '--round', 'R1')
    check('fixed-file addition passes scope ' + str(unrelated), rc == 0, out)
    rv(addition, 'resolve', '--id', 'r1', '--fixed')
    if unrelated:
        (addition / 'unrelated.py').write_text('U = 1\n', encoding='utf-8')
    rc, out = rv(addition, 'finish', '--round', 'R1')
    check('finish accepts only checked fixed additions ' + str(unrelated),
          (rc == 5 and 'STALE' in out) if unrelated else (rc == 0 and 'REVIEW-PASS' in out), out)

# A later checked batch for the same path supersedes its earlier checked hash.
shared_batch = fixing_repo('same-path-batches',
                          finding('loop stops early', 'for i in range(len(items) - 1):'),
                          finding('caller uses incomplete example', 'return parse([1, 2, 3])', line=9))
for fid, body in (('r1', FIX), ('r2', FIX.replace('parse([1, 2, 3])', 'parse([1, 2, 3, 4])'))):
    rv(shared_batch, 'ticket', '--round', 'R1', '--id', fid, '--allow', 'a.py', '--file', '-',
       stdin='TICKET ' + fid + '\n')
    (shared_batch / 'a.py').write_text(body, encoding='utf-8')
    rv(shared_batch, 'scope', '--round', 'R1')
    rv(shared_batch, 'resolve', '--id', fid, '--fixed')
archived = side(shared_batch)['rounds'][0].get('accepted_fix_batches') or []
check('earlier scope evidence is archived independently of current batch',
      len(archived) == 1 and archived[0].get('allow') == {'r1': ['a.py']}
      and archived[0].get('modified') == ['a.py']
      and archived[0].get('checked_hashes', {}).get('a.py') != dc_review._hash(shared_batch, 'a.py'))
rc, out = rv(shared_batch, 'finish', '--round', 'R1')
check('latest validated hash wins for a shared fixed path', rc == 0 and 'REVIEW-PASS' in out, out)

# Archived evidence cannot be rewritten after it is accepted by the latest scope.
archive_guard = fixing_repo('archive-guard',
                           finding('loop stops early', 'for i in range(len(items) - 1):'),
                           finding('constant value is wrong', 'X = 1', file='b.py', line=1))
for fid, filename, body in (('r1', 'a.py', FIX), ('r2', 'b.py', 'X = 2\n')):
    rv(archive_guard, 'ticket', '--round', 'R1', '--id', fid, '--allow', filename, '--file', '-',
       stdin='TICKET ' + fid + '\n')
    (archive_guard / filename).write_text(body, encoding='utf-8')
    rv(archive_guard, 'scope', '--round', 'R1')
    rv(archive_guard, 'resolve', '--id', fid, '--fixed')
archive_path = archive_guard / '.agent' / 'drainclamp-project.json'
archive_data = json.loads(archive_path.read_text(encoding='utf-8'))
archive_batches = archive_data['review']['rounds'][0].get('accepted_fix_batches') or []
if archive_batches:
    archive_batches[0]['checked_hashes']['a.py'] = 'forged archived hash'
    archive_path.write_text(json.dumps(archive_data), encoding='utf-8')
    rc, out = rv(archive_guard, 'finish', '--round', 'R1')
    archive_refused = rc == 5 and 'STALE' in out
else:
    archive_refused = False
    out = 'no archived evidence'
check('finish refuses archived evidence changed after scope', archive_refused, out)

# r45: a batch re-check needs a registered refuter/recheck run
nr = make_repo("no-recheck")
rv(nr, "config", "--mode", "milestone")
green(nr)
rv(nr, "packet", "--milestone", "m1")
rv(nr, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(nr, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-",
   stdin=finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(nr, "adjudicate", "--round", "R1", "--set", "r1=open", "--note", "fixture")
rv(nr, "decide", "--set", "r1=fix")
check("no-recheck fixture finding is fixing", [f["status"] for f in side(nr)["findings"]] == ["fixing"],
      side(nr)["findings"])
rc, out = rv(nr, "resolve", "--round", "R1", "--file", "-",
             stdin=json.dumps({"id": "r1", "verdict": "RESOLVED", "note": "fixture"}))
check("a batch resolve with no registered re-check run is refused",
      rc != 0 and "no registered re-check run" in out
      and [f["status"] for f in side(nr)["findings"]] == ["fixing"], out)

# -- a line-ending rewrite by git itself is not an edit ----------------------------------------
LF = A_PY.encode("utf-8")
CRLF = LF.replace(b"\n", b"\r\n")


def eol_repo(name, sub="", files=None, add=()):
    """A repo with core.autocrlf on, `files` written byte for byte and `add` staged as LF/as is."""
    root = make_repo(name, sub)
    git(root, "config", "core.autocrlf", "true")
    git(root, "config", "core.safecrlf", "warn")  # git warns on stderr; that must not matter
    for rel, data in (files or {}).items():
        (root / rel).write_bytes(data)
    for rel in add:
        git(root, "-c", "core.autocrlf=false", "-c", "core.safecrlf=false", "add", rel)
    return root


def reviewed(root, *packet_args):
    rv(root, "config", "--mode", "milestone")
    green(root)
    rc, out = rv(root, "packet", "--milestone", "m1", *packet_args)
    rv(root, "run", "--round", "R1", "--role", "critic-a", "--model", "test")
    rv(root, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
    rc2, out2 = rv(root, "finish", "--round", "R1")
    check(root.name + " round passes", rc == 0 and rc2 == 0 and "REVIEW-PASS" in out2, out + out2)
    return side(root)["rounds"][0]["stamp"]


def verdict_is(name, root, passes):
    rc, out = rv(root, "check", "--milestone", "m1")
    check(name, (rc == 0 and "REVIEW-PASS" in out) if passes else
          (rc == 5 and "changed since review" in out), out)


def rewritten_by_git(root):
    """git rewrites the unchanged, committed a.py with CRLF."""
    raw = dc_review._hash(root, "a.py")
    (root / "a.py").unlink()
    git(root, "checkout", "--", "a.py")
    status = subprocess.run(["git", "status", "--porcelain", "--", "a.py"], cwd=root,
                            capture_output=True, text=True).stdout
    check(root.name + " git rewrote the bytes and shows no difference",
          (root / "a.py").read_bytes() == CRLF and not status and raw != dc_review._hash(root, "a.py"), status)


for label, sub in (("eol-top", ""), ("eol-sub", "p")):
    er = eol_repo(label, sub, add=("a.py",))
    git(er, "commit", "-qm", "parser")
    stamp = reviewed(er, "--base", "HEAD~1")
    check(label + ": a tracked LF file is stamped by git object id", stamp["a.py"].startswith("git:"), stamp)
    rewritten_by_git(er)
    verdict_is(label + ": a CRLF rewrite by git still passes", er, True)
    if not sub:
        rc, out = set_roadmap(er, "done")
        check(label + ": the roadmap guard closes the row after the rewrite", rc == 0, out)
    for how, data in (("one changed character", LF.replace(b"total = 0", b"total = 1")),
                      ("one changed character with CRLF", CRLF.replace(b"total = 0", b"total = 1"))):
        (er / "a.py").write_bytes(data)
        verdict_is(f"{label}: {how} is STALE", er, False)
    git(er, "add", "a.py")
    verdict_is(label + ": a staged edit is STALE", er, False)
    (er / "a.py").unlink()
    verdict_rc, out = rv(er, "check", "--milestone", "m1")
    check(label + ": a deleted reviewed file is STALE", verdict_rc == 5, out)

mixed = eol_repo("eol-mixed", files={"bin.dat": b"\0one\r\ntwo\n", "win.py": b"A = 1\r\nB = 2\r\n",
                                     "loose.py": b"C = 3\n"}, add=("bin.dat", "win.py"))
stamp = reviewed(mixed)
check("binary and CRLF-stored files keep raw stamps, untracked LF files are stamped by git",
      all(stamp[p] == dc_review._hash(mixed, p) for p in ("bin.dat", "win.py"))
      and all(stamp[p].startswith("git:") for p in ("loose.py", "a.py")), stamp)
for label, rel, data in (("a changed CR byte in a binary file", "bin.dat", b"\0one\ntwo\n"),
                         ("a line-ending change in an untracked file", "loose.py", b"C = 3\r\n"),
                         ("a CRLF-stored file rewritten to LF", "win.py", b"A = 1\nB = 2\n")):
    keep = (mixed / rel).read_bytes()
    (mixed / rel).write_bytes(data)
    verdict_is(label + " is STALE", mixed, False)
    (mixed / rel).write_bytes(keep)
verdict_is("the restored files pass again", mixed, True)
git(mixed, "add", "a.py", "loose.py")
git(mixed, "commit", "-qm", "committed unchanged")
verdict_is("a file untracked at review and committed unchanged still passes", mixed, True)

# A file untracked at review can be committed and then rewritten by git before the next check.
for label, sub in (("eol-new", ""), ("eol-new-sub", "p")):
    nf = eol_repo(label, sub)
    stamp = reviewed(nf)
    check(label + ": an untracked LF file is stamped by git object id", stamp["a.py"].startswith("git:"), stamp)
    for how, data in (("a CRLF rewrite while untracked", CRLF),
                      ("one changed character while untracked", LF.replace(b"total = 0", b"total = 1"))):
        (nf / "a.py").write_bytes(data)
        verdict_is(f"{label}: {how} is STALE", nf, False)
    (nf / "a.py").unlink()
    verdict_rc, out = rv(nf, "check", "--milestone", "m1")
    check(label + ": a deleted untracked file is STALE", verdict_rc == 5, out)
    (nf / "a.py").write_bytes(LF)
    git(nf, "add", "a.py")
    git(nf, "commit", "-qm", "parser")
    verdict_is(label + ": committed unchanged passes", nf, True)
    rewritten_by_git(nf)
    verdict_is(label + ": committed, then rewritten to CRLF by git, passes", nf, True)
    (nf / "a.py").write_bytes(CRLF.replace(b"total = 0", b"total = 1"))
    verdict_is(label + ": committed with one character changed is STALE", nf, False)

plain = eol_repo("eol-plain", files={".gitignore": b"ig.py\n", "ig.py": b"A = 1\n", "cr.py": b"A = 1\n\r",
                                     "nul.py": b"A = 1\n\0", "one.py": b"A = 1", "ok.py": b"A = 1\n"})
names = ["ig.py", "cr.py", "nul.py", "one.py", "ok.py"]
stamp = dc_review._stamps(plain, names)
check("only plain LF text is stamped by git: not ignored, lone CR, NUL or unterminated files",
      [p for p in names if stamp[p].startswith("git:")] == ["ok.py"], stamp)
with patch.object(dc_review, "_git", lambda *a: None):
    check("a failed listing is not 'untracked': raw stamps",
          dc_review._stamps(plain, ["ok.py"]) == {"ok.py": dc_review._hash(plain, "ok.py")})

clean = eol_repo("eol-filter", files={".gitattributes": b"a.py filter=strip\n", "b.py": b"B = 1\n"},
                 add=(".gitattributes", "a.py", "b.py"))
git(clean, "config", "filter.strip.clean", "sed -e /local/d")
stamp = dc_review._stamps(clean, ["a.py", "b.py"])
check("a file with a clean filter of its own keeps a raw stamp, others don't",
      stamp["a.py"] == dc_review._hash(clean, "a.py") and stamp["b.py"].startswith("git:"), stamp)
(clean / "a.py").write_bytes((clean / "a.py").read_bytes() + b"run()  # local\n")
check("an edit the filter would hide counts as moved", dc_review._moved(clean, stamp) == ["a.py"])
with patch.object(dc_review.subprocess, "run", side_effect=OSError("no git")):
    check("git can't say: every path counts as filtered", dc_review._filtered(clean, ["b.py"]) == {"b.py"})

filtered = eol_repo("eol-new-filter", files={".gitattributes": b"a.py filter=strip\n"})
git(filtered, "config", "filter.strip.clean", "sed -e /local/d")
check("an untracked file with a filter of its own keeps a raw stamp",
      dc_review._stamps(filtered, ["a.py"]) == {"a.py": dc_review._hash(filtered, "a.py")})

older = eol_repo("eol-old-untracked")
reviewed(older)
raw_new = dc_review._hash(older, "a.py")


def _old_untracked(data):
    data["review"]["rounds"][0]["stamp"]["a.py"] = raw_new
    return data


dc_project.mutate(older / ".agent", _old_untracked)
verdict_is("an old raw stamp on an untracked file passes on unchanged bytes", older, True)
(older / "a.py").write_bytes(CRLF)
verdict_is("and still reads a line-ending rewrite as STALE", older, False)

old = eol_repo("eol-old-stamp", add=("a.py",))
reviewed(old)
raw = dc_review._hash(old, "a.py")


def _old_stamp(data):
    data["review"]["rounds"][0]["stamp"]["a.py"] = raw
    return data


dc_project.mutate(old / ".agent", _old_stamp)
verdict_is("an old raw stamp passes on unchanged bytes", old, True)
(old / "a.py").write_bytes(CRLF)
verdict_is("an old raw stamp reads a line-ending rewrite as STALE", old, False)

skipped = eol_repo("eol-skip", add=("a.py",))
rv(skipped, "config", "--mode", "milestone")
rc, out = rv(skipped, "skip", "--milestone", "m1", "--reason", "docs only")
check("a skipped round stamps by git object id too",
      rc == 0 and side(skipped)["rounds"][0]["stamp"]["a.py"].startswith("git:"), out)

fail = eol_repo("eol-gitfail", add=("a.py",))
good = dc_review._stamps(fail, ["a.py"])
for label, ids in (("git fails", None), ("git returns the wrong number of ids", [])):
    with patch.object(dc_review, "_object_ids", lambda *a: ids):
        check(label + ": stamps fall back to raw hashes",
              dc_review._stamps(fail, ["a.py"]) == {"a.py": dc_review._hash(fail, "a.py")})
        check(label + ": a git stamp counts as moved", dc_review._moved(fail, good) == ["a.py"])

# Names Windows can't make, so the file system is patched.
odd, asked = ["a.py", "link.py", "new\nline.py", '"quoted.py'], []
with patch.object(dc_review, "_git", lambda *a: "".join(f"i/lf w/lf attr/\t{p}\0" for p in odd)), \
        patch.object(dc_review, "_object_ids", lambda r, rels: asked.extend(rels) or ["0" * 40] * len(rels)), \
        patch.object(Path, "is_file", lambda p: True), \
        patch.object(Path, "is_symlink", lambda p: p.name == "link.py"):
    got = dc_review._git_stamps(fail, odd)
check("a symlink, a newline or a leading quote in the name keeps the raw stamp",
      asked == ["a.py"] and got == {"a.py": "git:" + "0" * 40}, (asked, got))

# r58: a batch re-check cannot override a waived finding
wv = make_repo("batch-ignored")
rv(wv, "config", "--mode", "milestone")
green(wv)
rv(wv, "packet", "--milestone", "m1")
rv(wv, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(wv, "run", "--round", "R1", "--role", "refuter", "--model", "sonnet")
rv(wv, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-",
   stdin="\n".join([finding("loop stops one item early", "for i in range(len(items) - 1):"),
                    finding("sum ignores its list", "total += items[i]", line=4)]))
rv(wv, "adjudicate", "--round", "R1", "--file", "-",
   stdin="\n".join(json.dumps({"id": i, "verdict": "CONFIRMED", "note": "fixture"}) for i in ("r1", "r2")))
rv(wv, "decide", "--set", "r1=fix", "--set", "r2=waive:accepted by the owner")
rv(wv, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
(wv / "a.py").write_text(A_PY.replace("range(len(items) - 1)", "range(len(items))"), encoding="utf-8")
rv(wv, "scope", "--round", "R1")
waived_before = {f["id"]: f for f in side(wv)["findings"]}["r2"]
check("batch-ignored fixture has one fixing and one waived finding",
      [f["status"] for f in side(wv)["findings"]] == ["fixing", "waived"], side(wv)["findings"])
rc, out = rv(wv, "resolve", "--round", "R1", "--file", "-",
             stdin="\n".join([json.dumps({"id": "r1", "verdict": "RESOLVED", "note": "range fixed"}),
                              json.dumps({"id": "r2", "verdict": "REGRESSION", "note": "reopen it"})]))
after = {f["id"]: f for f in side(wv)["findings"]}
check("a batch re-check leaves a waived finding waived and fixes the fixing one",
      rc == 0 and after["r1"]["status"] == "fixed" and after["r2"] == waived_before
      and "ignored: r2 (waived)" in out, (out, after["r2"]))

# r57: an unreadable Codex reply is skipped, never a blocked round
saved_env_path, saved_off = os.environ["PATH"], os.environ.get("DRAINCLAMP_NO_CODEX")
os.environ["PATH"] = str(cxbin) + os.pathsep + saved_env_path
os.environ.pop("DRAINCLAMP_NO_CODEX", None)
try:
    cxu = make_repo("codexunreadable")
    rv(cxu, "config", "--mode", "milestone")
    green(cxu)
    rv(cxu, "packet", "--milestone", "m1")
    (cxbin / "mode").write_text("ok", encoding="utf-8")
    (cxbin / "reply").write_text("I found no issues.\n", encoding="utf-8")
    rc, out = rv(cxu, "codex", "--round", "R1")
    runs = side(cxu)["rounds"][0]["runs"]
    check("an unreadable Codex reply is a one-line skip with no stuck run",
          rc == 0 and "SKIPPED (unreadable reply)" in out
          and not any(r["role"] == "critic-codex" for r in runs)
          and side(cxu)["rounds"][0]["codex"].startswith("skipped"), (out, runs))
    rv(cxu, "run", "--round", "R1", "--role", "critic-a", "--model", "inline")
    rv(cxu, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
    rc, out = rv(cxu, "finish", "--round", "R1")
    check("the round finishes without Codex after an unreadable reply, with no nag",
          rc == 0 and "NOTE: Codex" not in out, out)
    # r81: codex refuses when the round has no packet
    np = make_repo("codex-nopacket")
    rv(np, "config", "--mode", "milestone")
    green(np)
    rv(np, "packet", "--milestone", "m1")
    (np / ".agent" / "review" / "R1" / "packet.md").unlink()
    rc, out = rv(np, "codex", "--round", "R1")
    check("codex refuses a round with no packet", rc != 0 and "no packet for R1" in out, out)
    # r82: codex refuses a finished round
    rc, out = rv(root, "codex", "--round", "R1")
    check("codex refuses a finished round", rc != 0 and "closed" in out, out)
    # r83: a second hand-registered critic-codex run is refused
    dr = make_repo("codex-run-twice")
    rv(dr, "config", "--mode", "milestone")
    green(dr)
    rv(dr, "packet", "--milestone", "m1")
    rv(dr, "run", "--round", "R1", "--role", "critic-codex", "--model", "codex")
    rc, out = rv(dr, "run", "--round", "R1", "--role", "critic-codex", "--model", "codex")
    check("a second critic-codex run is refused", rc != 0 and "already has a critic-codex run" in out, out)
finally:
    os.environ["PATH"] = saved_env_path
    if saved_off is not None:
        os.environ["DRAINCLAMP_NO_CODEX"] = saved_off

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
