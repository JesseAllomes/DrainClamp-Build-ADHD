# Gate 4 — Implement

Always runs. This is the work; everything else exists to make this cheap and recoverable.

## Start

```
dc_project.py next        # <=15 lines: current chunk, its targets, how to read them, last note
dc_project.py time touch  # opens or extends the build-time session
```

The capsule replaces rereading the log or earlier chunk notes. When it says `No chunks yet`, split
the milestone first (Gate 2, "Chunking the active milestone").

When the capsule names `Skills:`, load each one once per session with `dc_skills.py show <name>`
(add `--fetch` on the first load of the day) before editing code in its domain, and follow it over
your own reading of that domain. Its other files load with `--file <path>` only when it points to
them. Never load a skill the project has not marked.

## Loop (once per chunk)

1. **Read the chunk's targets only.** Use the read hints the capsule prints. Anything outside the
   targets needs a reason; add it with `chunk add` if it becomes a step of its own.
2. **Reuse before writing.** Index first (`dc_map.py`), then look for the helper that already does
   this. A second implementation of an existing behaviour is a defect the tests will not catch.
3. **Red.** Write or extend the test so it fails for the intended reason. A test that passes before
   the change proves nothing about the change.
4. **Green.** Smallest change that passes it.
5. **Refine.** Mutating formatters belong here, not in Gate 3 — a check-only refiner reports, this
   step rewrites.
6. **Tick it.** `dc_project.py chunk done --milestone <m> --id <c> --commit --note "<what was done>"`.
   One call: auto-commit (below), tick, then the next chunk plus a chunk-boundary verdict
   (Gate 5, "Chunk boundaries"). Add `--context-high` when you judge context to be over ~50%.
7. **Log problems where they happen.** `dc_project.py error add --summary ... --milestone <m>
   --chunk <c>` for a defect found, `error fix` when it is fixed, `todo add` for later work.

## Advisor gate (direction and problem)

`dca-advisor` is consulted at two moments only, never for a diff or a routine check (Gate 6 covers diffs):

- **Direction:** before recording a decision you picked alone (source `Claude default`), including a
  change of approach after a failure. `dc_review.py consult --kind direction --question "<q>" --option
  "<a>" --option "<b>" [--lines path:a-b]`. List the options neutrally; the order is not a preference.
- **Problem:** when a script prints `ADVISE problem:` (a `DC:VERIFY` check failed twice on the same
  error on a changed tree, or `error add` logged a summary already logged). `dc_review.py consult
  --kind problem --check <id> | --error <eN> --attempt "<what>: <result>"` (one per attempt so far).

The script writes `.agent/review/V<n>/brief.md` (capped, line ranges only, own output contract) and
prints the spawn line: `Consult brief: <rel>. Output JSON lines only.` Then record the reply with
`dc_review.py counsel --consult V<n> --from-transcript <agent id> --tokens <total_tokens from the
task notification>`. It prints one pick, or up to 3 hypotheses each with one discriminating check.
After acting, record what came of it: `counsel --consult V<n> --accepted yes|no --changed yes|no`
(problem: the next counted `dc_verify.py` attempt on that check sets `passed` itself and prints
`COUNSEL V<n>: passed yes|no (from verify)`; `--passed` is for a problem verify cannot see). It never
blocks `chunk done`. Replied consults with no verdict show in `dc_project.py next` as `Consult: N await verdict`.
A direction brief also carries the charter's purpose, out_of_scope and never lines.

- Cap: 2 consults per chunk (per milestone before chunks exist); a third needs the user's words
  (`--user-ok "<their words>"`). After 2 failed advised attempts on one problem, `STUCK:` says stop
  and go to the user.
- A host without subagents passes `--no-subagents`: it prints `CONSULT SKIP`; never advise yourself
  inline. Record the decision with `advice skip: no subagents`.
- Trial: the first 10 answered consults print a `TRIAL` line (accepted, changed, passed next attempt,
  tokens per run). `TRIAL DONE` says switch off or tighten when under 1 in 5 is accepted or runs
  average over 60k tokens. Off: `dc_review.py config --consult off` (sources are still required).
  `dc_review.py trial` reprints this project's trial; `trial --all` adds one line per registered project
  (active and complete) and a pooled `TRIAL ALL` verdict.
- Machine-wide default: `dc_review.py config --consult on|off --machine` writes `consult` in
  `~/.drainclamp/config.json`; a project's own `config --consult` still wins. `config` names the source.

Chunk notes stay in the sidecar. `DC:LOG` gets **one** line per milestone, at close, with the status flip in one guarded call:
`dc_state.py --close <m> --log "<one sentence>"` (`--mark <m>=active|pending|done` for other flips).

## Auto-commit

Each completed step is committed on its own, so work is never lost and never mixed.

```
dc_project.py chunk start  --milestone <m> --id <c>   # before the first edit: snapshots files already edited
dc_project.py commit --milestone <m> --chunk <c> [--verified] [--paths "x;y"] [--trailer "<line>"]
dc_project.py config [--autocommit on|off] [--clean-tree on|off] [--verify-cmd "<cmd>"] [--review-required on|off]
```

Order at the end of a step: **verify** (the `DC:VERIFY` tier; a passing `dc_verify.py` record for the
current files counts, and `--verified` is the override when the check ran outside `dc_verify.py`; it never gets past a
recorded fail on the same file content (a commit does not lift it): run the tier the refusal names again),
**scan** (PII/secrets on the exact staged diff, built in), **commit**, **log** the hash, then the compact
line. `chunk done --commit [--verified] [--paths/--trailer/--subject]` does all of it in one call and
prints, in order: `COMMITTED: <hash> <subject> (<n> file(s))` or `NOT COMMITTED: <reason>`, the tick
(the hash is prefixed to `--note`; a hash alone is no note, and `--compact-check` stays unsafe until the
last finished chunk has one), the boundary lines, then the `Clear:` line, left out when the
boundary already said PURGE or closed the milestone. A refused commit leaves the chunk unticked:
fix the reason and rerun, or tick it with plain `chunk done`. A step with nothing to commit is
ticked. With auto-commit off it reports that and still ticks. `commit` alone stays for
a milestone with no chunks.

- Committed: files changed since `chunk start` inside the chunk's targets (plus `--paths`). A file
  already edited at `chunk start` is never committed; another session's staged files never ride along.
- Not committed, with a one-line reason: not verified (no record, it failed, or files changed since the check), PII hit (kinds and paths only),
  merge, rebase, cherry-pick or bisect in progress, detached HEAD, locked index, a file over 5 MB or a
  new binary (needs the user's go), opt-out (`--autocommit off`), no `chunk start` snapshot, a step file edited after the PII scan.
- CODEOWNERS (root, `.github/`, `docs/`) or `--review-required on`, on the default branch: the commit
  goes to `dc/<project>-<milestone>` and the output says `PR needed`. If that branch already exists at another commit, nothing is committed: switch to it first.
- `--clean-tree on`: the fast check runs in a temporary worktree at the candidate commit first, so a
  pass cannot depend on an uncommitted file. The command is `--verify-cmd` (approved on this machine when set; a sidecar-only value is refused) or the first fast-tier `DC:VERIFY` entry: an allowlisted runner outside the repo, run in its `cwd`.
- Never pushes, tags, deploys, resets or skips hooks. A hook refusal is reported as is. Undo is `git revert`.

## Reading

Rules 1 and 3 of `SKILL.md` in one line: index, then read the one range you need. A chunk's
`path::symbol` target is that range.

| Situation | Read |
|---|---|
| file ≤120 lines | the whole file |
| needed span ≥50% of the file | the whole file |
| known target under 50% | one contiguous range (`dc_chunk.py --symbol`, or a plain ranged read) |
| target still unknown after indexing | the whole file, then narrow |

Never split one known range into several micro-chunks: each chunk is another turn, and every turn
re-sends the whole context. `dc_chunk.py` refuses an ambiguous symbol rather than guessing — supply
`--path` or `--match`, because confidently reading the wrong `handle()` is worse than an error.

## Verification tiers

```
dc_verify.py --tier fast        # during the loop: diff-scoped tests + check-only refiners
dc_verify.py --tier milestone   # at milestone close: the DC:VERIFY list
dc_verify.py --tier final       # full suite and full lint
dc_verify.py --tier fast --fix  # repair loop
```

`--fix` gives pytest `--ff -x`, stops at the first failing check, and saves no tier record or
pass. `dc_selftest.py --fix` does the same for the suite matrix. In classic mode
`dc_selftest.py --fix` is off (the run goes on as without it) and `dc_verify.py --fix` adds no `--ff -x`.

The changed-file set is staged + unstaged + renamed + untracked, respecting ignore rules;
`--base REF` adds what was committed since REF. When no usable change set exists, configured checks run
unscoped rather than an empty set being reported as a pass.

| Verdict | Meaning | Exit |
|---|---|---|
| `PASS` | ran and passed under its own verdict rule | 0 |
| `FAIL` | ran and failed | 2 |
| `MISSING-REQUIRED` | configured runner is not installed | 3 |
| `UNSAFE-COMMAND` / `APPROVAL-REQUIRED` | nothing was executed | 4 |
| `TIMEOUT` | killed with its process tree | 5 |
| `NO-CHECKS-RUN` | nothing ran — never green | 6 |
| `NOT-RUN` | never got its turn in the queue; never a pass | 6 |
| `NO-STATE` | no state, no roadmap row, or no decisions; nothing executed — never green | 6 |

## Test rules

`dc_project.py brief` gives these to every builder.

- pytest runs full suites side by side (`-n`).
- A test that fails only side by side: run it alone, then fix what it shares. `-n` stays.
- While working, run the changed tests only, last failures first (`--lf`, `--ff`).
- Run the full suite once, on the joined code.
- One full run at a time per PC, and one git-heavy suite at a time: the one queue holds this.
- Run every check as `python "<scripts>/dc_run.py" run -- <command>`.
- Wait by the background task's own notice, else `dc_run.py wait <log>`. No sleep loops, never a
  sleep-and-grep loop.
- Nothing a run starts may outlive it.

## The run command

`dc_run.py run -- <command>` gives a full check its turn in one queue per PC, a time limit
(`--timeout`, default 1200 s, the wait outside it), clean-up of everything it started, and a last
line `DCRUN: exit N, waited Xs, ran Ys, processes P` (or `processes: not counted on this system`). No turn within `--max-wait` (default 1800 s)
is NOT RUN (exit 6). Lint, type checks, pytest on one or two test files and a selftest `--only` of
one or two suites skip the queue, unless the command last took over 120 s. No flag skips it.

`dc_run.py wait <log>...` is one process that waits for that last line in each log.

`~/.drainclamp/run.json` is `{"places": 1, "floor_gb": 2.5, "classic": false}`: how many full runs
at once, the free memory needed to start one, and the way back. With `"classic": true`,
`dc_verify.py` and `dc_selftest.py` run with no queue, no reuse of passes and no added `-n`.

## Reporting a failure

Keep the first failing assertion plus first-party frames. Drop library frames, full logs and
unchanged diff context — the full log is already at `.agent/verify.log`.

A failure here emits **no** Gate 5 terminator and does not mark the milestone `done`. It also cannot
retroactively unsay Gate 2's success sentence: that gate reported what it did at the time.

## Conductor build

Independent chunks build in parallel on their own worktrees. You plan, brief, merge, review.

1. The fan-out test is mandatory: `chunk start` runs it and prints `FAN-OUT <m>: ...` once per
   new verdict. `dc_project.py fanout --milestone <m>` shows it on demand.
2. Go parallel on `PARALLEL:`. `chunk start` refuses a picked chunk until you either build the
   batch as below, or pass `--sequential "<reason>"` (no subagents, the user said so); the
   reason is recorded once per milestone. `SEQUENTIAL: <reason>` means build in order.
   Chunks under `then in order after the merge:` wait and are built in order once the batch is merged.
3. At most 8 builders. Brief each with `dc_project.py brief --milestone <m> --chunk <c>`.
   Full suites and other heavy commands (compiles) share the one queue of `dc_run.py run`
   (places in `run.json`, default 1). One builder, one chunk.
4. Use host subagents with worktree isolation. A repo outside the host folder: make
   `<repo>/.worktrees/<project>-<chunk>` by hand and remove it after merge.
5. Builder commits stay local on `dc/*`; the push gate refuses them. Over budget: stop, report.
6. Merge in `dc_project.py merge-order` order. Run the full `DC:VERIFY` once on the merged
   result, then one Gate 6 review of the combined diff.
7. Fix tickets go back to the same builder. After merge, remove the worktrees and `dc/*` branches.
8. No subagents: `SEQUENTIAL: host has no subagents`; build in order.
9. The Workflow tool only when the user explicitly asks.
