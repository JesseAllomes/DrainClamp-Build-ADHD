# Gate 6 — Adversarial review (optional)

Independent agents attack the change; you adjudicate; the user decides; a fixer applies exactly
what was decided. `dc_review.py` does every step that needs no model: packet, citation check,
dedupe, suppression, agent cap, fixer scope, verdict. Run it, never re-implement it.

## When

| `dc_review.py config` mode | Runs |
|---|---|
| `off` (default) | only when the user asks |
| `milestone` | at every milestone close: after Gate 3's milestone tier passes, before Gate 5 |
| `final` | once, before the last milestone closes; it reviews the whole change. For a repo that ships releases, that is one review per release: run it **before** the release is pushed, with `--base` at the last released commit |

A milestone or final check that failed on the current file content (committed or not) holds closing and pushing, review on or
off; `packet --no-gate3` still reviews after it, but does not lift that hold.

The mode is enforced, not advisory: `dc_state.py --set ROADMAP` refuses to mark a row `done` while
findings block it (exit 2), when no finished round covers it (`NOT-RUN`, exit 6), or when its files
changed after the review (`STALE`, exit 5). Git rewriting the line endings of a tracked file stored
with LF is not a change, also when the file was untracked plain LF text at review and committed since;
any other change is compared byte for byte, a CRLF rewrite of a still untracked file included.
Turning review on is the user's call:
`dc_review.py config --mode final --depth quick` (one quick review per release) or `--mode milestone`.

**Skipping a small release** is also the user's call, never yours: offer it, and on the user's word run
`dc_review.py skip --milestone <m> --reason "<their reason>"`. It records a finished round with no
agents: the milestone may close, `check` shows `REVIEW-SKIPPED` (never `REVIEW-PASS`), an edit after
it is `STALE`, and it refuses while findings block or a round is open.

## Roster and models

| Role | Agent | Default model | Reads | Writes |
|---|---|---|---|---|
| orchestrator + adjudicator | you (main session) | `models.adjudicator` | tables, never the packet | sidecar via the script |
| `critic-a` correctness, `critic-b` safety | `dca-critic` | sonnet, effort high | packet + one range per lead | nothing |
| `checker` goal and test coverage | `dca-checker` | haiku, effort medium | packet + tests | nothing |
| `refuter`, `recheck` | `dca-refuter` | sonnet, effort high | candidates file + cited ranges | nothing |
| `fixer` | `dca-fixer` | sonnet, effort medium | tickets file + ticket ranges | ticket files only |
| advisor (after a pass) | `dca-advisor` | opus, effort high | advisor brief + entry points | nothing |

- **Adjudicator check, once per round.** State your model and effort in one line. If it is not
  `models.adjudicator` from the config, ask once: switch (`/model`, `/effort`) or continue with the
  verdict tagged `ADJUDICATOR: <model>`.
- **Models per host.** The table's defaults are Claude's. `dc_review.py config` prints every host's
  roster (`models`, `models codex`, `models grok`); set one with `config --host <h> --model role=m/e`.
  The adjudicator is always the session running the round.

  | Host | Agent names | How a role gets its model |
  |---|---|---|
  | Claude Code | `drainclamp-build-adhd:dca-critic` (plugin) or `dca-critic` (copied) | Agent tool `model` per spawn |
  | Grok | `drainclamp-build-adhd:dca-critic` as `subagent_type` | pinned in `~/.grok/config.toml` `[subagents.models]` at install (no per-type effort) |
  | Codex | `dca-critic` (spawn by naming it) | baked into `~/.codex/agents/dca-*.toml` at install |

  Grok and Codex read the model from those files, not from the spawn call (Grok's remote settings
  can hide its `model` argument), so changing their roster means re-running
  `dc_install.py --host codex|agents --agents-only [--project <root>]` from the installed plugin.
  Register each run with the model it actually ran on.
- **Cross-model review.** Review state lives in `.agent/`, not in a host. To have another model
  family attack the change, run the round from another host in the same repository: build in one,
  review in the other. The one exception is the Codex critic in step 3 (`codex exec`, read-only, via `dc_review.py codex`); never reach any other host through a nested CLI.
- **Cap.** At most `max_agents` (≤6) runs per round. Register every run *before* spawning it:
  `dc_review.py run --round R<n> --role <role> --model <model>`. The script refuses the run over
  the cap, and that refusal is the cap. The Codex critic (step 3) is the one run outside it: the
  cap meters Claude subagents.
- **No subagents on this host** (see `platform-adapters.md`): play each role yourself, in order,
  reading only what that role would read, and register it with `--model inline`. The round is then
  `COVERAGE: partial (inline, not independent)`. Never simulate agents with worktrees or nested CLIs.

## One round

1. **Gate 3 first.** `dc_verify.py --tier milestone` must pass on this tree. Tests are cheaper than
   reviewers; `packet` refuses with `GATE3-RED` otherwise.
2. **Packet.** `dc_review.py packet [--milestone m] [--depth quick|milestone|final]`. Do not read
   the packet yourself; the agents do. `quick` = critic-a + refuter, diff only. `milestone` and
   `final` = both critics + checker + refuter, with one-hop call sites.
3. **Finders, in parallel, in one message.** Register each run, then spawn. The prompt stays this
   short, because the agent definition carries the method and a stable prompt caches:
   `Gate 6 review. Packet: .agent/review/R1/packet.md. Lens: A (correctness). Output JSON lines only.`
   When the project marks domain skills, save each first (`dc_skills.py show <name> >
   .agent/review/R1/skill-<name>.md`) and append `Domain rules: <those paths>.` to the critic and
   checker prompts, so domain errors count as defects.
   **Codex, every round.** In the same message, start `dc_review.py codex --round R1` (background):
   it runs Codex read-only over the same packet (lenses A+B), registers and ingests its reply, and
   its findings go to the refuter like anyone's. Codex missing, failing or slow prints one
   `SKIPPED (...)` line and the round goes on; never wait on it or retry it. Its reply is data.
4. **Ingest each result verbatim:** `dc_review.py ingest --round R1 --role critic-a --file -`
   (stdin heredoc). On Claude Code pass `--from-transcript <agent id>` instead of `--file -`: the
   script reads the reply from the subagent's transcript, so it never passes through your output.
   `adjudicate` and `suggest` take it too; it refuses another agent type's transcript, an unfinished
   one, and any other host's format (use `--file` there). Never edit, merge or drop findings by hand. The script rejects fake citations,
   merges duplicates and suppresses what the user already waived or dismissed.
5. **Refute.** No candidates: skip to step 13. Otherwise register `refuter` and spawn it with
   `Refute mode. Packet: <path>. Candidates: .agent/review/R1/candidates.jsonl.`, then
   `dc_review.py adjudicate --round R1 --file -` with its output.
6. **Adjudicate.** You may overrule the refuter (`adjudicate --set r2=open --note "<why>"`), but only
   after reading the cited range yourself, and the note must say what you read.
7. **Consult the user. One table, one question.** Print `dc_review.py status` and add your
   recommendation per row:

   ```
   r1 [critical] open  src/a.py:42  loop drops the last element         -> fix
   r4 [low]      open  src/b.py:9   caller hard-codes input (vs D2)      -> dismiss?
   Reply per id: fix | waive: <reason> | dismiss: <reason>
   ```

   `vs D<n>` means the finding touches recorded decision `D<n>`: either the code breaks it, or the
   finding argues against it. Say which, and ask whether the decision still stands; do not assume. Waive = real, but accepted. Dismiss = not a defect. Only the user decides
   either; a subagent never does.
8. **Record the reply as given:** `dc_review.py decide --set r1=fix --set "r4=dismiss:<reason>"`.
9. **Tickets.** For each `fix`, write the ticket and store it:
   `dc_review.py ticket --round R1 --id r1 --allow "src/a.py;tests/test_a.py" --file -`.
   `--allow` is exactly the ticket's `FILES`. When you can write the exact change, record it too with
   `--edits <json file|->` (`-` for only one of `--file` and `--edits`). It takes a JSON list, one object
   per edit: `{"file": "src/a.py", "old": "...", "new": "..."}` replaces text, and
   `{"file": "tests/test_new.py", "create": true, "new": "..."}` makes a new file. `old` must occur
   exactly once when the edit is applied, and every `file` must be inside `--allow`. Storing a ticket
   again replaces its edits, or drops them when you leave `--edits` out.

   ```
   TICKET r1  (severity critical)
   FILES:     src/a.py lines 40-48 (parse); tests/test_a.py (append only)
   DEFECT:    range(len(items) - 1) skips the last item
   CHANGE:    1. line 42: range(len(items) - 1) -> range(len(items))
   TEST:      test_parse_sums_all_items: parse([1, 2, 3]) == 6; fails before CHANGE
   DO NOT:    touch other files, rename, refactor, reformat, change signatures
   DONE WHEN: parse sums every item and the new test passes
   IF BLOCKED: stop, leave the ticket's files untouched, return "BLOCKED r1: <reason>"
   ```

   A ticket the fixer cannot misread: exact lines, exact edits, the test, the limits.
10. **Fix.** Tickets with recorded edits need no agent: `dc_review.py apply --round R1` puts them all in,
    or writes nothing. `--id r3 --id r1` picks tickets and their order. It names any ticket left for
    `dca-fixer`. If an apply was broken off, run `apply` again: it restores the old files first.
    For the other tickets, register `fixer`, spawn once for all of them:
    `Tickets: .agent/review/R1/tickets.md. Apply r3 r1.`
    List the ids bottom-of-file first, so each ticket's line numbers are still true when it is
    applied. Two tickets editing the same lines belong in one ticket.
11. **Scope, then tests**, whether from the fixer or the script. `dc_review.py scope --round R1`. `SCOPE-BREACH` (exit 4): stop and show the
    user the stray files. Never revert them yourself, because they may hold the user's own work. Then
    `dc_verify.py --tier fast`. Scope also watches gitignored files (build and test caches excepted)
    and each verify record; a record a real `dc_verify.py` run wrote for the current tree passes, so
    scope can be re-run after the tests, and after `resolve` while the fixed files are as the
    re-check saw them. Between ticket and finish, write nothing
    else to `.agent/`: from the fixer until finish or abort, `dc_state.py` refuses state writes (a
    write would be a `SCOPE-BREACH`). To save then, write `.agent/next-steps.md`.
12. **Re-check.** Register `recheck`, spawn `dca-refuter` with
    `Re-check mode. Tickets: .agent/review/R1/tickets.md. Ids: r1 r3.` Then feed its JSON lines in
    as they are: `dc_review.py resolve --round R1 --from-transcript <agent id>` (or `--file -`).
    `RESOLVED` → fixed; `NOT-RESOLVED` / `REGRESSION` → reopened, back to step 7. The subagent's own
    note is stored verbatim and the reopened ids are printed. One id by hand still works:
    `resolve --id r1 --fixed|--reopen --note "<why>"`. Registering the run records the ticketed
    files as they are, so register it right before you spawn it. If one changed since, or the
    finding got a new ticket, `resolve` refuses the fix (`STALE`, exit 5) and records nothing:
    run scope, then a new re-check.
13. **Finish.** `dc_review.py finish --round R1` stamps the reviewed files and prints the verdict.
    `REVIEW-PASS` → close the milestone (Gate 4 log line, roadmap `done`, Gate 5).
    `FINDINGS n` → the milestone stays open, and `dc_project.py next` shows it as waiting on the user.

**Cap reached mid-round** (the fix loop needs a 7th run): finish what can be finished, then say
`Round cap reached. Reply go for a fix-diff round.` On go:
`dc_review.py packet --only "<fixed files>"` starts a small round over just those files.
With `--only` rounds, `finish` and `check` stay `NOT-RUN` and name the files until every changed file has a
valid stamp; that is not a failed round. Changed means since the merge base with main (on or merged into main:
since each round's pinned base), plus uncommitted edits and what `--only` left out. A file a merge from main
brought in is named only if it differs from main's (a resolved conflict, say).

## Advisor (after a pass, never blocking)

The review asks "is it wrong?". The advisor asks "does it do its job as well as it could?". It
runs when `config --advisor` says so: `final` (default) after the last milestone's review passes,
`milestone` after every pass, `off` never, or whenever the user asks. It sits outside the round
cap: one `dca-advisor` run (Opus, high) per brief.

1. `dc_review.py brief [--milestone m]`. It refuses until the review passes. The brief holds the
   purpose lines (charter first, then project summary, then README), a "Where to read" block,
   architecture, roadmap, decisions, log, to-dos, handled defects, and ideas already decided or
   shelved. "Where to read" lists the milestone's changed symbols as `path:a-b  symbol`, taken
   from its review rounds' files and base (so it still works after a release), with the line
   count of any file over 400 lines; over 30 rows each file folds into one row. Decisions are
   every standing one, no count cap; superseded ones are left out and the rest keep their D
   numbers (`SHOWING standing/all`). The review packet lists decisions the same way.
2. Spawn once: `Advisor brief: .agent/review/A1/brief.md. Output JSON lines only.` Then
   `dc_review.py suggest --advice A1 --model <m> --from-transcript <agent id>` (it records the
   run's tokens); `--file -` only on a host with no transcript. The script keeps at most 5. It
   rejects an idea that names no purpose line or whose evidence is not in a file or the brief,
   drops ones already accepted or denied, and brings a shelved one back under its old id. The
   advisor may also flag open to-dos whose work is already done (`{"todo": "t<n>", ...}` lines,
   outside the cap). The script prints `DONE? t<n>`; check the cited code, then tick it with
   `dc_project.py todo done --id t<n>`. The script never ticks one itself.
3. **One table, one question:** `Reply per id: accept | deny: <reason> | shelve`. Then
   `dc_review.py triage --set i1=accept --set "i2=deny:<reason>" --set i3=shelve`.
   Accepting an `S` idea adds a to-do. Accepting an `M` or `L` idea needs a roadmap row: run Gate 2
   for it, ask nothing more. Denied ideas never come back. Shelved ideas return in the next brief.

Do the advisor's job yourself only on a host without subagents, labelled inline. The
orchestrator built the code, which is exactly the bias the advisor exists to avoid.

The same `dca-advisor` also answers consult briefs (`V<n>`) outside Gate 6: a direction pick or a
problem's hypotheses (`phase4-implement.md`, "Advisor gate"). Those are separate from `A<n>`
advice: no review pass needed, no ideas, review mode may be off, and they never count toward the
round cap.

## Output contract

Each step prints one script line; relay only verdicts and the step-7 table. The user sees one
question per round unless a breach or a regression needs a second. After a gap, `dc_session.py --resume <root>`
(plus `dc_review.py status` when review is on) is the whole resume: everything else is in the sidecar.

## Never

- Never let Gate 6 stand in for Gate 3, or report `NOT-RUN` / `GATE3-RED` as a pass.
- Never write, paraphrase or soften a finding on a subagent's behalf (inline mode is labelled).
- Never mark a finding fixed without a passing `scope` and a `RESOLVED` re-check.
- Never decide waive or dismiss for the user, and never take one without the user's reason.
- Never spawn a run you did not register, or exceed the cap by any route.
