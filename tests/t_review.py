"""Gate 6 checks for dc_review.py: store, one whole round, Codex, the advisor, line endings."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
from review_fixtures import (  # noqa: E402
    A_PY, check, fails, finding, git, green, make_repo, rv, set_roadmap, side, st, transcript)
import dc_project  # noqa: E402
import dc_review  # noqa: E402
import dc_state  # noqa: E402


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
    for rel in (*add, *([".drainclamp-project"] if sub else [])):  # an untracked marker is unreviewed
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
