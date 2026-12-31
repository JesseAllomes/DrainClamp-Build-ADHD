#!/usr/bin/env python3
"""Durable DrainClamp state: `.agent/drainclamp-state.md`, schema v1.

Every mutation is one locked transaction: acquire -> re-read the whole file ->
modify one section -> validate the generation -> atomically replace -> release.
The lock is held only for that window, never while scanning.

DC:LOG is capped. Overflow moves to `.agent/drainclamp-log-archive.md` in a
crash-recoverable order: archive first and fsync, then replace the state file.
An interruption between the two leaves duplicates, never a gap, and the next
mutation reconciles them by id.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import _dcio
import dc_registry
from _dcio import DcError, GenerationMismatch

SECTIONS = ("ARCH", "DECISIONS", "ROADMAP", "VERIFY", "LOG")
HEADER_RE = re.compile(
    r"^<!--\s*drainclamp-build:\s*state;\s*schema=(\d+);\s*generation=(\d+)\s*-->\s*$"
)
VERIFY_KEYS_REQUIRED = {"id", "argv", "cwd", "tier"}
VERIFY_KEYS_OPTIONAL = {"timeout_s"}
VERIFY_TIERS = {"fast", "milestone", "final"}
LOG_ENTRY_RE = re.compile(r"^-\s+(\S+)\s+([0-9a-f]{8})\s+(.*)$")
ROADMAP_STATUSES = {"pending", "active", "done"}
PURGE_THRESHOLD = 0.20
LOG_CAP = 20
ARCHIVE_NAME = "drainclamp-log-archive.md"
RESUME_NAME = "drainclamp-resume.md"
ARCHIVE_HEADER = (
    "<!-- drainclamp-build: log archive; schema=1 -->\n"
    "# DrainClamp log archive\n"
    "\n"
    "Overflow from DC:LOG, keyed by the 8-character entry id. Logically\n"
    "append-only. Never auto-loaded into context, and never read during resume —\n"
    "resume uses `.agent/drainclamp-state.md` alone. This file is for forensics.\n"
)
PROMOTE_MARKER = "DRAINCLAMP:CONSTRAINTS"


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


class State:
    """Parsed state file. Malformed input raises; it is never auto-repaired."""

    def __init__(self, schema: int, generation: int, prologue: str,
                 sections: dict[str, str], layout: list[tuple[str, str]]):
        self.schema = schema
        self.generation = generation
        self.prologue = prologue
        self.sections = sections
        self.layout = layout

    @classmethod
    def parse(cls, text: str) -> "State":
        lines = text.splitlines()
        if not lines:
            raise DcError("state file is empty; expected a schema header")
        header = HEADER_RE.match(lines[0])
        if not header:
            raise DcError(
                "state file header missing or malformed; expected "
                "'<!-- drainclamp-build: state; schema=1; generation=N -->' on line 1"
            )
        schema, generation = int(header.group(1)), int(header.group(2))
        if schema != _dcio.SCHEMA_VERSION:
            raise DcError(
                f"state schema {schema} is not supported by this build "
                f"(expects {_dcio.SCHEMA_VERSION}); refusing to rewrite it"
            )

        body = "\n".join(lines[1:])
        sections: dict[str, str] = {}
        seen: list[str] = []
        for name in SECTIONS:
            opens = [m.start() for m in re.finditer(rf"<!--\s*DC:{name}\s*-->", body)]
            closes = [m.start() for m in re.finditer(rf"<!--\s*/DC:{name}\s*-->", body)]
            if len(opens) != 1 or len(closes) != 1:
                raise DcError(
                    f"DC:{name} must appear exactly once as a matched pair "
                    f"(found {len(opens)} open, {len(closes)} close)"
                )
            if closes[0] < opens[0]:
                raise DcError(f"DC:{name} close marker precedes its open marker")
            seen.append(name)

        order = sorted(
            SECTIONS,
            key=lambda n: re.search(rf"<!--\s*DC:{n}\s*-->", body).start(),
        )
        if tuple(order) != SECTIONS:
            raise DcError(
                "sections are out of order; expected "
                + " -> ".join(SECTIONS)
                + ", found "
                + " -> ".join(order)
            )

        layout: list[tuple[str, str]] = []
        cursor = 0
        for name in SECTIONS:
            open_m = re.search(rf"<!--\s*DC:{name}\s*-->", body)
            close_m = re.search(rf"<!--\s*/DC:{name}\s*-->", body)
            layout.append(("gap", body[cursor:open_m.start()]))
            sections[name] = body[open_m.end():close_m.start()].strip("\n")
            layout.append(("section", name))
            cursor = close_m.end()
        layout.append(("gap", body[cursor:]))
        return cls(schema, generation, "", sections, layout)

    def render(self, generation: int) -> str:
        out = [f"<!-- drainclamp-build: state; schema={self.schema}; "
               f"generation={generation} -->"]
        body = []
        for kind, value in self.layout:
            if kind == "gap":
                body.append(value)
            else:
                content = self.sections[value]
                inner = f"\n{content}\n" if content else "\n"
                body.append(f"<!-- DC:{value} -->{inner}<!-- /DC:{value} -->")
        out.append("".join(body))
        text = "\n".join(out)
        return text if text.endswith("\n") else text + "\n"


def template_text() -> str:
    tpl = Path(__file__).resolve().parent.parent / "assets" / "state.template.md"
    body = _dcio.read_text(tpl)
    if body is None:
        raise DcError(f"state template missing at {tpl}")
    return body


# --------------------------------------------------------------------------
# Section validation
# --------------------------------------------------------------------------


def validate_verify_block(raw: str) -> list[dict]:
    """Parse DC:VERIFY. Unknown keys are rejected, never ignored."""
    stripped = raw.strip()
    if not stripped:
        return []
    fence = re.search(r"```(?:json)?\s*\n(.*?)\n```", stripped, re.DOTALL)
    payload = fence.group(1) if fence else stripped
    try:
        entries = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise DcError(f"DC:VERIFY is not valid JSON: {exc}") from exc
    if not isinstance(entries, list):
        raise DcError("DC:VERIFY must be a JSON array")

    ids: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"DC:VERIFY[{index}]"
        if not isinstance(entry, dict):
            raise DcError(f"{where} must be an object")
        keys = set(entry)
        missing = VERIFY_KEYS_REQUIRED - keys
        if missing:
            raise DcError(f"{where} missing required key(s): {', '.join(sorted(missing))}")
        unknown = keys - VERIFY_KEYS_REQUIRED - VERIFY_KEYS_OPTIONAL
        if unknown:
            raise DcError(
                f"{where} has unknown key(s): {', '.join(sorted(unknown))}. "
                "Schema v1 stores no trust or verdict field — those are derived in "
                "code. Adding a field requires schema 2."
            )
        if not isinstance(entry["argv"], list) or not entry["argv"]:
            raise DcError(f"{where} 'argv' must be a non-empty array, never a string")
        if not all(isinstance(part, str) for part in entry["argv"]):
            raise DcError(f"{where} 'argv' must contain only strings")
        if entry["tier"] not in VERIFY_TIERS:
            raise DcError(
                f"{where} 'tier' must be one of {', '.join(sorted(VERIFY_TIERS))}"
            )
        if not isinstance(entry["cwd"], str):
            raise DcError(f"{where} 'cwd' must be a string")
        if entry["id"] in ids:
            raise DcError(f"{where} duplicate id '{entry['id']}'")
        ids.add(entry["id"])
    return entries


def parse_roadmap(raw: str) -> list[dict]:
    """Rows of `| id | goal | files | status |`, optionally `| deps |`.

    The fifth column is optional and semicolon-separated. A four-column table
    parses exactly as it always did -- the loop already tolerated extra cells
    and ignored them -- so existing state files need no migration and the
    schema does not move.

    Dependencies are what let the purge calculus tell *which* pending milestone
    comes next. With several pending and nothing to order them, the calculus
    can only report `multiple eligible next milestones` and hold a context it
    might have been able to release.
    """
    rows: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 4:
            continue
        if cells[0].lower() == "id" or set(cells[0]) <= {"-", ":"}:
            continue
        files = [f.strip() for f in cells[2].split(";") if f.strip()]
        status = cells[3].lower()
        if status not in ROADMAP_STATUSES:
            raise DcError(
                f"DC:ROADMAP row '{cells[0]}' has status '{cells[3]}'; "
                f"expected one of {', '.join(sorted(ROADMAP_STATUSES))}"
            )
        deps = [d.strip() for d in cells[4].split(";") if d.strip()] if len(cells) > 4 else []
        rows.append({"id": cells[0], "goal": cells[1], "files": files,
                     "status": status, "deps": deps})
    validate_deps(rows)
    return rows


def resume_text(state: "State", generation: int) -> str:
    """Render a bounded re-entry projection; the full state remains authoritative."""
    rows = parse_roadmap(state.sections.get("ROADMAP", ""))
    done = [r["id"] for r in rows if r["status"] == "done"]
    active = [r for r in rows if r["status"] == "active"]
    pending = [r for r in rows if r["status"] == "pending"]
    finished = ", ".join(done) if done else "none"
    live = f'{active[0]["id"]}: {active[0]["goal"]}' if active else "none"
    done_ids = set(done)
    eligible = [r for r in pending if set(r["deps"]).issubset(done_ids)] or pending
    if eligible:
        next_step = f'{eligible[0]["id"]}: {eligible[0]["goal"]}'
    elif rows and len(done) == len(rows):
        next_step = "project complete"
    else:
        next_step = "no roadmap action available"
    return (
        "# DrainClamp resume capsule\n"
        f"{_dcio.LOAD_LINE}\n"
        f"Done: {finished}\n"
        f"In progress: {live}\n"
        f"Next: {next_step}\n"
        f"Generation: {generation}\n"
    )


# A repository path in an ARCH line: at least one folder/ (a bare "Node.js" is a name, not a
# path), no glob, not under ~ or a dot folder (runtime files), not part of a Windows \ path.
ARCH_PATH_RE = re.compile(r"(?<![\w./~*\\-])((?:[\w-][\w.-]*/)+[\w-][\w.-]*\.(?:py|js|cjs|mjs|ts|html|css|md|json|toml|ya?ml|sh|ps1))(?![\w*/\\-])")
ARCH_STALE_SHOWN = 8


def arch_stale(arch: str, root: Path) -> str | None:
    """`ARCH STALE: <paths> not on disk` for DC:ARCH paths that name no file under the root and no
    tracked file ending in them (ARCH paths are often relative to a sub-folder). Never edits."""
    try:
        done = subprocess.run(["git", "ls-files"], cwd=str(root), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30)
        tracked = done.stdout.splitlines() if done.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        tracked = []
    stale: list[str] = []
    for rel in dict.fromkeys(m.group(1) for m in ARCH_PATH_RE.finditer(arch)):
        # the index only finds where a sub-folder path lives; the file must still be on disk
        if (root / rel).exists() or any(t.endswith("/" + rel) and (root / t).exists() for t in tracked):
            continue
        stale.append(rel)
    if not stale:
        return None
    more = f" (+{len(stale) - ARCH_STALE_SHOWN} more)" if len(stale) > ARCH_STALE_SHOWN else ""
    return (f"ARCH STALE: {', '.join(stale[:ARCH_STALE_SHOWN])}{more} not on disk: "
            "prune these DC:ARCH lines")


def resume_view(state: "State", root: Path | None = None) -> str:
    """Project saved state without loading completed-row history or old logs. With `root`, an
    `ARCH STALE` line names architecture paths no longer on disk."""
    rows = parse_roadmap(state.sections["ROADMAP"])
    done = [row for row in rows if row["status"] == "done"]
    last_done = done[-1:]  # Roadmap order, as in the existing purge calculus.
    selected = [row for row in rows if row["status"] != "done" or row in last_done]
    logs = log_lines(state.sections["LOG"])
    decisions = [ln for ln in state.sections["DECISIONS"].split("\n") if ln.strip()]
    standing = [f"D{n}: {ln}" for n, ln in enumerate(decisions, 1)
                if not SUPERSEDED.search(ln.rstrip())]  # original numbers, as Gate 6 prints them
    lines = [f"# DrainClamp resume view (schema={state.schema} generation={state.generation})",
             f"ROADMAP: SHOWING {len(selected)}/{len(rows)} rows; LOG: SHOWING {min(5, len(logs))}/{len(logs)} lines; "
             f"DECISIONS: SHOWING {len(standing)}/{len(decisions)} ({len(decisions) - len(standing)} superseded)",
             "Done: " + (", ".join(row["id"] for row in done) or "none")]
    for section in ("ARCH", "DECISIONS", "VERIFY"):
        body = "\n".join(standing) if section == "DECISIONS" else state.sections[section]
        lines.extend([f"<!-- DC:{section} -->", body, f"<!-- /DC:{section} -->"])
        stale = arch_stale(body, root) if section == "ARCH" and root is not None else None
        if stale:
            lines.append(stale)
    lines.extend(["<!-- DC:ROADMAP -->", "| id | goal | files | status | deps |",
                  "|---|---|---|---|---|"])
    for row in selected:
        lines.append(f"| {row['id']} | {row['goal']} | {';'.join(row['files'])} | {row['status']} | {';'.join(row['deps'])} |")
    lines.extend(["<!-- /DC:ROADMAP -->", "<!-- DC:LOG -->", *logs[-5:], "<!-- /DC:LOG -->"])
    return "\n".join(lines) + "\n"


def write_resume_capsule(agent: Path, state: "State", generation: int) -> None:
    """Write the small re-entry projection after the authoritative state write."""
    _dcio.atomic_write(agent / RESUME_NAME, resume_text(state, generation))


def validate_deps(rows: list[dict]) -> None:
    """Reject a dependency graph that cannot be satisfied.

    A dependency naming a milestone that does not exist, or a cycle, makes the
    roadmap unorderable. Both are reported rather than repaired: a roadmap that
    silently drops an edge is worse than one that refuses to parse, because the
    calculus would then order milestones by a graph the author never wrote.
    """
    known = {r["id"] for r in rows}
    for row in rows:
        for dep in row["deps"]:
            if dep == row["id"]:
                raise DcError(f"DC:ROADMAP row '{row['id']}' depends on itself")
            if dep not in known:
                raise DcError(
                    f"DC:ROADMAP row '{row['id']}' depends on '{dep}', "
                    "which is not a milestone in this roadmap"
                )

    # Iterative peel: whatever cannot be removed is in, or behind, a cycle.
    remaining = {r["id"]: set(r["deps"]) for r in rows}
    while True:
        free = [rid for rid, deps in remaining.items() if not deps]
        if not free:
            break
        for rid in free:
            del remaining[rid]
        for deps in remaining.values():
            deps.difference_update(free)
    if remaining:
        raise DcError(
            "DC:ROADMAP has a dependency cycle involving: "
            + ", ".join(sorted(remaining))
        )


# --------------------------------------------------------------------------
# DC:LOG cap and archive
#
# Two files cannot be updated atomically together, so the order is chosen so
# that a crash duplicates rather than loses:
#
#   1. append the overflow entries to the archive, fsync
#   2. replace the state file without them
#
# A crash between 1 and 2 leaves those entries in *both* files. The next
# mutation notices the overlap by id and drops them from the active log. A crash
# before 1 changes nothing. There is no ordering that loses an entry.
# --------------------------------------------------------------------------


def log_lines(section: str) -> list[str]:
    return [line for line in section.splitlines() if line.strip()]


def entry_id(line: str) -> str | None:
    match = LOG_ENTRY_RE.match(line.strip())
    return match.group(2) if match else None


def archive_path(agent: Path) -> Path:
    return agent / ARCHIVE_NAME


def archived_ids(agent: Path) -> set[str]:
    text = _dcio.read_text(archive_path(agent))
    if text is None:
        return set()
    return {i for i in (entry_id(line) for line in text.splitlines()) if i}


def archive_append(agent: Path, entries: list[str]) -> int:
    """Append entries not already present. Idempotent by id.

    Returns how many were actually written. Durable before it returns, so the
    caller may then drop them from the active log.
    """
    path = archive_path(agent)
    existing_text = _dcio.read_text(path)
    known = archived_ids(agent)
    fresh = [line for line in entries if (eid := entry_id(line)) and eid not in known]
    if not fresh:
        return 0
    body = existing_text if existing_text is not None else ARCHIVE_HEADER
    if not body.endswith("\n"):
        body += "\n"
    _dcio.atomic_write(path, body + "\n".join(fresh) + "\n")
    return len(fresh)


def reconcile_log(agent: Path, lines: list[str]) -> list[str]:
    """Drop active entries already durable in the archive.

    This is what repairs a crash between the archive write and the state
    replacement: the entries survived in the archive, so the copies left in the
    active log are redundant.
    """
    known = archived_ids(agent)
    if not known:
        return lines
    return [line for line in lines if (entry_id(line) or "") not in known]


def apply_log_cap(agent: Path, lines: list[str]) -> list[str]:
    """Enforce LOG_CAP, archiving the oldest overflow first."""
    lines = reconcile_log(agent, lines)
    if len(lines) <= LOG_CAP:
        return lines
    overflow = lines[:len(lines) - LOG_CAP]
    archive_append(agent, overflow)  # durable before we drop them
    return lines[len(lines) - LOG_CAP:]


# --------------------------------------------------------------------------
# Transaction
# --------------------------------------------------------------------------


def load(state_path: Path) -> State:
    text = _dcio.read_text(state_path)
    if text is None:
        return State.parse(template_text())
    return State.parse(text)


def fix_window(agent: Path) -> str | None:
    """The open Gate 6 round whose current fix has had a fixer (or `apply`) run, or None.

    Its scope check holds a hash of the state file, so any state write now reads as a
    breach. A sidecar that cannot be read, or has an odd shape, blocks nothing.
    """
    try:
        data = json.loads(_dcio.read_text(agent / "drainclamp-project.json") or "{}")
        for rnd in data["review"]["rounds"]:
            fix = rnd.get("fix")
            if (not (rnd.get("finished") or rnd.get("aborted")) and fix and fix.get("guard")
                    and (fix.get("by_script")
                         or any(r.get("role") == "fixer" for r in rnd["runs"][fix["runs_at"]:]))):
                return str(rnd["id"])
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        pass
    return None


def mutate(state_path: Path, lock_dir: Path, apply_fn, expect: int | None = None) -> int:
    """Locked read-modify-replace. Returns the committed generation.

    `expect` is the generation the caller read when it began the work it is
    about to commit, which is not the same as the generation on disk when it
    finally writes. The lock already serialises writers, so the recheck below
    can only catch an edit made outside the lock -- it cannot catch a second
    agent that read, planned and wrote entirely between this caller's read and
    its write. In a workflow where an operator alternates between agents on one
    repository, that window is minutes long, and the losing write is silent:
    both agents are told they succeeded, and one plan simply ceases to exist.

    Passing `expect` closes it. The comparison is against the generation the
    caller reasoned from, so a file that has moved on since is refused rather
    than overwritten.
    """
    with _dcio.FileLock(lock_dir):
        rid = fix_window(lock_dir)
        if rid:  # before apply_fn, which may move log lines to the archive
            review = (f'python "{(Path(__file__).resolve().parent / "dc_review.py").as_posix()}" '
                      f'--root {_quoted_root(lock_dir.parent)}')
            raise DcError(
                f"state not written: Gate 6 round {rid} has an open fix, and a state write now "
                f"would be a SCOPE-BREACH.\nEither finish the round: {review} finish --round {rid}\n"
                f'or abort it: {review} abort --round {rid} --reason "<why>"\n'
                "To save now (usage running out), write it in the next-step note, a plain file "
                "that is not blocked: .agent/next-steps.md", _dcio.EXIT_CHECK_FAILED)
        text = _dcio.read_text(state_path)
        fresh_file = text is None
        state = State.parse(template_text() if fresh_file else text)
        observed = state.generation

        if expect is not None and expect != observed:
            raise GenerationMismatch(expect, observed)

        apply_fn(state)

        if not fresh_file:
            recheck = _dcio.read_text(state_path)
            if recheck is None:
                raise DcError("state file disappeared mid-transaction")
            current = State.parse(recheck)
            if current.generation != observed:
                raise GenerationMismatch(observed, current.generation)

        committed = observed + 1
        _dcio.atomic_write(state_path, state.render(committed))
        write_resume_capsule(lock_dir, state, committed)
    # Outside the state lock; best effort, never fails the write.
    dc_registry.heartbeat(lock_dir)
    return committed


# --------------------------------------------------------------------------
# Purge calculus
# --------------------------------------------------------------------------


GLOB_CHARS = set("*?[")


def normalise(path: str, root: Path) -> str | None:
    """Repo-relative, forward slashes, case-folded on Windows.

    Returns None when the path escapes the repository.
    """
    raw = path.strip().replace("\\", "/")
    if not raw:
        return None
    candidate = Path(raw)
    resolved = (root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    try:
        rel = resolved.relative_to(root.resolve())
    except ValueError:
        return None
    text = posixpath.normpath(rel.as_posix())
    if text.startswith(".."):
        return None
    return text.lower() if sys.platform == "win32" else text


# Never a chunk's targets, and big: walking them made one `chunk done` take minutes in a repo with many worktrees.
WALK_SKIP = {".git", ".hg", ".worktrees", "node_modules", ".venv", "__pycache__", ".svelte-kit"}
WALK_MARK = {"CACHEDIR.TAG", "pyvenv.cfg"}  # a file that marks a build cache (cargo, pytest) or a virtual environment


def files_under(base: Path):
    """Every file below `base`, without WALK_SKIP folders and marked caches (base itself may be one)."""
    for folder, dirs, names in os.walk(base):
        if WALK_MARK & set(names) and Path(folder) != Path(base):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if d not in WALK_SKIP]
        for name in names:
            yield Path(folder) / name


def glob_base(raw: str, root: Path) -> Path:
    """The deepest folder a glob names before its first wildcard, inside the root; else the root."""
    fixed = []
    for part in raw.split("/")[:-1]:
        if GLOB_CHARS & set(part) or part in ("", ".", "..") or ":" in part:
            break
        fixed.append(part)
    return root.joinpath(*fixed)


def expand(entries: list[str], root: Path) -> tuple[set[str], list[str], list[str]]:
    """Return (members, unresolved patterns, escaped paths).

    A named repo-relative file counts even when it does not exist yet —
    milestones routinely create files. Only directories and globs that resolve
    to nothing are unresolved.
    """
    members: set[str] = set()
    unresolved: list[str] = []
    escaped: list[str] = []
    for entry in entries:
        raw = entry.strip().replace("\\", "/")
        if not raw:
            continue
        if GLOB_CHARS & set(raw):
            hits = {
                norm
                for candidate in files_under(glob_base(raw, root))
                if fnmatch.fnmatch(
                    candidate.relative_to(root).as_posix(), raw
                )
                and (norm := normalise(candidate.relative_to(root).as_posix(), root))
            }
            if hits:
                members |= hits
            else:
                unresolved.append(entry)
            continue
        norm = normalise(raw, root)
        if norm is None:
            escaped.append(entry)
            continue
        target = root / norm
        if target.is_dir():
            hits = {
                n
                for child in files_under(target)
                if (n := normalise(child.relative_to(root).as_posix(), root))
            }
            if hits:
                members |= hits
            else:
                unresolved.append(entry)
            continue
        # Named file: counts whether or not it exists yet.
        members.add(norm)
    return members, unresolved, escaped


def review_blocking(root: Path) -> int:
    """Gate 6 findings still blocking, read straight from the sidecar.

    Read-only and tolerant: a missing or damaged sidecar counts as none here,
    because dc_project refuses it loudly on the next write anyway.
    """
    try:
        data = json.loads(_dcio.read_text(root / _dcio.AGENT_DIR_NAME
                                          / "drainclamp-project.json") or "{}")
    except ValueError:
        return 0
    review = data.get("review") if isinstance(data, dict) else None
    findings = review.get("findings") if isinstance(review, dict) else None
    return sum(1 for f in findings or [] if isinstance(f, dict)
               and f.get("status") in ("candidate", "open", "fixing"))


def purge_check(state: State, root: Path, context_high: bool) -> tuple[str, str]:
    """Return (verdict_line, human_line). Missing data never yields PURGE."""
    rows = parse_roadmap(state.sections["ROADMAP"])
    done = [r for r in rows if r["status"] == "done"]
    active = [r for r in rows if r["status"] == "active"]
    pending = [r for r in rows if r["status"] == "pending"]

    # Every milestone done is a terminator, not an overlap question. There is
    # no next milestone to compare against, so the overlap calculus below would
    # report `HOLD (no next milestone)` and leave a finished project sitting in
    # a context it no longer needs.
    if rows and len(done) == len(rows):
        return (
            f"COMPLETE ({len(rows)}/{len(rows)} milestones done)",
            f"DRAINCLAMP: All {len(rows)} milestones done. "
            "State saved to .agent/drainclamp-state.md.",
        )

    held = review_blocking(root)
    if held:
        return (
            f"HOLD (review open: {held})",
            "DRAINCLAMP: State saved to .agent/drainclamp-state.md. "
            f"Context retained ({held} review finding(s) waiting on a decision).",
        )

    reason: str | None = None
    overlap: float | None = None
    target: dict | None = None

    # `deps` narrows the pending set to what is actually startable. Without it
    # every pending row looks equally eligible and the calculus can only hold.
    #
    # It does not disambiguate multiple *active* rows: several milestones
    # genuinely in flight at once is a real state, not a missing edge, and
    # holding the context is the correct answer there.
    done_ids = {r["id"] for r in done}
    unblocked = [r for r in pending if all(d in done_ids for d in r["deps"])]
    if not active and len(pending) > 1 and len(unblocked) == 1:
        pending = unblocked

    # Exactly one explicitly identified next milestone, or nothing.
    if len(active) == 1:
        target = active[0]
    elif len(active) > 1:
        reason = "multiple milestones active"
    # There is deliberately no "everything is blocked" branch. With an acyclic
    # graph -- which validate_deps guarantees -- and no active milestone, some
    # pending row always has every dependency satisfied, so the state cannot
    # arise. A branch that cannot fire would only claim a handling it does not
    # have.
    elif len(pending) > 1:
        reason = "multiple eligible next milestones"
    elif not active and len(pending) == 1:
        target = pending[0]
    else:
        reason = "no next milestone"

    if target is not None:
        if not target["files"]:
            reason = "next milestone empty"
        else:
            next_set, unresolved, _ = expand(target["files"], root)
            if unresolved:
                reason = f"unresolved path pattern: {unresolved[0]}"
            elif not next_set:
                reason = "next milestone empty"
            elif not done:
                # Nothing has been completed, so there is no set to compare
                # against. An empty completed set is undefined, not zero —
                # rendering it as 0% would manufacture a confident PURGE.
                reason = "no completed milestone"
            else:
                done_set, done_unresolved, _ = expand(done[-1]["files"], root)
                if done_unresolved:
                    reason = f"unresolved path pattern: {done_unresolved[0]}"
                elif not done_set:
                    reason = "completed milestone empty"
                else:
                    overlap = len(done_set & next_set) / len(next_set)

    if context_high:
        shown = f"overlap {overlap * 100:.0f}%" if overlap is not None else "overlap unknown"
        return (
            f"PURGE (context-high; {shown})",
            "DRAINCLAMP: State saved to .agent/drainclamp-state.md. "
            "Context purge recommended.",
        )
    if overlap is None:
        return (
            f"HOLD (overlap unknown: {reason})",
            "DRAINCLAMP: State saved to .agent/drainclamp-state.md. "
            f"Context retained (overlap unknown: {reason}).",
        )
    if overlap < PURGE_THRESHOLD:
        return (
            f"PURGE (overlap {overlap * 100:.0f}%)",
            "DRAINCLAMP: State saved to .agent/drainclamp-state.md. "
            "Context purge recommended.",
        )
    return (
        f"HOLD (overlap {overlap * 100:.0f}%)",
        "DRAINCLAMP: State saved to .agent/drainclamp-state.md. "
        f"Context retained (overlap {overlap * 100:.0f}%).",
    )


def resume_host(host: str | None) -> str:
    if host is None:
        host = "claude" if os.environ.get("CLAUDECODE") == "1" else ""
    return host.lower()


def purge_resume_line(root: Path, host: str | None = None) -> str:
    """The second line of a PURGE message. Claude Code (--host claude, or its CLAUDECODE=1
    shell) gets `/clear` plus one prompt to paste into the cleared session; the prompt names
    this checkout's dc_session.py by absolute path so an older cached plugin is never run.
    Elsewhere a fresh session."""
    if resume_host(host) == "claude":
        return f"Run /clear now, then paste: {resume_prompt(root)}"
    return ("Start a fresh session, load the drainclamp-build-adhd skill first, then resume with "
            f"dc_session.py --resume {_quoted_root(root)}.")


def _quoted_root(root: Path) -> str:
    path = str(root.resolve()).replace("\\", "/")
    return f'"{path}"' if " " in path else path


def resume_command(root: Path) -> str:
    """The resume instruction: this checkout's dc_session.py by path."""
    script = (Path(__file__).resolve().parent / "dc_session.py").as_posix()
    return f'run python "{script}" --resume {_quoted_root(root)}'


def resume_prompt(root: Path) -> str:
    """One prompt for a cleared Claude Code session: load the skill, then resume."""
    return (f"First load the skill `{_dcio.SKILL_ID}` with the Skill tool. "
            f"Then resume DrainClamp: {resume_command(root)}")


RESUME_MARK = "drainclamp-resume.json"


def _session_marks() -> Path:
    return dc_registry.home_dir() / "resume"


def mark_resume(root: Path) -> None:
    """Leave a one-shot marker for the opt-in SessionStart(clear) hook (dc_install.py).

    Two copies: one in the project's .agent/ (found from the session folder) and, inside
    Claude Code, one under ~/.drainclamp/resume/<CLAUDE_PID>.json, so a project driven with
    --root from another folder still resumes after /clear in the same Claude Code process.
    """
    agent = root / _dcio.AGENT_DIR_NAME
    if not agent.is_dir():
        return
    body = json.dumps({"schema": 1, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       "root": str(root.resolve()).replace("\\", "/")}) + chr(10)
    _dcio.atomic_write(agent / RESUME_MARK, body)
    pid = os.environ.get("CLAUDE_PID", "").strip()
    if pid.isdigit():
        try:
            _session_marks().mkdir(parents=True, exist_ok=True)
            _dcio.atomic_write(_session_marks() / f"{pid}.json", body)
        except OSError:
            pass


def _take(mark: Path, max_age_h: float) -> dict | None:
    """Consume one marker file: its payload when fresh, else None. Always removed."""
    if not mark.is_file():
        return None
    payload = None
    try:
        data = json.loads(mark.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(data["at"])
        age = (datetime.now(timezone.utc) - at).total_seconds()
        if at.tzinfo is not None and 0 <= age <= max_age_h * 3600:
            payload = data
    except (ValueError, KeyError, TypeError, OSError):
        payload = None
    try:
        mark.unlink()
    except OSError:
        return None
    return payload


def take_resume(root: Path, max_age_h: float = 24) -> bool:
    """Consume the project marker: True when it was fresh. A stale or unreadable one is dropped."""
    return _take(root / _dcio.AGENT_DIR_NAME / RESUME_MARK, max_age_h) is not None


def take_session_resume(pids: list[str], max_age_h: float = 24) -> Path | None:
    """Consume the first fresh session marker among `pids`; its project root, or None."""
    for pid in pids:
        if not str(pid).isdigit():
            continue
        data = _take(_session_marks() / f"{pid}.json", max_age_h)
        root = data.get("root") if isinstance(data, dict) else None
        if isinstance(root, str) and (Path(root) / _dcio.AGENT_DIR_NAME).is_dir():
            return Path(root)
    return None


def print_purge_resume(root: Path, host: str | None = None) -> None:
    """Print the resume line; a Claude Code line also leaves the resume marker."""
    print(purge_resume_line(root, host))
    if resume_host(host) == "claude":
        mark_resume(root)


def chunk_purge_check(done_targets: list[str], next_targets: list[str], root: Path,
                      context_high: bool) -> tuple[str, str]:
    """The milestone calculus applied at a chunk boundary, over chunk targets.

    `path::symbol` compares by path: two symbols of one file share the reads
    that loaded it, so counting them apart would understate the overlap. As
    with milestones, an empty or unresolved side is unknown and never PURGE.
    """
    def paths(targets: list[str]) -> list[str]:
        return [t.partition("::")[0] for t in targets if t.partition("::")[0].strip()]

    saved = "DRAINCLAMP: Chunk saved to .agent/drainclamp-project.json. "
    reason: str | None = None
    overlap: float | None = None
    done_paths, next_paths = paths(done_targets), paths(next_targets)
    if not done_paths:
        reason = "finished chunk has no targets"
    elif not next_paths:
        reason = "next chunk has no targets"
    else:
        done_set, done_bad, _ = expand(done_paths, root)
        next_set, next_bad, _ = expand(next_paths, root)
        if done_bad or next_bad:
            reason = f"unresolved path pattern: {(done_bad or next_bad)[0]}"
        elif not done_set or not next_set:
            reason = "chunk targets resolve to nothing"
        else:
            overlap = len(done_set & next_set) / len(next_set)

    shown = f"overlap {overlap * 100:.0f}%" if overlap is not None else f"overlap unknown: {reason}"
    if context_high or (overlap is not None and overlap < PURGE_THRESHOLD):
        if not context_high:
            import dc_chunk
            try:
                loaded = sum(dc_chunk.line_count(root / path) for path in done_set)
            except DcError:
                loaded = None  # Unknown read cost cannot justify the small-chunk exception.
            if loaded is not None and loaded < 2 * dc_chunk.SMALL_FILE_LINES:
                tag = f"small: {loaded} lines; {shown}"
                return f"HOLD (chunk {tag})", saved + f"Context retained ({tag})."
        tag = f"context-high; {shown}" if context_high else shown
        return f"PURGE (chunk {tag})", saved + "Context purge recommended."
    return f"HOLD (chunk {shown})", saved + f"Context retained ({shown})."


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def log_id(sentence: str, when: str) -> str:
    """Stable-format unique id. Entropy included so two identical sentences
    logged in the same second do not collide — the archive dedups by id, and a
    collision there would silently drop an entry."""
    seed = f"{when}|{sentence}|{os.getpid()}|{os.urandom(8).hex()}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8]


def find_agents_files(root: Path) -> list[Path]:
    """Repository-scoped AGENTS.md candidates, nearest first."""
    found = [root / "AGENTS.md"] if (root / "AGENTS.md").exists() else []
    for path in sorted(p for p in files_under(root) if p.name == "AGENTS.md"):
        if path == root / "AGENTS.md":
            continue
        rel = path.relative_to(root).parts
        if any(part in {".git", ".venv", "node_modules", ".agent"} for part in rel):
            continue
        found.append(path)
    return found


def promote(state: State, root: Path, select: str | None, dest: str | None,
            confirm: bool) -> int:
    """Copy selected durable constraints into AGENTS.md.

    Deliberately narrow. Explicit permission makes the write allowable; it does
    not make wholesale copying appropriate. Task state — roadmap, verification
    list, log — is not instruction material and is never promoted.
    """
    decisions = [ln for ln in state.sections["DECISIONS"].splitlines() if ln.strip()]
    decisions = [ln for ln in decisions if ln.strip().lower() != "no open questions"]
    if not decisions:
        raise DcError("DC:DECISIONS holds no durable constraints to promote")

    if not select:
        print("Selectable constraints from DC:DECISIONS:")
        for index, line in enumerate(decisions, 1):
            print(f"  {index}. {line.lstrip('- ').strip()}")
        print()
        print("Nothing was written. Re-run with --select 1,3 to choose, then "
              "--confirm to write.")
        print("ROADMAP, VERIFY and LOG are task state and are never promoted.")
        return _dcio.EXIT_OK

    try:
        picked = [decisions[int(token) - 1] for token in select.split(",") if token.strip()]
    except (ValueError, IndexError) as exc:
        raise DcError(
            f"--select must be comma-separated indexes in 1..{len(decisions)}"
        ) from exc
    if not picked:
        raise DcError("--select chose nothing")

    candidates = find_agents_files(root)
    if dest:
        target = Path(dest)
        if not target.is_absolute():
            target = root / dest
        if not _dcio.is_within(target.parent, root):
            raise DcError(f"destination {dest} is outside the repository")
    elif len(candidates) == 1:
        target = candidates[0]
    elif len(candidates) > 1:
        listing = "\n".join(f"  {p.relative_to(root).as_posix()}" for p in candidates)
        raise DcError(
            "several instruction files apply; name one with --dest:\n" + listing
        )
    else:
        target = root / "AGENTS.md"

    block_lines = [f"<!-- {PROMOTE_MARKER} -->",
                   "## Constraints (promoted from DrainClamp state)", ""]
    block_lines += [f"- {line.lstrip('- ').strip()}" for line in picked]
    block_lines += ["", f"<!-- /{PROMOTE_MARKER} -->"]
    block = "\n".join(block_lines)

    rel = target.relative_to(root).as_posix() if _dcio.is_within(target, root) else str(target)
    existing = _dcio.read_text(target)
    action = "create" if existing is None else (
        "replace the DrainClamp section in" if PROMOTE_MARKER in existing else "append to")

    print(f"Proposed block for {rel} ({action}):")
    print()
    print(block)
    print()
    if not confirm:
        print(f"Nothing was written. Re-run with --confirm to {action} {rel}.")
        return _dcio.EXIT_OK

    if existing is None:
        merged = block + "\n"
    elif PROMOTE_MARKER in existing:
        merged = re.sub(
            rf"<!--\s*{PROMOTE_MARKER}\s*-->.*?<!--\s*/{PROMOTE_MARKER}\s*-->",
            block, existing, flags=re.DOTALL)
    else:
        joiner = "" if existing.endswith("\n\n") else ("\n" if existing.endswith("\n") else "\n\n")
        merged = existing + joiner + block + "\n"

    _dcio.atomic_write(target, merged)
    print(f"{rel}: {len(picked)} constraint(s) written.")
    return _dcio.EXIT_OK


def warn_unignored(root: Path, agent: Path) -> None:
    """Warn once that `.agent/` is untracked-but-unignored. Never edits ignores."""
    stamp = agent / ".ignore-warned"
    if stamp.exists():
        return
    gitignore = root / ".gitignore"
    exclude = root / ".git" / "info" / "exclude"
    ignored = any(
        ".agent" in (_dcio.read_text(p) or "") for p in (gitignore, exclude)
    )
    if not ignored and (root / ".git").exists():
        print(
            "DRAINCLAMP: .agent/ is not ignored by this repository. "
            "Add it yourself if you want it excluded — nothing was modified."
        )
    stamp.write_text("1", encoding="utf-8")


def register(root: Path) -> None:
    """Index this repository so a session can list it. Best effort.

    The registry is a convenience over state that is already durable on disk,
    so a home directory that is read-only or on a dead network share must not
    turn a successful state write into a failed command.
    """
    try:
        dc_registry.touch(root)
    except (OSError, DcError, ValueError):
        pass


def parse_marks(specs: list[str], closes: list[str]) -> dict[str, str]:
    """`--mark m1=done,m2=active` and `--close m3` -> {id: status}. Bad input writes nothing."""
    marks: dict[str, str] = {}
    for spec in specs:
        for part in spec.split(","):
            part = part.strip()
            if not part:
                continue
            mid, sep, status = part.partition("=")
            mid, status = mid.strip(), status.strip().lower()
            if not sep or not mid or status not in ROADMAP_STATUSES:
                raise DcError(f"--mark expects <id>=<{'|'.join(sorted(ROADMAP_STATUSES))}>, got {part!r}")
            marks[mid] = status
    for mid in closes:
        if mid.strip():
            marks[mid.strip()] = "done"
    return marks


TODO_REF = re.compile(r"\bt(\d+)\b")
OPEN_TODOS_SHOWN = 10


def close_todos(root: Path, agent: Path, state: "State", closes: list[str]) -> list[str]:
    """Tick the sidecar to-dos a closed row's goal names (t<n>); list the rest for a done check.

    Runs after the state write, so a sidecar problem never undoes the close: it is reported.
    """
    import dc_project  # lazy: dc_project imports dc_state
    rows = {r["id"]: r for r in parse_roadmap(state.sections["ROADMAP"])}
    named: list[str] = []
    for mid in closes:
        for n in TODO_REF.findall(rows.get(mid.strip(), {}).get("goal", "")):
            if f"t{n}" not in named:
                named.append(f"t{n}")
    result: dict = {"ticked": [], "missing": [], "open": []}

    def apply(data: dict) -> dict:
        todos = {t.get("id"): t for t in data.get("todos") or [] if isinstance(t, dict)}
        for tid in named:
            if tid not in todos:
                result["missing"].append(tid)
            elif not todos[tid].get("done"):
                dc_project.apply_op(data, root, "todo.done", {"id": tid})
                result["ticked"].append(tid)
        result["open"] = [t for t in data.get("todos") or [] if isinstance(t, dict) and not t.get("done")]
        return data

    try:
        if named:
            dc_project.mutate(agent, apply)
        else:
            apply(dc_project.load(agent))
    except DcError as exc:
        return [f"TODOS: not ticked ({exc}); tick by hand: dc_project.py todo done --id <t>"]
    out = []
    if result["ticked"]:
        out.append("TODOS ticked: " + ", ".join(result["ticked"]))
    if result["missing"]:
        out.append("TODOS named but not in the sidecar: " + ", ".join(result["missing"]))
    opened = result["open"]
    if opened:
        out.append(f"TODOS still open: SHOWING {min(len(opened), OPEN_TODOS_SHOWN)}/{len(opened)}"
                   " - tick any whose work is done (dc_project.py todo done --id <t>); the rest may wait")
        out.extend(f"  {t.get('id')}: {str(t.get('text') or '')[:120]}" for t in opened[:OPEN_TODOS_SHOWN])
    return out


def mark_rows(raw: str, marks: dict[str, str]) -> str:
    """The roadmap with only the status cell of each marked row changed.

    Every other cell, row and line is kept byte for byte, so the edit is the
    status flip and nothing else. An id with no row is an error, not a no-op.
    """
    unknown = [m for m in marks if m not in {r["id"] for r in parse_roadmap(raw)}]
    if unknown:
        raise DcError("no DC:ROADMAP row with id " + ", ".join(unknown))
    out = []
    for line in raw.split("\n"):
        cells = line.split("|")
        # `| id | goal | files | status | ...` splits to ['', id, goal, files, status, ...]
        if line.strip().startswith("|") and len(cells) >= 5 and cells[1].strip() in marks \
                and cells[1].strip().lower() != "id":
            cells[4] = f" {marks[cells[1].strip()]}" + (" " if len(cells) > 5 else "")
            line = "|".join(cells)
        out.append(line)
    return "\n".join(out)


SUPERSEDED = re.compile(r"\s\[superseded by D(\d+)\]$")


def supersede_decision(raw: str, n: int, by: int) -> str:
    """DC:DECISIONS with decision n marked as replaced by decision by; nothing else changes.

    Decisions are numbered as Gate 6 numbers them (D1, D2, ...): non-blank lines in order.
    """
    lines = raw.split("\n")
    idx = [i for i, ln in enumerate(lines) if ln.strip()]
    if not (1 <= n <= len(idx) and 1 <= by <= len(idx)):
        raise DcError(f"--supersede and --by take decision numbers 1-{len(idx)}")
    if n == by:
        raise DcError("a decision cannot supersede itself")
    if SUPERSEDED.search(lines[idx[n - 1]].rstrip()):
        raise DcError(f"D{n} is already superseded")
    if SUPERSEDED.search(lines[idx[by - 1]].rstrip()):
        raise DcError(f"D{by} is itself superseded; name the decision that stands")
    lines[idx[n - 1]] = lines[idx[n - 1]].rstrip() + f" [superseded by D{by}]"
    return "\n".join(lines)


DROP_SHOWN = 5


def guard_drop(section: str, old: str, new: str, allow: int | None) -> None:
    """Refuse a `--set ROADMAP|DECISIONS` that loses rows or decisions, unless `--allow-drop`
    gives the exact number. A stale file given to --set once wiped every newer decision."""
    import dc_review  # lazy: dc_review -> dc_project -> dc_state

    def entries(raw: str) -> list[str]:
        if section == "ROADMAP":
            return [row["id"] for row in parse_roadmap(raw)]
        return [ln.strip() for ln in raw.splitlines()
                if ln.strip() and ln.strip().lower() != "no open questions"]

    left = Counter(entries(new))
    lost = []
    for item in entries(old):  # in the order on disk; a repeated line counts each time
        if left[item]:
            left[item] -= 1
        else:
            lost.append(item)
    if len(lost) == (allow or 0):
        return
    what = "roadmap row(s)" if section == "ROADMAP" else "decision(s)"
    text = [f"state not written: DC:{section} would lose {len(lost)} {what}."]
    if allow is not None:
        text[0] += f" --allow-drop {allow} is not that number."
    if lost:
        text.append("The file given may be stale: compare it with that section of "
                    f".agent/{_dcio.STATE_NAME} as it is now.")
        if section == "DECISIONS":
            text.append("An edited line counts as one dropped.")
        shown = lost[:DROP_SHOWN]
        text.append(f"SHOWING {len(shown)}/{len(lost)} lost:")
        if section == "ROADMAP":
            text.append("  " + ", ".join(shown))
        else:
            text.extend(f"  {dc_review._clip(ln, 80)}" for ln in shown)
        text.append(f"If dropping them is meant, run again with --allow-drop {len(lost)}.")
    else:
        text.append("Leave the flag out.")
    raise DcError("\n".join(text), _dcio.EXIT_CHECK_FAILED)


COMPACT_NAME = "drainclamp-compact.json"
LOG_STAMP = re.compile(r"^-\s+(\d{4}-\d{2}-\d{2}T\S+)")


def compact_record(agent: Path) -> dict:
    """The agent's own record of background work and a pending question."""
    try:
        data = json.loads(_dcio.read_text(agent / COMPACT_NAME) or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    running = data.get("running") if isinstance(data.get("running"), list) else []
    return {"running": [str(r) for r in running], "pending_question": bool(data.get("pending_question"))}


def compact_record_update(agent: Path, running: tuple[str, str] | None,
                          question: str | None) -> dict:
    """--running add|done NAME and --pending-question set|clear; both small, both idempotent."""
    with _dcio.FileLock(agent, name="drainclamp-compact.lock"):
        rec = compact_record(agent)
        if running:
            verb, name = running
            names = [n for n in rec["running"] if n != name]
            rec["running"] = names + [name] if verb == "add" else names
        if question:
            rec["pending_question"] = question == "set"
        _dcio.atomic_write(agent / COMPACT_NAME, json.dumps(rec, indent=2) + "\n")
    return rec


def _git_names(root: Path, *args: str) -> list[str]:
    import subprocess
    try:
        out = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=root,
                             capture_output=True, text=True, encoding="utf-8", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    return [l for l in out.stdout.splitlines() if l.strip()] if out.returncode == 0 else []


HASH_PREFIX = re.compile(r"^\s*[0-9a-f]{7,40}(?![0-9A-Za-z_])[\s:;,.-]*")
NOTE_TEXT = re.compile(r"\w")


def compact_check(root: Path) -> tuple[bool, str]:
    """Is it safe to /compact now? Returns (safe, reason). Read-only."""
    agent = root / _dcio.AGENT_DIR_NAME
    raw = _dcio.read_text(agent / _dcio.STATE_NAME)
    if raw is None:
        return False, "state file not saved"
    try:
        state = State.parse(raw)
    except DcError as exc:
        return False, f"state file does not parse ({exc})"
    if (agent / _dcio.LOCK_NAME).exists():
        return False, "state write in progress (lock held)"
    capsule = _dcio.read_text(agent / RESUME_NAME)
    if capsule is not None:
        m = re.search(r"^Generation:\s*(\d+)\s*$", capsule, re.M)
        if m and int(m.group(1)) != state.generation:
            return False, "state not at its current generation (interrupted write)"
    # Edits newer than the last log entry.
    stamp = None
    for line in log_lines(state.sections["LOG"]):
        m = LOG_STAMP.match(line)
        if m:
            try:
                stamp = datetime.fromisoformat(m.group(1))
            except ValueError:
                pass
    # The chunk tick is the save mid-milestone (phase5): a chunk done after the edit logs it.
    try:
        data = json.loads(_dcio.read_text(agent / "drainclamp-project.json") or "{}")
    except ValueError:
        data = {}
    chunks = data.get("chunks") if isinstance(data, dict) else None
    last = None  # (tick, milestone, chunk): the latest finished chunk must carry a note
    for mid, rows in (chunks.items() if isinstance(chunks, dict) else []):
        for c in rows if isinstance(rows, list) else []:
            done_at = c.get("done_at") if isinstance(c, dict) and c.get("done") else None
            try:
                tick = datetime.fromisoformat(done_at) if isinstance(done_at, str) else None
            except ValueError:
                tick = None
            if tick is not None and tick.tzinfo is not None and (stamp is None or tick > stamp):
                stamp = tick
            if tick is not None and tick.tzinfo is not None and (last is None or tick > last[0]):
                last = (tick, mid, c)
    changed = set(_git_names(root, "ls-files", "-m", "-o", "--exclude-standard"))
    changed |= set(_git_names(root, "diff", "--cached", "--name-only", "--relative"))
    if stamp is not None:
        changed |= set(_git_names(root, "log", f"--since={stamp.isoformat()}",
                                  "--name-only", "--format=", "--relative"))
    unlogged = 0
    for rel in sorted(changed):
        if rel.replace("\\", "/").startswith(".agent/"):
            continue
        try:
            mtime = datetime.fromtimestamp((root / rel).stat().st_mtime, timezone.utc)
        except OSError:
            # Deleted: its nearest surviving folder changed at or after the deletion.
            parent = (root / rel).parent
            while not parent.exists() and parent != root and parent.parent != parent:
                parent = parent.parent
            try:
                mtime = datetime.fromtimestamp(parent.stat().st_mtime, timezone.utc)
            except OSError:
                continue
        if stamp is None or mtime.replace(microsecond=0) > stamp:  # log stamps are whole seconds
            unlogged += 1
    if unlogged:
        return False, f"{unlogged} edited file{'s' if unlogged != 1 else ''} not logged"
    # The resume reads the last chunk's note; a bare commit hash says nothing.
    if last is not None and not NOTE_TEXT.search(HASH_PREFIX.sub("", str(last[2].get("note") or ""))):
        return False, f"last finished chunk {last[1]}/{last[2].get('id', '?')} has no note"
    # Gate 6.
    review = data.get("review") if isinstance(data, dict) else None
    if isinstance(review, dict):
        for r in review.get("rounds") or []:
            if isinstance(r, dict) and not r.get("finished") and not r.get("aborted"):
                return False, "Gate 6 round open"
        for f in review.get("findings") or []:
            if isinstance(f, dict) and f.get("status") == "fixing":
                return False, "Gate 6 fix not committed"
    rec = compact_record(agent)
    if rec["running"]:
        return False, f"background work running: {', '.join(rec['running'])}"
    if rec["pending_question"]:
        return False, "question to the user pending"
    return True, ""


VERDICT_WHY = re.compile(r"^(PURGE|HOLD|COMPLETE) \((.*)\)$")


def advice_of(verdict: str) -> tuple[bool, str]:
    """(recommended, reason) from a PURGE/HOLD/COMPLETE verdict line."""
    m = VERDICT_WHY.match(verdict.strip())
    if not m:
        return False, verdict.strip() or "no verdict"
    return m.group(1) in ("PURGE", "COMPLETE"), m.group(2)


def compact_advice(root: Path, context_high: bool = False) -> tuple[bool, str]:
    """Is compacting worth it now? The purge calculus at the current boundary. Read-only.

    Mid-milestone (a chunk done, one open) it compares those chunks; otherwise the
    milestones. Missing data answers "not required yet", as the calculus never purges on it.
    """
    if context_high:
        return True, "context high"
    agent = root / _dcio.AGENT_DIR_NAME
    try:
        state = State.parse(_dcio.read_text(agent / _dcio.STATE_NAME) or "")
    except DcError:
        return False, "state unreadable"
    try:
        data = json.loads(_dcio.read_text(agent / "drainclamp-project.json") or "{}")
    except ValueError:
        data = {}
    chunks = data.get("chunks") if isinstance(data, dict) else None
    rows = parse_roadmap(state.sections["ROADMAP"])
    current = next((r for r in rows if r["status"] == "active"), None)
    mine = chunks.get(current["id"]) if current and isinstance(chunks, dict) else None
    mine = [c for c in mine if isinstance(c, dict)] if isinstance(mine, list) else []
    done = [c for c in mine if c.get("done")]
    nxt = next((c for c in mine if not c.get("done")), None)
    if done and nxt is not None:
        def targets(c: dict) -> list[str]:
            t = c.get("targets", [])
            return [str(x) for x in t] if isinstance(t, list) else str(t).split(";")
        verdict, _ = chunk_purge_check(targets(done[-1]), targets(nxt), root, False)
    else:
        verdict, _ = purge_check(state, root, False)
    return advice_of(verdict)


def compact_line(safe: bool, why: str, advice: tuple[bool, str] | None = None) -> str:
    """The clear line exactly as the output contract says it; relay it verbatim.

    A safe line says whether compacting is worth it: `Recommended` when the purge
    calculus says PURGE (or every milestone is done), `Not required yet` when it holds.
    """
    if not safe:
        return f"Clear: not yet: {why}"
    if advice is None:
        return "Clear: Safe (state saved)"
    recommended, reason = advice
    return f"Clear: Safe - {'Recommended' if recommended else 'Not required yet'} ({reason})"


def main() -> int:
    parser = argparse.ArgumentParser(prog="dc_state.py", description=__doc__)
    parser.add_argument("--root", default=None)
    parser.add_argument("--set", dest="section", choices=SECTIONS)
    parser.add_argument("--file", dest="source")
    parser.add_argument("--allow-drop", type=int, metavar="N",
                        help="with --set ROADMAP|DECISIONS: let it lose exactly N rows or decisions")
    parser.add_argument("--append-log", dest="log_entry")
    parser.add_argument("--mark", action="append", default=[], metavar="ID=STATUS",
                        help="set roadmap row status (pending|active|done); repeatable or comma-separated")
    parser.add_argument("--close", action="append", default=[], metavar="ID",
                        help="shorthand for --mark ID=done, then the purge check")
    parser.add_argument("--log", dest="mark_log", help="log sentence appended with --mark/--close")
    parser.add_argument("--supersede", type=int, metavar="N",
                        help="mark decision D<N> replaced (with --by); the resume view leaves it out")
    parser.add_argument("--by", type=int, metavar="M", help="the decision D<M> that replaces it")
    parser.add_argument("--expect-generation", dest="expect", type=int, default=None,
                        help="refuse the write if the file has moved past this "
                             "generation since you read it")
    parser.add_argument("--purge-check", action="store_true")
    parser.add_argument("--context-high", action="store_true")
    parser.add_argument("--host", default=None,
                        help="claude, codex, ...: picks the PURGE resume line (default: detected)")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--resume-view", action="store_true",
                        help="read saved state with completed rows and older logs omitted")
    parser.add_argument("--compact-check", action="store_true",
                        help="print 'Clear: Safe - Recommended|Not required yet (<reason>)' or "
                             "'Clear: not yet: <reason>'; exit 2 if not safe")
    parser.add_argument("--running", nargs=2, metavar=("add|done", "NAME"),
                        help="record background work the session started (or finished)")
    parser.add_argument("--pending-question", choices=("set", "clear"),
                        help="record that a question to the user awaits an answer not yet on disk")
    parser.add_argument("--promote-to-agents", action="store_true",
                        help="copy selected DC:DECISIONS constraints into AGENTS.md")
    parser.add_argument("--select", help="comma-separated constraint indexes")
    parser.add_argument("--dest", help="which AGENTS.md to write")
    parser.add_argument("--confirm", action="store_true",
                        help="actually write; without it the block is only shown")
    args = parser.parse_args()
    if args.allow_drop is not None and args.section not in ("ROADMAP", "DECISIONS"):
        parser.error("--allow-drop goes with --set ROADMAP or --set DECISIONS")

    root = _dcio.project_root(args.root)
    if args.compact_check:
        safe, why = compact_check(root)
        advice = compact_advice(root, args.context_high) if safe else None
        print(compact_line(safe, why, advice))
        if advice and advice[0] and resume_host(args.host) == "claude":
            mark_resume(root)
        return _dcio.EXIT_OK if safe else _dcio.EXIT_CHECK_FAILED
    if args.running or args.pending_question:
        if args.running and args.running[0] not in ("add", "done"):
            parser.error("--running takes add|done NAME")
        compact_record_update(_dcio.agent_dir(root), args.running, args.pending_question)
        rec = compact_record(root / _dcio.AGENT_DIR_NAME)
        print(f"compact record: running={','.join(rec['running']) or 'none'} "
              f"pending_question={'yes' if rec['pending_question'] else 'no'}")
        return _dcio.EXIT_OK
    if args.resume_view:
        if args.section or args.source or args.log_entry or args.mark or args.close or args.promote_to_agents or args.purge_check or args.show or args.confirm:
            parser.error("--resume-view cannot be combined with another action")
        path = root / ".agent" / _dcio.STATE_NAME
        raw = _dcio.read_text(path)
        if raw is None:
            print(f"state: ABSENT ({path.name} does not exist)")
        else:
            print(resume_view(State.parse(raw), root), end="")
        return _dcio.EXIT_OK
    agent = _dcio.agent_dir(root)
    state_path = agent / _dcio.STATE_NAME
    warn_unignored(root, agent)
    if args.mark_log and not (args.mark or args.close):
        raise DcError("--log goes with --mark or --close; use --append-log on its own")
    if (args.supersede is None) != (args.by is None):
        raise DcError("--supersede and --by go together")
    if args.supersede is not None:
        if args.section or args.log_entry or args.mark or args.close:
            raise DcError("--supersede cannot be combined with another write")
        _dcio.ensure_project_marker(root)

        def apply_supersede(state: State) -> None:
            state.sections["DECISIONS"] = supersede_decision(state.sections["DECISIONS"],
                                                             args.supersede, args.by)

        gen = mutate(state_path, agent, apply_supersede, expect=args.expect)
        register(root)
        print(f"DC:DECISIONS D{args.supersede} superseded by D{args.by} (generation {gen})")
        return _dcio.EXIT_OK
    if args.mark or args.close:
        if args.section or args.log_entry:
            raise DcError("--mark/--close cannot be combined with --set or --append-log")
        marks = parse_marks(args.mark, args.close)
        if not marks:
            raise DcError("--mark/--close named no milestone")
    if args.section or args.log_entry or args.mark or args.close:
        _dcio.ensure_project_marker(root)  # Gate 2: group repos only

    if args.mark or args.close:
        when = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        entry = (args.mark_log or "").strip()
        new_id = log_id(entry, when) if entry else None
        moved = {"count": 0}

        def apply_mark(state: State) -> None:
            new_raw = mark_rows(state.sections["ROADMAP"], marks)
            # Same guard `--set ROADMAP` runs, same exit codes.
            import dc_review  # lazy: dc_review -> dc_project -> dc_state
            dc_review.guard_roadmap(root, parse_roadmap(state.sections["ROADMAP"]),
                                    parse_roadmap(new_raw))
            state.sections["ROADMAP"] = new_raw
            if entry:
                existing = log_lines(state.sections["LOG"])
                existing.append(f"- {when} {new_id} {entry}")
                before = len(existing)
                existing = apply_log_cap(agent, existing)
                moved["count"] = max(0, before - len(existing))
                state.sections["LOG"] = "\n".join(existing)

        gen = mutate(state_path, agent, apply_mark, expect=args.expect)
        register(root)
        shown = ", ".join(f"{m}={v}" for m, v in marks.items())
        note = f"; LOG += {new_id}" + (f", {moved['count']} archived" if moved["count"] else "") if entry else ""
        print(f"DC:ROADMAP marked {shown} (generation {gen}{note})")
        if args.close:
            for line in close_todos(root, agent, load(state_path), args.close):
                print(line)
            verdict, human = purge_check(load(state_path), root, args.context_high)
            print(verdict)
            print(human)
            if verdict.startswith("PURGE"):
                print_purge_resume(root, args.host)
        return _dcio.EXIT_OK

    if args.section:
        if not args.source:
            raise DcError("--set requires --file")
        content = _dcio.read_text(Path(args.source))
        if content is None:
            raise DcError(f"source file not found: {args.source}")
        if args.section == "VERIFY":
            validate_verify_block(content)
        if args.section == "ROADMAP":
            parse_roadmap(content)

        def apply_set(state: State) -> None:
            if args.section == "ROADMAP":
                # Gate 6: a milestone with blocking review findings, or one the
                # review mode requires and no current round cleared, stays open.
                import dc_review  # lazy: dc_review -> dc_project -> dc_state
                dc_review.guard_roadmap(root, parse_roadmap(state.sections["ROADMAP"]),
                                        parse_roadmap(content))
            if args.section == "DECISIONS":
                # Advisor gate: added lines name a source; a Claude-only pick carries its advice.
                import dc_review  # lazy, as above
                dc_review.guard_decisions(root, state.sections["DECISIONS"], content)
            if args.section in ("ROADMAP", "DECISIONS"):
                guard_drop(args.section, state.sections[args.section], content, args.allow_drop)
            state.sections[args.section] = content.strip("\n")

        gen = mutate(state_path, agent, apply_set, expect=args.expect)
        register(root)
        print(f"DC:{args.section} written (generation {gen})")
        return _dcio.EXIT_OK

    if args.log_entry:
        when = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        new_id = log_id(args.log_entry, when)

        moved = {"count": 0}

        def apply_log(state: State) -> None:
            existing = log_lines(state.sections["LOG"])
            existing.append(f"- {when} {new_id} {args.log_entry.strip()}")
            before = len(existing)
            existing = apply_log_cap(agent, existing)
            moved["count"] = max(0, before - len(existing))
            state.sections["LOG"] = "\n".join(existing)

        gen = mutate(state_path, agent, apply_log, expect=args.expect)
        register(root)
        note = f", {moved['count']} archived" if moved["count"] else ""
        print(f"DC:LOG += {new_id} (generation {gen}{note})")
        return _dcio.EXIT_OK

    if args.purge_check:
        state = load(state_path)
        verdict, human = purge_check(state, root, args.context_high)
        print(verdict)
        print(human)
        if verdict.startswith("PURGE"):
            print_purge_resume(root, args.host)
        return _dcio.EXIT_OK

    if args.promote_to_agents:
        return promote(load(state_path), root, args.select, args.dest, args.confirm)

    if args.show:
        # Absence is the fact Gate 2 keys on, and load() falls back to the
        # template, so --show must say which of the two it is printing.
        # Reporting the template's own header rows as though they were saved
        # content is how a missing state file becomes an invisible skipped gate.
        present = _dcio.read_text(state_path) is not None
        state = load(state_path)
        if not present:
            print(f"state: ABSENT ({state_path.name} does not exist); "
                  f"the counts below are the empty template, not saved state")
        else:
            print(f"state: present ({state_path.name})")
        print(f"schema={state.schema} generation={state.generation}")
        for name in SECTIONS:
            body = state.sections[name].strip()
            print(f"DC:{name}: {len(body.splitlines()) if body else 0} line(s)")
        return _dcio.EXIT_OK

    parser.print_help()
    return _dcio.EXIT_OK


if __name__ == "__main__":
    _dcio.run_cli(main)
