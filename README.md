# DrainClamp & Build

A token-minimal architect and auditor skill for **Claude Code**, **Codex**, and **Grok**.

A session gate plus seven conditional gates over one repository change (the seventh an optional adversarial review), with durable state on disk so the work survives a
context reset. Stdlib-only Python 3. No third-party dependencies.

> **Status: feature complete.** Every gate has a script and a reference, `dc_install.py` installs the
> skill without ever clobbering what it does not own, and the read-only `dca-scout` subagent plus the
> Gate 6 review roster ship for hosts that expose subagents.

## Why

Token spend is **resident context × turns remaining**, discounted by cache hit rate — not bytes read
once. Three consequences drive the whole design:

| Naive rule | Why it backfires | What this does instead |
|---|---|---|
| Purge after every task | `/clear` and `/compact` destroy the cached prefix; every later task reloads state at full price | Purge only at a real milestone boundary with known overlap < 0.20 |
| Hard line cap on every read | A 300-line file in 8 chunks is 8 full context re-sends | Index first, then one contiguous range; full read when the file is small or mostly needed |
| Ban full-file reads | Blind spots, then re-reads | `dc_map.py` turns a large file into a symbol index, then you read the one range you need |

## The gates

| # | Gate | Runs when | Skipped when |
|---|---|---|---|
| S | Session | every invocation, before Gate 0 | never |
| 0 | Audit | `.agent/audit.json` fails the freshness test | cache is fresh |
| 1 | Grill | a choice would materially change implementation | fully specified |
| 2 | Externalise | state missing, stale, or roadmap changed | valid state exists |
| 3 | Select checks | verification config changed, or `DC:VERIFY` empty | fingerprint unchanged |
| 4 | Implement | always | — |
| 5 | Reset | at a real milestone boundary | mid-milestone |
| 6 | Review | review mode on, at milestone close (after 3, before 5), or on request | mode `off` (the default) |

Each gate loads only its own reference file. The skill body stays small; the detail is paged in on
demand.

Gate S exists because durable state is portable between agents, and that cuts both ways. A session
opened in a repository another agent had been working in used to resume it silently — the state was
found, the pipeline continued, and nothing said whose work it was. Gate S turns that into a
question:

```
DRAINCLAMP: what are you working on now?
  (1) - lightyear-qbo — C:/Projects/lightyear-qbo (last worked 2026-08-11, 4/7 done, review: 2 blocking)
  (2) - drainclamp-build-adhd — C:/Projects/drainclamp-build-adhd (last worked 2026-08-13, 6/6 done)
  (3) - a new project
  (4) - mark a project complete
  (5) - reopen a completed project
Reply with a number. No gate runs until you do.
```

The menu is printed by `dc_session.py`, not described in `SKILL.md`, so the always-loaded skill body
pays about 55 tokens for the gate and nothing for its output. It lists every active project with
its full path, so two checkouts of the same name stay distinct, and flags one whose Gate 6 findings
still block it. `--forget` drops an index entry without touching the repository it points at.
Action numbers continue past the last project, so they never collide with one.

After a gap, run `dc_audit.py`, `dc_state.py --resume-view`, then `dc_project.py next`.
The read-only view preserves architecture, decisions and checks, but shows only open roadmap
rows plus the last done row, all done ids, and the last five log lines. `SHOWING n/N` reports
what was omitted. Use the full state file for Gate 2 edits. Disjoint chunk boundaries retain
context when finished target files total fewer than 240 lines; `--context-high` overrides this.

## Design commitments

These are the parts worth stealing even if you never install it.

**Never claim an event that did not happen.** No CLI lets a session `/clear` or `/compact` itself
(a swarm coordinator can only end a lead it started and start a fresh one), so
Gate 5 *recommends* a purge and prints the resume instruction. Only a genuinely fresh session may
say a reset occurred. Nothing ever emits a `[SYSTEM: …]` prefix — that impersonates the host.

**Missing data never defaults to PURGE.** `overlap = |intersection(completed, next)| / |next|`. No
completed milestone means the overlap is *undefined*, not zero — otherwise every project's first
milestone would render a confident `0%` and recommend throwing away context.

**The repository is not an authority.** `DC:VERIFY` is command text stored in a repo file. Schema v1
stores no trust or verdict field, because a stored value is forgeable; both are derived in code.
Unknown keys are rejected rather than ignored. A command outside the runner allowlist is never
executed by the verifier: it prints an `APPROVAL-REQUIRED` record with a digest, the agent runs it
through the host's own approval path where the user can see it, and the outcome is recorded against
that digest — so editing the entry invalidates its approval.

**Exit 0 is not universally a pass.** `gofmt -l` exits 0 while listing the files it would rewrite,
so each allowlisted check declares how its verdict is read. A tier where nothing actually ran
reports `NO-CHECKS-RUN`, never green.

**A cache is only worth having if it knows when it is stale.** The audit re-runs unless all five
hold: schema and root, HEAD, the content fingerprint of dirty and untracked files, the
verification-config fingerprint, and the TTL. HEAD plus a TTL would sail through an entire working
session of uncommitted edits.

**Caps never masquerade as results.** Truncated output carries `SHOWING n/N`, `TRUNCATED n/N`, or
`COVERAGE: partial`. The symbol index is explicitly advisory — never proof a symbol does not exist.

**Ambiguity is refused, not guessed.** `dc_chunk.py --symbol handle` in a repo with two `handle`
functions lists both and exits non-zero. Confidently reading the wrong implementation is the failure
it exists to prevent.

**Instruction surfaces are never touched.** `AGENTS.md`, `CLAUDE.md`, `.gitignore` and
`.git/info/exclude` are only ever written on an explicit request. `.agent/` is created freely; if it
is unignored you get one warning and nothing else.

## Scripts

| Script | Does |
|---|---|
| `_dcio.py` | Atomic writes, PID-aware locking, generation checks, subprocess sandbox, output normalisation |
| `dc_map.py` | Symbol index: Python via stdlib `ast`, JavaScript via a bounded regex scanner; cached on `path + mtime_ns + size` |
| `dc_chunk.py` | Range reader; refuses ambiguous symbols; advises on read sizing |
| `dc_state.py` | Schema v1 state, read-only `--resume-view`, crash-recoverable log rollover, purge calculus, narrow promotion; `--compact-check` prints the one `Clear: Safe - Recommended|Not required yet (<reason>)` / `Clear: not yet: <reason>` line after a completed step (`--running`, `--pending-question` feed it); on Claude Code a PURGE says `/clear` and gives one prompt to paste |
| `dc_swarm.py` | Swarm mode, run by the coordinator only, with two or more project leads: `start`, `list`, `next`, `end`, `note`, `forget`. Each lead is its own Claude Code session in a named tab; its save is checked before it is ended and replaced |
| `dc_registry.py` | Cross-repository project index at `~/.drainclamp/projects.json`; prunes on read, never indexes a temp-directory repo, never trusts a corrupt file |
| `dc_session.py` | Gate S: the project menu (grouped for group repos), plus `--complete` and `--reopen`; session presence (a second session sees `IN USE: <session> (last active n min ago)`; entries over 2 hours are ignored) and `--handoff` (SendMessage on Claude Code, a paste line elsewhere) |
| `dc_project.py` | Project sidecar `.agent/drainclamp-project.json`: chunks with targets, errors, to-dos, time, tokens; `next` resume capsule; `create` / `complete` / `reopen` from a charter; `intake`: a new project's one-question-at-a-time readiness card, so Gate 2 starts with the decisions made (resumed projects never see it); `chunk start` / `commit --verified` / `config`: auto-commit of a verified step's own files (never a push) |
| `dc_skills.py` | Domain skills: lists skills from the repos in `skill_sources` (config.json), read from the published ref with `git show`; `set` marks the ones a project needs; `show` loads one. A project with none marked never loads one |
| `dc_pii.py` | PII push gate: scans every commit a push would publish (added lines, messages, file names, Office text), refuses unreadable binaries, never prints a value, fails closed; hashed allow rules in `.drainclamp-pii-allow`; `drift` flags pii-redact detector changes |
| `dc_pushgate.py` | Machine-wide push gate: `install` sets the global `core.hooksPath` to dispatchers that run `dc_pii.py` before every push and then each repo's own hooks; `status`; `check` is Gate P |
| `dc_tokens.py` | On-demand report: none / base / adhd across Claude, Codex and Grok; `--project` attributes Claude and Codex tokens to chunks and milestones. Aggregates only, never transcript text |
| `dc_audit.py` | Gate 0: five-part freshness test, depth-2 rollups, stack, dead-code candidates |
| `dc_plan.py` | Planning gate and fan-out rule, driven by `dc_project.py plan need/init/check/approve/waive` and `chunk start`: a milestone that fans out, has a large chunk, or runs 90+ min needs an approved `.agent/plans/<m>.md` before its first chunk starts; a chunk the fan-out test picks is not built in order without a recorded reason |
| `dc_review.py` | Gate 6: review packet, citation check, dedupe, suppression, agent cap, fixer scope, roadmap guard. Advisor gate: `consult` (direction or problem brief for `dca-advisor`), `counsel` (reply, disposition, 10-run trial log), `trial [--all]` (per project and pooled across the registry), `config --consult on|off --machine` (machine-wide default), the `DC:DECISIONS` source and advice check |
| `dc_verify.py` | Tiered verification, runner allowlist, approval handoff with digests tied to a tree fingerprint; a repeat failure of one check on a changed tree prints `ADVISE problem:` |
| `dc_selftest.py` | Materialises `tests/fixtures/`, runs the whole suite matrix |
| `dc_run.py` | `run -- <command>`: one full run at a time per PC (a queue), a time limit, clean-up of everything it started and a process count; `wait <log>` waits for its last line |
| `dc_reuse.py` | Reuses an identical full pytest or selftest pass for up to 24 h; any doubt runs it again, and a final run never reuses |
| `dc_testrepo.py` | Ready-made git repository for tests, built once and copied |
| `dc_install.py` | Links the skill into each host, installs `dca-scout` and the Gate 6 roster, refuses to touch anything it does not own; `--compact-reminder on\|off` (off by default) adds an idle reminder hook: Claude Code fires it about 60 seconds after a reply, a delay it does not let you change; `--resume-hook on\|off` (off by default) adds a `SessionStart(clear)` hook: after `/clear`, type `go` and the session resumes the project that just recommended a purge (matched by Claude Code process, else folder) |

### Measuring the overhead

No host exposes live context usage to a model — that is why Gate 5's `--context-high` is an
assertion rather than a measurement. Local transcripts are the one place the real numbers exist, so
`dc_tokens.py` reads them after the fact:

```
py -3 -B skills/drainclamp-build-adhd/scripts/dc_tokens.py
```

It reports three exclusive buckets (`none`, `base`, `adhd`) across Claude, Codex and Grok. Claude
uses session-median context/fresh values; Codex uses the final session token total, whose input
already holds the cached part, so cached tokens count once; Grok remains session-level and never
invents a cache split. Thin samples are marked `n<3`.

Use `--claude`, `--codex`, or `--grok` to isolate a host; `--transcripts` aliases `--claude`.

`--project <root>` attributes Claude and Codex tokens to that project's chunks and milestones. A call belongs to
a chunk when it lands after the previous chunk was ticked and by the time this one was, clipped to the
start of the tracked time session; calls in a session but between chunks are reported as outside.
`--save` stores the totals in the sidecar, where project-board can show them, with a per-host split.
Grok is left out (its transcripts carry no per-call timestamps), and untracked time is not counted,
so totals are a floor. One Claude API call is streamed as several transcript records; they are
counted once, by message and request id. A Codex rollout logs one `token_count` per call; a repeat
whose running total did not move is skipped.

The static table estimates resident `SKILL.md` and paged references (bytes/4; not a host bill).

The comparison is observational, not controlled, and is never a benchmark. The script is not wired into any gate and is not referenced from `SKILL.md`: a measurement tool that costs context on every invocation would be measuring a problem it had joined.

### The project sidecar

State schema v1 is frozen, so what the workflow tracks beyond the roadmap lives in
`.agent/drainclamp-project.json`: chunks under each milestone (each naming the files it touches, so
Gate 4 reads only those), errors, to-dos, build time and tokens. Every write bumps `rev`; a writer
holding an old revision is refused, never merged. `dc_project.py next` prints a dozen-line resume
capsule instead of the whole state file, and ticking a chunk runs a chunk-boundary purge check.
Its read hints are sized: a whole-file target over 120 lines is indexed first (`dc_map.py --path`),
then read one range.
When a milestone's chunks are done the capsule says whether Gate 6 must clear it first, so a resumed
agent learns about the review before its roadmap write is refused. It also lists advisor ideas still
waiting on you.

Dashboards are not DrainClamp's job. project-board is a separate tool that reads
DrainClamp's project list and these files (never writing them) and adds status, % complete, value and
your time across every project, DrainClamp or not. When it creates, completes or reopens a DrainClamp
project it calls `dc_project.py create` / `complete` / `reopen`, the same commands you can run yourself.

### Gate 6: adversarial review

Optional, off by default (`dc_review.py config --mode milestone|final`). With it on, a milestone
cannot be marked `done` until a review round clears it. Per round, at most six subagent runs:

| Role | Agent | Model | Job |
|---|---|---|---|
| critic A, critic B | `dca-critic` | sonnet, high | correctness lens; safety lens |
| checker | `dca-checker` | haiku, medium | goal met, every new branch tested |
| refuter, re-check | `dca-refuter` | sonnet, high | disprove each finding; confirm each fix |
| fixer | `dca-fixer` | sonnet, medium | apply the user-approved ticket exactly, nothing else |
| advisor | `dca-advisor` | opus, high | after a pass: up to 5 grounded improvements against the build's purpose |

The main session (Opus, high effort, by default) orchestrates and adjudicates, and the user makes
every fix / waive / dismiss call. Accuracy comes from independence: two lenses, then a refuter that
defaults to `REFUTED`. Cost stays low because:

- Gate 3 must be green first.
- The packet is built by a script, so agents read one file rather than the conversation.
- `ingest --from-transcript` reads each reply from the agent's own log: a Claude Code subagent
  transcript (or its agent id), or a Codex spawned agent's rollout (or its thread id), whose role
  must match. Findings never round-trip through the orchestrator's output, and the run's token
  counts are stored on the round; `dc_review.py status` prints each round's total.
- Each finding's quoted evidence is checked against the file before any model reads it.
- Duplicates merge, and waived or dismissed findings never come back.
- The fixer's file scope is checked by hash, not trust.

Findings live in the sidecar under `review`, which project-board shows as an "Adversarial review"
section.

The advisor is a separate, non-blocking step. After a review passes (by default only the final one),
one fresh Opus agent weighs the build against its stated purpose and proposes up to five
improvements. Each must cite the purpose line it serves and evidence the script can check. You
accept each one (a small one becomes a to-do, a bigger one a roadmap row), deny it (with a reason,
and it never comes back) or shelve it (it comes back next time). The board lists them under
"Improvement ideas".

Use the real `dca-*` agent types, not a general-purpose stand-in. Their short tool lists cut each
run's fixed overhead: a stand-in measured about 45k tokens before reading anything.

### The sandbox

Never a shell. argv arrays only, `cwd` resolved and required to sit at or beneath the repo root,
per-command timeout with **process-tree** termination, UTF-8 decoded with replacement, byte-capped,
ANSI and control characters stripped, line lengths capped — every cap explicitly marked.

Two different argv checks, because they solve different problems. `check_argv` guards our own calls
and only constrains the executable: without a shell, `python -c "import sys; sys.exit(3)"` is
perfectly safe and blocking it would buy nothing. `check_repo_argv` guards entries read out of a
repository file, where a metacharacter means the author expected shell parsing they will never get,
so the command would run as something other than it reads as.

Neither is the security boundary. Safety comes from never using a shell and from the runner
allowlist — `python -c` can do anything at all without a single metacharacter in sight.

### Crash-recoverable log rollover

`DC:LOG` caps at 20 entries; the rest move to `.agent/drainclamp-log-archive.md`. Two files cannot
be updated atomically together, so the order is chosen so a crash **duplicates rather than loses**:
archive first and fsync, then replace the state file. A crash in between leaves entries in both, and
the next mutation reconciles them by id. There is no ordering that loses an entry.

### Windows note

`os.replace()` fails with `PermissionError` while *any* process holds the destination open —
including read-only holders like OneDrive, an editor, or the search indexer. `atomic_write` retries
briefly, then fails loudly. A partial file is never written.

The same rule bites lock files. A waiter that reads the lock to check its owner holds it open, and
then the owner's delete fails; a lock file being deleted can be neither opened nor created. So
`FileLock` retries its release, treats a delete-pending lock as busy rather than forbidden, and
checks for a dead owner once a second instead of on every poll.

## Group repos

One git repo may hold several projects in sub-folders (`payroll/leave`, `payroll/sleepover`). Each
keeps its own `.agent/` state, audit, map, registry entry and git scope.

- **Project root.** `_dcio.project_root()` walks up from `--root` (or the cwd) to the nearest folder
  holding `.agent/drainclamp-state.md` or an empty `.drainclamp-project` marker. With neither, an
  explicit `--root` inside the repo is honoured as given; otherwise the git top level, as before.
  Gate 2 writes the marker when the project is below the top level. Always pass `--root <project>`
  in a group repo. Hooks, worktrees and `.git` checks still use the top level (`repo_root()`).
- **Scoped git.** Status, diff, log and `ls-files` run in the project folder with `-- .`, and the
  audit and Gate 3 fingerprints include the folder prefix. A sibling's edits or commits are never a
  stale signal, a scope breach or audit cost.
- **Menu.** Projects show as `group › project` under a `[group]` heading; numbering is unchanged.
- **Siblings.** `dc_project.py next` prints `SIBLINGS: <n> uncommitted file(s) in other projects of
  this repo` when n > 0, with a worktree-per-session hint. It counts; it never touches those files.
- **Overview.** Gate S rewrites `<top level>/.agent/drainclamp-group.md` (one line per project: status,
  done/total milestones, last log date) as a read-only cache, never an authority.

Single-project repos are unchanged: same root, same git commands, no marker, no overview file.

## Install

### Claude Code plugin (recommended)

The repository is its own marketplace. Two commands, no clone:

```
/plugin marketplace add JesseAllomes/DrainClamp-Build-ADHD
/plugin install drainclamp-build-adhd@drainclamp-adhd
```

That installs the skill and the `dca-*` subagents together, and `/plugin update drainclamp-build-adhd`
pulls later versions. Claude Code copies the plugin into its own cache, so the install does not
track a checkout.

Use this **or** `dc_install.py` for Claude Code, not both — two definitions named
`drainclamp-build-adhd` is one too many. `dc_install.py --uninstall --host claude` removes the link
install if you are switching.

### Grok plugin

Grok reads `.grok-plugin/marketplace.json`, not Claude's `"source": "./"` catalog. From
PowerShell, no clone:

```powershell
grok plugin marketplace add JesseAllomes/DrainClamp-Build-ADHD
grok plugin install drainclamp-build-adhd --trust
grok plugin enable drainclamp-build-adhd
```

If the source is already added, refresh it first with
`grok plugin marketplace update DrainClamp-Build-ADHD`. Grok pins as
`drainclamp-build-adhd@DrainClamp-Build-ADHD` or
`drainclamp-build-adhd@jesseallomes/drainclamp-build-adhd` — not `@drainclamp-adhd`
(that qualifier is Claude Code's marketplace id).

Use this **or** `dc_install.py` for Grok, not both. `dc_install.py --uninstall --host agents`
removes the skill-link install if you are switching. Reload plugins (`r` in the Plugins
tab) or start a new session after install. The plugin brings the `dca-*` subagents too. To run
each Gate 6 role on its own Grok model (`dc_review.py config` shows the roster), pin them once from
the plugin's copy; this adds one marked block to `~/.grok/config.toml` and makes no skill link:

```powershell
py -3 -B (Get-ChildItem "$HOME\.grok\installed-plugins\drainclamp-build-adhd-*\skills\drainclamp-build-adhd\scripts\dc_install.py").FullName --host agents --agents-only
```

Re-run it after `grok plugin update` if the roster changed.

### Codex plugin

Codex reads the Claude catalog straight from git:

```powershell
codex plugin marketplace add https://github.com/JesseAllomes/DrainClamp-Build-ADHD.git
codex plugin add drainclamp-build-adhd@drainclamp-adhd
```

Codex plugins cannot ship subagents, so install Gate 6's roster once from the plugin's own copy.
It writes `~/.codex/agents/dca-*.toml`, each with its role's Codex model (`dc_review.py config`
shows the roster; `--project <repo>` uses that repo's override), and makes no skill link:

```powershell
py -3 -B "$HOME\.codex\plugins\cache\drainclamp-adhd\drainclamp-build-adhd\<version>\skills\drainclamp-build-adhd\scripts\dc_install.py" --host codex --agents-only
```

Update with `codex plugin marketplace upgrade drainclamp-adhd`, then re-run that line for the new
`<version>`: the agent files are copies, so they refresh only when the installer runs.

### Direct install (Claude Code, Codex, Grok)

Clone, then:

```powershell
py -3 -B skills/drainclamp-build-adhd/scripts/dc_install.py            # every host present
py -3 -B skills/drainclamp-build-adhd/scripts/dc_install.py --check    # what is installed, and is it healthy
py -3 -B skills/drainclamp-build-adhd/scripts/dc_install.py --uninstall
```

A link, so the install tracks the checkout: a junction on Windows (no admin needed), a symlink
elsewhere. Claude Code discovers skills through `~/.claude/skills/`, Grok through
`~/.agents/skills/`, and Codex reads `~/.codex/skills/`. A host with no directory of its own is
skipped rather than created — pass `--host codex` to install where the host is not set up yet.
Invoke with `/drainclamp-build-adhd` (Claude, Grok) or `$drainclamp-build-adhd` (Codex).

Claude Code reads only `~/.claude/skills/`, and a skill it cannot see fails silently: the install
reports success and the slash command simply never appears. `--check` is what catches that, so run
it after installing.

Where the host reads agent definitions — `~/.claude/agents/` for Claude Code — the read-only
`dca-scout` subagent is copied in alongside. `--no-agent` skips it.

The scout pins `model: haiku` rather than inheriting the parent's. It has three read-only tools and
a 50-line report cap, so the expensive judgement stays with the parent and the sweep does not pay
parent-model rates. Delegating a sweep is only a saving if the delegate is cheaper.

`--copy` installs a snapshot instead of a link, for a host that cannot link at all. It is never
chosen automatically: a copy goes stale silently, so re-running the installer is how it updates.

### Ownership

The installer removes or replaces only what it can prove it wrote — a link is ours when it resolves
to this checkout, a copy when the ledger records it and the tree still fingerprints to what we wrote.
Anything else is reported and left alone, and `--force` extends only to a copy we already own. A
directory somebody else put there is never overwritten, and never deleted, whatever flags you pass.

Removal never uses `shutil.rmtree` on a link. On Windows `rmtree` follows a junction and empties the
directory on the far side, which here would be the checkout itself; links are unlinked with `rmdir`
or `unlink`, and the test suite counts the source tree after every destructive path.

### PII push gate (once per machine)

```
py -3 skills/drainclamp-build-adhd/scripts/dc_pushgate.py install
```

Every `git push` on the machine, from any tool, then runs `dc_pii.py` first and is refused when
the commits being published carry PII or a secret (the report names file, line and kind, never
the value). Each repository's own hooks still run. `status` shows whether a repository is
covered (a repo with its own `core.hooksPath` is not); `uninstall` puts git back. Rerun
`install` after a plugin update so the copied scanner matches. Optional config keys in
`~/.drainclamp/config.json`: `pii_allow` (your own name and address), `pii_name_mode`
(`smart` default, `listed`, `context`, `all`), `pii_names_file` (a local list of real names),
`pii_redact_repo` (a pii-redact checkout, for `dc_pii.py drift`).

## Tests

Full checks take their turn in one queue per PC (`dc_run.py run`; no turn is NOT RUN, never a
pass). `~/.drainclamp/run.json` holds `{"places": 1, "floor_gb": 2.5, "classic": false}`;
`"classic": true` switches the queue, pass reuse and the added `-n` off. Never add a blanket
allow rule for `dc_run.py run`: it runs whatever follows `--`. In a repair loop, `--fix` on
`dc_verify.py` or `dc_selftest.py` stops at the first failure and saves no pass.

```powershell
py -3 -B skills/drainclamp-build-adhd/scripts/dc_selftest.py               # the whole matrix, up to 8 suites at once (--jobs 1: one by one)
py -3 -B skills/drainclamp-build-adhd/scripts/dc_selftest.py --materialise # fixtures only
```

Or one suite at a time:

```powershell
py -3 -B tests/t_dcio.py       # atomicity, locking, PID liveness
py -3 -B tests/t_sandbox.py    # argv, cwd containment, timeouts, normalisation
py -3 -B tests/t_state.py      # schema v1, purge calculus
py -3 -B tests/t_archive.py    # log rollover, crash recovery, promotion
py -3 -B tests/t_map.py        # ast + regex index, cache, verdicts, paging
py -3 -B tests/t_chunk.py      # ambiguity refusal, read sizing
py -3 -B tests/t_audit.py      # freshness test, rollups, dead-code candidates
py -3 -B tests/t_verify.py     # allowlist, verdict rules, approval handoff, stale records
py -3 -B tests/t_gatestate.py  # verification refuses to run against no plan
py -3 -B tests/t_deps.py       # milestone dependencies pick the next row
py -3 -B tests/t_stale.py      # a returning writer cannot erase what landed
py -3 -B tests/t_session.py    # registry and the Gate S menu
py -3 -B tests/t_project.py    # sidecar: chunks, errors, to-dos, time, capsule
py -3 -B tests/t_lifecycle.py  # create from a charter, complete, reopen (functions and CLI)
py -3 -B tests/t_tokens.py     # token buckets, dedupe, chunk attribution, no text leaks
py -3 -B tests/t_identity.py   # the checkout agrees about its own name
py -3 -B tests/t_structure.py  # the layout install and forks assume
py -3 -B tests/t_install.py    # ownership, refusal, never deleting the checkout
py -3 -B tests/t_selftest.py   # the fixtures themselves
py -3 -B tests/t_review.py     # Gate 6: packet, citations, merge, suppression, cap, scope, guard
py -3 -B tests/t_review_feed.py # the review block project-board reads
py -3 -B tests/t_review_e2e.py  # a live Gate 6 run (real agents) replayed: 3 planted defects, 1 decoy
py -3 -B tests/t_skeleton.py   # one change through the core gates
py -3 -B tests/t_group.py      # group repos: project root, scoped git, menu, siblings, overview
```

23 test suites, no third-party runner. Fixtures are generated, never hand-edited:
`dc_selftest.py --materialise` writes Python, JavaScript, an unsupported extension, malformed
source, paths with spaces, a Unicode filename, CRLF, a directory link, and a git repository with an
untracked file. The git fixture commits with a pinned identity and timestamp, so the same tree hashes
to the same HEAD on every run and every host — materialising twice is asserted to be a no-op. Anything
the platform refuses to create is reported as `SKIPPED` — a missing fixture that looks like a passing
test is the failure that guards against.

`dc_state.py` registers every repository it writes to (and `dc_project.py create` the one it makes),
so every suite points `DRAINCLAMP_HOME` at a temporary directory before it imports anything. As a
backstop, a registry outside the temp directory never indexes a repository inside it, and drops any
such entry it already holds: a stress harness's scratch repositories cannot flood the Gate S menu.
A harness that makes repositories anywhere else still needs its own `DRAINCLAMP_HOME`.

## License

MIT.
