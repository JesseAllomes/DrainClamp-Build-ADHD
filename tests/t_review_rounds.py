"""Gate 6 checks for dc_review.py: replies, tickets, re-checks, the fixer guard, packet limits."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import subprocess
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, FIX, ROADMAP, SCRIPTS, check, fails, finding, fixing_repo, git, green, make_repo, rv, set_roadmap,
    side, st, tmp, transcript)
import dc_project  # noqa: E402
import dc_review  # noqa: E402
import dc_state  # noqa: E402
import dc_verify  # noqa: E402


# -- dc_verify writes the tier record Gate 6 reads ------------------------------------------------
os.environ["DC_QUEUE_DIR"] = tempfile.mkdtemp(prefix="dcqueue-")  # own queue and passes


def verified(name, argv, **files):
    """A repository whose milestone tier dc_verify just ran: (root, exit code and output, its record)."""
    root = make_repo(name)
    for rel, text in files.items():
        (root / rel).write_text(text, encoding="utf-8")
    blk = tmp / f"{name}.json"
    blk.write_text(json.dumps([{"id": "ok", "argv": argv, "cwd": ".", "tier": "milestone", "timeout_s": 60}]),
                   encoding="utf-8")
    st(root, "--set", "VERIFY", "--file", str(blk))
    p = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_verify.py"), "--root", str(root),
                        "--tier", "milestone"], capture_output=True, text=True)
    return root, (p.returncode, p.stdout + p.stderr), dc_verify.load_records(root / ".agent").get("tier:milestone") or {}


ver, ran, rec = verified("verify", [sys.executable, "-m", "pytest"], **{"pytest.py": "print('1 passed')\n"})
check("dc_verify records the tier outcome and tree",
      ran[0] == 0 and rec.get("status") == "pass" and rec.get("tree")
      and rec["tree"] == dc_verify.tree_fingerprint(ver), f"{ran} rec={rec}")
check("a passing tier record satisfies Gate 6's Gate 3 check", dc_review.gate3_status(ver) is not None)

# A check that waits for approval never ran: no pass, no tree, and the milestone stays open.
asks, ran, rec = verified("asks", [sys.executable, "-c", "pass"])
check("a check that needs approval is recorded as not run, with no tree",
      ran[0] == 4 and rec.get("status") == "not-run" and rec.get("tree", "") is None, f"{ran} rec={rec}")
vouched, why = dc_review.tier_record(asks)
check("it does not satisfy Gate 6's Gate 3 check, and says why",
      dc_review.gate3_status(asks) is None and vouched is None
      and why.startswith("NOT RUN: the milestone check"), why)
rc, out = set_roadmap(asks, "done")
check("it holds the milestone open", rc != 0 and "NOT RUN: the milestone check" in out, out)


# -- replies read straight from a Claude Code subagent transcript (t2) ------------------------------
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

# -- verify records: a back-dated `when` is forged; a later real run is not ---------------------
wn = fixing_repo("records-backdated", finding("loop stops one item early", "for i in range(len(items) - 1):"))
MILE = dc_verify.TIER_RECORD_PREFIX + "milestone"


def real_fail():
    dc_verify.save_record(wn / ".agent", MILE, dc_verify.verify_digest(wn), "fail", "verify.log",
                          dc_verify.tree_fingerprint(wn))


def drop_kept_when(node):
    for value in node.values() if isinstance(node, dict) else node if isinstance(node, list) else []:
        drop_kept_when(value)
    if isinstance(node, dict):
        node.pop("kept_when", None)


real_fail()
(wn / "a.py").write_text(A_PY + "\n# one more run\n", encoding="utf-8")
real_fail()
rv(wn, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
store = wn / ".agent" / dc_verify.RECORDS_NAME
saved = store.read_text(encoding="utf-8")
check("the pinned record holds one earlier fail", len(json.loads(saved)[MILE].get("earlier", [])) == 1, saved)
OLD = "2000-01-01T00:00:00+00:00"


def forge(edit):
    recs = json.loads(saved)
    edit(recs[MILE])
    store.write_text(json.dumps(recs), encoding="utf-8")
    return rv(wn, "scope", "--round", "R1")


for name, edit in (("a back-dated record", lambda r: r.update(when=OLD)),
                   ("a back-dated earlier fail", lambda r: r["earlier"][0].update(when=OLD)),
                   ("an earlier fail with no time", lambda r: r["earlier"][0].pop("when"))):
    rc, out = forge(edit)
    check(name + " is a breach", rc == 4 and "verify-records.json (tier:milestone)" in out, out)
store.write_text(saved, encoding="utf-8")
(wn / "a.py").write_text(FIX, encoding="utf-8")
real_fail()
real_fail()
rc, out = rv(wn, "scope", "--round", "R1")
check("later real fails that carry an earlier list are no breach", rc == 0 and "scope ok" in out, out)
for path in (wn / ".agent").glob("*.json"):  # a sidecar pinned before `kept_when`
    if path.name != dc_verify.RECORDS_NAME:
        data = json.loads(path.read_text(encoding="utf-8"))
        drop_kept_when(data)
        path.write_text(json.dumps(data), encoding="utf-8")
saved = store.read_text(encoding="utf-8")
rc, out = forge(lambda r: r["earlier"][0].update(when=OLD))
check("a pin without `kept_when` is checked by files alone", rc == 0 and "scope ok" in out, out)

bp = fixing_repo("records-backdated-pass", finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(bp, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", stdin="TICKET r1\n")
recs = json.loads((bp / ".agent" / dc_verify.RECORDS_NAME).read_text(encoding="utf-8"))
recs[MILE]["when"] = OLD
(bp / ".agent" / dc_verify.RECORDS_NAME).write_text(json.dumps(recs), encoding="utf-8")
rc, out = rv(bp, "scope", "--round", "R1")
check("a back-dated pass record on the same tree is a breach",
      rc == 4 and "verify-records.json (tier:milestone)" in out, out)

# -- a committed rename: the packet is still built and names the old path ------------------------
mv = make_repo("renamed-packet")
(mv / "old_name.py").write_text("".join(f"v{i} = {i}\n" for i in range(20)), encoding="utf-8", newline="\n")
git(mv, "add", "-A")
git(mv, "commit", "-qm", "add")
git(mv, "mv", "old_name.py", "new_name.py")
git(mv, "commit", "-qm", "rename")
rv(mv, "config", "--mode", "milestone")
green(mv)
rc, out = rv(mv, "packet", "--milestone", "m1", "--base", "HEAD~1")
packets = "".join(p.read_text(encoding="utf-8") for p in (mv / ".agent").rglob("*packet*") if p.is_file())
check("a packet over a committed rename is built and names the old path",
      rc == 0 and "old_name.py" in packets and "new_name.py" in packets, out + packets[:600])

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


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
