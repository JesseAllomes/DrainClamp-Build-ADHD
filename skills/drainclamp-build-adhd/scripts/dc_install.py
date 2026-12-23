"""Install this skill into each host's skill directory, and never clobber.

A skill directory is shared ground: other people's skills live beside ours, and
a directory named `drainclamp-build-adhd` is not proof that we put it there. So the
installer only ever removes or replaces what it can *prove* it owns:

  * a link is ours when it resolves to this checkout — the strongest evidence
    there is, and it survives the ledger being lost;
  * a copy is ours when the ledger records it and the tree still fingerprints
    to what we wrote. A drifted copy is somebody's edit, so it is refused.

Everything else is reported and left alone. `--force` re-copies a drifted copy
we already own; nothing at all removes a directory we do not own.

Linking is the default because a link tracks the checkout. `--copy` writes a
snapshot instead, and a snapshot goes stale silently, so it is never a fallback
the installer chooses on your behalf.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _dcio  # noqa: E402
import dc_map  # noqa: E402
from _dcio import DcError  # noqa: E402

INSTALL_SCHEMA = 1
# Derived, not hardcoded: this repository is a fork installed alongside the
# baseline, and a constant name would make the two overwrite each other.
SKILL_NAME = Path(__file__).resolve().parent.parent.name
LEDGER_NAME = ".drainclamp-install.json"

MAX_DRIFT_SHOWN = 3


@dataclass(frozen=True)
class Target:
    """One skill directory, and the hosts that read it."""

    key: str
    rel: str
    hosts: tuple[str, ...]
    invocation: str
    agent_rel: str | None = None

    def path(self, home: Path) -> Path:
        return home.joinpath(*self.rel.split("/"))

    def root(self, home: Path) -> Path:
        """The host's own directory — its existence is how we detect the host."""
        return home / self.rel.split("/")[0]

    def agent_path(self, home: Path) -> Path | None:
        if not self.agent_rel:
            return None
        return home.joinpath(*self.agent_rel.split("/"))


# Three directories, three hosts. Claude Code reads `~/.claude/skills/` and
# nothing else — a skill placed only in `~/.agents/skills/` never appears in its
# skill list, which is a silent failure: install reports success and the slash
# command simply does not exist. Grok reads `~/.agents/skills/`; Codex reads
# `~/.codex/skills/`.
#
# Subagents are a separate directory and a separate host feature: Claude Code
# reads `~/.claude/agents/`. No `agent_rel` means the host has no documented
# subagent adapter, and the scout is simply not installed there — inventing a
# path would produce a file no host ever reads.
TARGETS: tuple[Target, ...] = (
    Target("claude", ".claude/skills", ("Claude Code",), "/drainclamp-build-adhd",
           agent_rel=".claude/agents"),
    Target("agents", ".agents/skills", ("Grok",), "/drainclamp-build-adhd"),
    Target("codex", ".codex/skills", ("Codex",), "$drainclamp-build-adhd",
           agent_rel=".codex/agents"),
)

# Codex reads custom agents as TOML from `~/.codex/agents/`, and its plugins cannot
# ship them, so the installer writes them: generated from the same `agents/*.md`
# Claude and Grok read, so the hosts never drift. Each role's model comes from the
# Codex roster in dc_review.py (`--project` reads one project's override instead).
CODEX_ROLES = {"dca-critic.md": "critic", "dca-checker.md": "checker", "dca-refuter.md": "refuter",
               "dca-fixer.md": "fixer", "dca-advisor.md": "advisor"}

AGENT_FILE = "dca-scout.md"
# Every subagent definition this checkout ships: the scout, plus Gate 6's
# review roster. Each is installed, checked and removed on its own, so one
# hand-edited definition never blocks the others.
AGENT_FILES = (AGENT_FILE, "dca-critic.md", "dca-checker.md", "dca-refuter.md", "dca-fixer.md",
               "dca-advisor.md")

# Classification of whatever currently sits at the install path.
ABSENT = "ABSENT"
LINK_OURS = "LINK-OURS"
LINK_FOREIGN = "LINK-FOREIGN"
LINK_BROKEN = "LINK-BROKEN"
COPY_OURS = "COPY-OURS"
COPY_DRIFTED = "COPY-DRIFTED"
DIR_FOREIGN = "DIR-FOREIGN"
FILE_FOREIGN = "FILE-FOREIGN"

OWNED = {LINK_OURS, COPY_OURS, COPY_DRIFTED}


# --------------------------------------------------------------------------
# Source
# --------------------------------------------------------------------------


def source_skill() -> Path:
    """The skill directory this script lives in, verified to be one."""
    candidate = Path(__file__).resolve().parent.parent
    if not (candidate / "SKILL.md").is_file():
        raise DcError(
            f"{candidate} has no SKILL.md; run dc_install.py from a checkout "
            "of the skill, not from a copy of the script alone",
            _dcio.EXIT_MISSING_REQUIRED,
        )
    return candidate


def source_agent(source: Path, name: str = AGENT_FILE) -> Path:
    """The scout definition, wherever this checkout keeps it.

    Claude Code's plugin loader only reads agents from `agents/` at the plugin
    root, and a path pointing into `skills/` is silently ignored — the plugin
    installs reporting success with zero agents. So the definition lives at the
    repository root. A checkout that predates the move, or a skill directory
    copied out on its own, still has it beside the skill; both are accepted
    rather than making one layout an error.
    """
    root = source.parent.parent / "agents" / name
    return root if root.is_file() else source / "agents" / name


# --------------------------------------------------------------------------
# Links
# --------------------------------------------------------------------------


def real(path: Path) -> Path:
    """Resolve `path` without letting a linked *ancestor* look like a link.

    `realpath` follows every component, so under a symlinked home directory
    every path would appear to point elsewhere. Resolving the parent and then
    appending the name isolates the last component, which is the only one whose
    linkness we are judging.
    """
    return Path(os.path.realpath(str(path.parent))) / path.name


def leaves_tree(path: Path) -> bool:
    """True when following `path` leaves where it appears to be.

    `dc_map.is_link` needs `os.path.isjunction`, which only exists on 3.12+, so
    a junction on an older Python would read as a plain directory — and a plain
    directory is a thing `shutil.rmtree` will happily walk *through*, deleting
    the checkout on the far side. The realpath comparison catches a junction on
    every version, and when it is wrong it is wrong towards refusing.
    """
    if dc_map.is_link(path):
        return True
    try:
        return os.path.realpath(str(path)) != str(real(path))
    except OSError:
        return True


def make_link(link: Path, target: Path) -> str:
    """Create a directory link. Returns the mechanism, or raises DcError.

    Junctions come first on Windows: a symlink there needs developer mode or an
    elevated prompt, a junction needs neither.
    """
    link.parent.mkdir(parents=True, exist_ok=True)
    attempts: list[str] = []

    if os.name == "nt":
        unsafe = set('&|<>^%!"()\r\n')
        if any(ch in unsafe for path in (str(link), str(target)) for ch in path):
            attempts.append("junction: unsafe shell characters in path")
        else:
            done = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, text=True,
            )
            if done.returncode == 0 and link.exists():
                return "junction"
            attempts.append(f"junction: {_dcio.collapse(done.stderr or done.stdout, 100)}")

    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return "symlink"
    except (OSError, NotImplementedError, AttributeError) as exc:
        attempts.append(f"symlink: {exc}")

    raise DcError(
        f"could not link {link}: {'; '.join(attempts)}. "
        "Pass --copy to install a snapshot instead -- it will not track this "
        "checkout, so you must re-run the installer after every update.",
        _dcio.EXIT_CHECK_FAILED,
    )


def remove_link(link: Path) -> None:
    """Unlink a directory link without touching what it points at.

    Windows removes a directory symlink or junction with `rmdir`; POSIX removes
    a symlink with `unlink`. Try both, never `rmtree` — `rmtree` follows a
    junction and deletes the target's contents.
    """
    try:
        os.unlink(str(link))
        return
    except (IsADirectoryError, PermissionError, OSError):
        pass
    os.rmdir(str(link))


# --------------------------------------------------------------------------
# Copies
# --------------------------------------------------------------------------


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def file_digests(root: Path) -> dict[str, str]:
    """`{relative posix path: sha256}` for every file under `root`.

    Links are recorded by where they point rather than followed, so a link
    dropped into an installed copy is drift rather than an invisible no-op.
    """
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if leaves_tree(path):
            out[rel] = "link:" + os.path.realpath(str(path))
            continue
        if path.is_file():
            try:
                out[rel] = _hash_file(path)
            except OSError as exc:
                out[rel] = f"unreadable:{exc.errno}"
    return out


def fingerprint(digests: dict[str, str]) -> str:
    digest = hashlib.sha256()
    for rel, value in sorted(digests.items()):
        digest.update(f"{rel}\0{value}\0".encode("utf-8"))
    return digest.hexdigest()


def drift(installed: Path, recorded: dict[str, str]) -> list[str]:
    """Which paths differ from what we wrote. Empty means untouched."""
    current = file_digests(installed)
    changed = [f"{rel} (changed)" for rel in sorted(current)
               if rel in recorded and current[rel] != recorded[rel]]
    changed += [f"{rel} (added)" for rel in sorted(current) if rel not in recorded]
    changed += [f"{rel} (removed)" for rel in sorted(recorded) if rel not in current]
    return changed


def copy_tree(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(str(source), str(dest), symlinks=True)


# --------------------------------------------------------------------------
# Ledger
# --------------------------------------------------------------------------


def ledger_path(target_dir: Path) -> Path:
    return target_dir / LEDGER_NAME


def read_ledger(target_dir: Path) -> dict:
    raw = _dcio.read_text(ledger_path(target_dir))
    if not raw:
        return {"schema": INSTALL_SCHEMA, "entries": {}}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # An unreadable ledger must not read as "we own everything here", so it
        # degrades to "we own nothing", and ownership falls back to link proof.
        return {"schema": INSTALL_SCHEMA, "entries": {}}
    if data.get("schema") != INSTALL_SCHEMA or not isinstance(data.get("entries"), dict):
        return {"schema": INSTALL_SCHEMA, "entries": {}}
    return data


def write_ledger(target_dir: Path, data: dict) -> None:
    path = ledger_path(target_dir)
    if not data["entries"]:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    _dcio.atomic_write(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def entry_for(target_dir: Path, name: str) -> dict | None:
    return read_ledger(target_dir)["entries"].get(name)


def record(target_dir: Path, name: str, mechanism: str, source: Path,
           digests: dict[str, str] | None) -> None:
    data = read_ledger(target_dir)
    entry = {
        "mechanism": mechanism,
        "source": source.as_posix(),
        "installed": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
    }
    if digests is not None:
        entry["fingerprint"] = fingerprint(digests)
        entry["files"] = digests
    data["entries"][name] = entry
    write_ledger(target_dir, data)


def forget(target_dir: Path, name: str) -> None:
    data = read_ledger(target_dir)
    data["entries"].pop(name, None)
    write_ledger(target_dir, data)


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------


def classify(path: Path, entry: dict | None, source: Path) -> tuple[str, str]:
    """What is at `path`, and the detail worth printing about it."""
    if leaves_tree(path):
        pointed = Path(os.path.realpath(str(path)))
        if not path.exists():
            return LINK_BROKEN, f"link to missing {pointed}"
        if pointed == Path(os.path.realpath(str(source))):
            return LINK_OURS, "link to this checkout"
        return LINK_FOREIGN, f"link to {pointed}"

    if not path.exists():
        return ABSENT, ""

    if path.is_dir():
        if entry and entry.get("mechanism") == "copy":
            changed = drift(path, entry.get("files") or {})
            if not changed:
                return COPY_OURS, f"copy of {entry.get('source', '?')}"
            shown = ", ".join(changed[:MAX_DRIFT_SHOWN])
            if len(changed) > MAX_DRIFT_SHOWN:
                shown += f" (SHOWING {MAX_DRIFT_SHOWN}/{len(changed)})"
            return COPY_DRIFTED, shown
        return DIR_FOREIGN, "directory not recorded by this installer"

    # A single installed file — the scout agent definition.
    if entry and entry.get("mechanism") == "file":
        recorded = (entry.get("files") or {}).get(path.name)
        if recorded and recorded == _hash_file(path):
            return COPY_OURS, f"file from {entry.get('source', '?')}"
        return COPY_DRIFTED, f"{path.name} (changed since it was installed)"

    return FILE_FOREIGN, "a file this installer did not write"


def duplicates(target_dir: Path, source: Path) -> list[str]:
    """Other names in this directory that resolve to the same checkout.

    Grok reads `~/.agents/skills/` directly as well as through links, so a
    second name pointing at the same source means the skill is discovered
    twice. Harmless, but it is not something to leave unsaid.
    """
    if not target_dir.is_dir():
        return []
    want = os.path.realpath(str(source))
    found = []
    for child in sorted(target_dir.iterdir()):
        if child.name in (SKILL_NAME, LEDGER_NAME):
            continue
        try:
            if os.path.realpath(str(child)) == want:
                found.append(child.name)
        except OSError:
            continue
    return found


# --------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------


def selected(args) -> list[Target]:
    if args.host == "all":
        return list(TARGETS)
    chosen = [t for t in TARGETS if t.key == args.host]
    if not chosen:
        raise DcError(f"unknown host {args.host!r}", _dcio.EXIT_MISSING_REQUIRED)
    return chosen


def install_one(target: Target, home: Path, source: Path, args) -> tuple[str, str]:
    target_dir = target.path(home)
    path = target_dir / SKILL_NAME
    hosts = ", ".join(target.hosts)

    if args.host == "all" and not target.root(home).is_dir() and not path.exists():
        return "SKIP", (f"{target.rel} -- {hosts} not installed here "
                        f"(pass --host {target.key} to create it anyway)")

    # `is_within` resolves links, so this must be asked of the skills directory
    # rather than the install path — once a link exists, the install path
    # resolves to the checkout and every run would look like a self-install.
    if _dcio.is_within(source, target_dir):
        return "SKIP", (f"{target.rel} -- the checkout is already inside this "
                        "directory; the host discovers it without a link")

    entry = entry_for(target_dir, SKILL_NAME)
    state, detail = classify(path, entry, source)

    if state == LINK_OURS:
        return "ALREADY", f"{target.rel}/{SKILL_NAME} -- {detail} ({hosts})"
    if state == COPY_OURS and not args.force:
        # A copy that no longer matches the checkout is exactly the failure mode
        # `--copy` warns about, so re-running `--copy` refreshes it. Doing so
        # only ever overwrites a tree we wrote and nobody has edited since;
        # anything edited classified as COPY_DRIFTED and never reaches here.
        stale = args.copy and (entry or {}).get("files") != file_digests(source)
        if not stale:
            return "ALREADY", f"{target.rel}/{SKILL_NAME} -- {detail} ({hosts})"
    if state in (LINK_FOREIGN, LINK_BROKEN, DIR_FOREIGN, FILE_FOREIGN):
        return "REFUSED", (f"{target.rel}/{SKILL_NAME} -- {detail}; "
                           "this installer did not create it, so it will not "
                           "remove it. Move it aside and re-run.")
    if state == COPY_DRIFTED and not args.force:
        return "REFUSED", (f"{target.rel}/{SKILL_NAME} -- installed copy was "
                           f"edited: {detail}. Re-run with --force to overwrite "
                           "your changes.")

    if args.dry_run:
        verb = "would replace" if state in OWNED else "would install"
        how = "copy" if args.copy else "link"
        return "DRY-RUN", f"{target.rel}/{SKILL_NAME} -- {verb} as {how} ({hosts})"

    if state in OWNED:  # our own copy, being refreshed under --force
        if leaves_tree(path):
            remove_link(path)
        else:
            shutil.rmtree(str(path))

    if args.copy:
        copy_tree(source, path)
        record(target_dir, SKILL_NAME, "copy", source, file_digests(path))
        return "INSTALLED", f"{target.rel}/{SKILL_NAME} -- copy ({hosts})"

    mechanism = make_link(path, source)
    record(target_dir, SKILL_NAME, mechanism, source, None)
    return "INSTALLED", f"{target.rel}/{SKILL_NAME} -- {mechanism} ({hosts})"


def agent_paths(target: Target, home: Path, source: Path,
                name: str = AGENT_FILE) -> tuple[Path, Path] | None:
    """(source definition, install path) for one agent, or None if N/A here."""
    directory = target.agent_path(home)
    if directory is None:
        return None
    installed = name[:-3] + ".toml" if target.key == "codex" else name
    return source_agent(source, name), directory / installed


def _label(name: str) -> str:
    return "dc-scout" if name == AGENT_FILE else name[:-3]


def split_definition(text: str) -> tuple[dict[str, str], str]:
    """A Claude-style agent file -> (frontmatter keys, body)."""
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---" or "---" not in [ln.strip() for ln in lines[1:]]:
        raise DcError("agent definition has no frontmatter", _dcio.EXIT_MISSING_REQUIRED)
    end = 1 + [ln.strip() for ln in lines[1:]].index("---")
    meta = {}
    for ln in lines[1:end]:
        key, sep, value = ln.partition(":")
        if sep:
            meta[key.strip()] = value.strip()
    return meta, "\n".join(lines[end + 1:]).strip() + "\n"


def codex_agent(definition: Path, models: dict[str, str]) -> str:
    """The Codex TOML for one agent definition, with its role's model baked in.

    Strings are written as JSON strings, which are valid TOML basic strings for
    this content (JSON escapes quotes, backslashes and control characters).
    Codex has no tool allowlist, so the read-only roles get a read-only sandbox.
    """
    meta, body = split_definition(definition.read_text(encoding="utf-8"))
    tools = {t.strip() for t in meta.get("tools", "").split(",")}
    out = [f"# Generated by dc_install.py from agents/{definition.name}. Re-run the installer "
           "to refresh it; edits here are refused as drift.",
           f"name = {json.dumps(meta.get('name') or definition.stem)}",
           f"description = {json.dumps(meta.get('description', ''), ensure_ascii=False)}"]
    spec = models.get(CODEX_ROLES.get(definition.name, ""), "")
    model, _, effort = spec.partition("/")
    if model:
        out.append(f"model = {json.dumps(model)}")
    if effort:
        out.append(f"model_reasoning_effort = {json.dumps(effort)}")
    sandbox = "workspace-write" if tools & {"Edit", "Write"} else "read-only"
    out.append(f"sandbox_mode = {json.dumps(sandbox)}")
    out.append(f"developer_instructions = {json.dumps(body, ensure_ascii=False)}")
    return "\n".join(out) + "\n"


def agent_bytes(target: Target, definition: Path, args) -> bytes:
    """What the installed agent file should hold for this host."""
    if target.key == "codex":
        return codex_agent(definition, getattr(args, "codex_models", None) or {}).encode("utf-8")
    return definition.read_bytes()


def host_models(project: str | None, host: str) -> dict[str, str]:
    """A host's review roster: dc_review's defaults, or one project's configured override."""
    import dc_project  # noqa: E402  (lazy: only the agent steps need the review config)
    import dc_review  # noqa: E402
    data = dc_project.load(Path(project).expanduser().resolve() / _dcio.AGENT_DIR_NAME) if project else {}
    return dc_review.models_for(dc_review.review_of(data)["config"], host)


# Grok loads the plugin's agents itself, but its remote settings can hide the spawn
# tool's `model` argument (subagent model inheritance). Per-type pins in
# `~/.grok/config.toml` are documented as unaffected, so the roster is written there
# as one marked block this installer owns. The model only: Grok has no per-type effort.
GROK_CONFIG = ".grok/config.toml"
GROK_BEGIN = "# >>> drainclamp-build-adhd: Gate 6 models (dc_install.py writes this block) >>>"
GROK_END = "# <<< drainclamp-build-adhd <<<"
GROK_PLUGIN = "drainclamp-build-adhd"


def grok_block(models: dict[str, str]) -> str:
    lines = [GROK_BEGIN, "[subagents.models]"]
    for name, role in sorted(CODEX_ROLES.items()):
        model = models.get(role, "").partition("/")[0]
        if model:
            lines.append(f"{json.dumps(f'{GROK_PLUGIN}:{name[:-3]}')} = {json.dumps(model)}")
    return "\n".join(lines + [GROK_END]) + "\n"


def split_grok(text: str) -> tuple[str, str | None, str]:
    """(before, our block or None, after) of a Grok config."""
    start = text.find(GROK_BEGIN)
    end = text.find(GROK_END, start + 1) if start >= 0 else -1
    if start < 0 or end < 0:
        return text, None, ""
    stop = end + len(GROK_END)
    if text[stop:stop + 1] == "\n":
        stop += 1
    return text[:start], text[start:stop], text[stop:]


def grok_pins(home: Path, args) -> tuple[str, str] | None:
    """Write, refresh or (with --uninstall) remove the Grok model pins."""
    path = home / GROK_CONFIG
    if not path.parent.is_dir():
        return None  # no ~/.grok: Grok is not installed here, nothing to pin
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    before, ours, after = split_grok(text)
    outside = before + after
    if args.uninstall:
        if ours is None:
            return None
        new = before.rstrip("\n") + ("\n" if before.strip() else "") + after
        verb, done = "would remove", ("REMOVED", f"{GROK_CONFIG} -- Gate 6 model pins")
    else:
        if re.search(r"(?m)^\s*\[\s*subagents\s*\.\s*models\s*\]|subagents\s*\.\s*models\s*\.", outside):
            return "REFUSED", (f"{GROK_CONFIG} -- already has its own [subagents.models]; add these "
                               "lines to it yourself:\n" + grok_block(args.grok_models))
        block = grok_block(args.grok_models)
        if ours == block:
            return "ALREADY", f"{GROK_CONFIG} -- Gate 6 model pins current"
        new = before + block + after if ours is not None else \
            text.rstrip("\n") + ("\n\n" if text.strip() else "") + block
        verb = "would refresh" if ours is not None else "would add"
        done = ("INSTALLED", f"{GROK_CONFIG} -- Gate 6 model pins")
    try:
        import tomllib  # 3.11+; only the Grok pins need it
    except ImportError:
        return "REFUSED", f"{GROK_CONFIG} -- Python 3.11+ is needed to check the edit; left untouched"
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError as exc:
        return "REFUSED", f"{GROK_CONFIG} -- the result would not parse ({exc}); left untouched"
    if args.dry_run:
        return "DRY-RUN", f"{GROK_CONFIG} -- {verb} the Gate 6 model pins"
    _dcio.atomic_write(path, new)
    return done


def grok_check(home: Path, args) -> list[str]:
    path = home / GROK_CONFIG
    if not path.parent.is_dir():
        return []
    _, ours, _ = split_grok(path.read_text(encoding="utf-8") if path.is_file() else "")
    if ours is None:
        return [f"MISSING  {GROK_CONFIG} -- Gate 6 model pins not installed (subagents inherit)"]
    if ours != grok_block(args.grok_models):
        return [f"OK       {GROK_CONFIG} -- Gate 6 model pins (differ from this roster; re-run the installer)"]
    return [f"OK       {GROK_CONFIG} -- Gate 6 model pins"]


def install_agent(target: Target, home: Path, source: Path, args,
                  name: str = AGENT_FILE) -> tuple[str, str] | None:
    """Copy the scout definition next to the host's other agents.

    Always a copy, never a link: an agent definition is one small file, and a
    host that scans this directory should not have to follow links out of it.
    The directory is never created — its absence is how we know the host has no
    agents configured, and dropping a lone file into a directory the host does
    not read would be install theatre.
    """
    paths = agent_paths(target, home, source, name)
    if paths is None:
        return None
    definition, path = paths
    name = path.name
    if not definition.is_file():
        return "SKIP", f"{target.agent_rel}/{name} -- not in this checkout"
    if not path.parent.is_dir() and target.key == "codex" and target.root(home).is_dir():
        # Codex documents ~/.codex/agents/ as where custom agents live, so creating it
        # on a machine that has Codex is not install theatre.
        if args.dry_run:
            return "DRY-RUN", f"{target.agent_rel}/{name} -- would create the directory and install"
        path.parent.mkdir(parents=True, exist_ok=True)
    if not path.parent.is_dir():
        if path.stem != AGENT_FILE[:-3] or (args.host == "all" and not target.root(home).is_dir()):
            return None  # one absence line per host, said by the scout
        return "SKIP", (f"{target.agent_rel} -- directory absent; subagents not "
                        "installed (create it to enable dc-scout and the Gate 6 roster)")

    entry = entry_for(path.parent, name)
    state, detail = classify(path, entry, definition)
    want = agent_bytes(target, definition, args)

    # Ours and identical to what this checkout would write: nothing to do.
    # Ours but *older* than the checkout gets refreshed without asking — we are
    # only overwriting a file we wrote and nobody has touched since.
    if state == COPY_OURS and _hash_file(path) == hashlib.sha256(want).hexdigest():
        return "ALREADY", f"{target.agent_rel}/{name} -- {detail}"
    if state == COPY_DRIFTED and not args.force:
        return "REFUSED", (f"{target.agent_rel}/{name} -- {detail}. "
                           "Re-run with --force to overwrite your changes.")
    if state not in (ABSENT, COPY_OURS, COPY_DRIFTED):
        return "REFUSED", (f"{target.agent_rel}/{name} -- {detail}, so it "
                           "will not be replaced. Move it aside and re-run.")
    if args.dry_run:
        verb = "would refresh" if state != ABSENT else "would install"
        return "DRY-RUN", f"{target.agent_rel}/{name} -- {verb}"

    path.write_bytes(want)
    record(path.parent, name, "file", definition,
           {name: _hash_file(path)})
    return "INSTALLED", f"{target.agent_rel}/{name} -- {_label(definition.name)}"


def uninstall_agent(target: Target, home: Path, source: Path, args,
                    name: str = AGENT_FILE) -> tuple[str, str] | None:
    paths = agent_paths(target, home, source, name)
    if paths is None:
        return None
    definition, path = paths
    name = path.name
    entry = entry_for(path.parent, name)
    if not path.parent.is_dir():
        return None
    state, detail = classify(path, entry, definition)

    if state == ABSENT:
        if entry:
            forget(path.parent, name)
            return "CLEANED", f"{target.agent_rel} -- ledger entry for a file that is gone"
        return None
    if state not in (COPY_OURS, COPY_DRIFTED):
        return "REFUSED", f"{target.agent_rel}/{name} -- {detail}; not ours to remove"
    if state == COPY_DRIFTED and not args.force:
        return "REFUSED", (f"{target.agent_rel}/{name} -- {detail}. "
                           "Re-run with --force to delete it anyway.")
    if args.dry_run:
        return "DRY-RUN", f"{target.agent_rel}/{name} -- would remove"

    path.unlink()
    forget(path.parent, name)
    return "REMOVED", f"{target.agent_rel}/{name}"


def uninstall_one(target: Target, home: Path, source: Path, args) -> tuple[str, str]:
    target_dir = target.path(home)
    path = target_dir / SKILL_NAME
    entry = entry_for(target_dir, SKILL_NAME)
    state, detail = classify(path, entry, source)

    if state == ABSENT:
        if entry:
            forget(target_dir, SKILL_NAME)
            return "CLEANED", f"{target.rel} -- ledger entry for a path that is gone"
        return "SKIP", f"{target.rel} -- nothing installed"

    if state not in OWNED:
        return "REFUSED", (f"{target.rel}/{SKILL_NAME} -- {detail}; "
                           "not ours to remove")

    if state == COPY_DRIFTED and not args.force:
        return "REFUSED", (f"{target.rel}/{SKILL_NAME} -- installed copy was "
                           f"edited: {detail}. Re-run with --force to delete it "
                           "anyway.")

    if args.dry_run:
        return "DRY-RUN", f"{target.rel}/{SKILL_NAME} -- would remove ({state})"

    if leaves_tree(path):
        remove_link(path)
    else:
        # Only reachable for a copy we wrote, and only after `leaves_tree` has
        # said this is not a link. rmtree never runs on anything else.
        shutil.rmtree(str(path))
    forget(target_dir, SKILL_NAME)
    return "REMOVED", f"{target.rel}/{SKILL_NAME} -- {state.lower()}"


def check_one(target: Target, home: Path, source: Path, args=None) -> tuple[bool, list[str]]:
    """(healthy, lines) for one target directory."""
    target_dir = target.path(home)
    path = target_dir / SKILL_NAME
    entry = entry_for(target_dir, SKILL_NAME)
    state, detail = classify(path, entry, source)
    hosts = ", ".join(target.hosts)
    lines: list[str] = []
    healthy = True

    if getattr(args, "agents_only", False):
        pass  # the skill comes from a plugin install; only the agents are ours
    elif state == ABSENT:
        present = target.root(home).is_dir()
        lines.append(f"{'MISSING' if present else 'ABSENT '}  {target.rel}/{SKILL_NAME} "
                     f"-- {hosts} " + ("host present, skill not installed"
                                      if present else "host not installed here"))
        healthy = not present
    elif state in (LINK_OURS, COPY_OURS):
        lines.append(f"OK       {target.rel}/{SKILL_NAME} -- {detail} "
                     f"({hosts}; invoke {target.invocation})")
    else:
        lines.append(f"PROBLEM  {target.rel}/{SKILL_NAME} -- {state}: {detail}")
        healthy = False

    for source_name in AGENT_FILES:
        paths = agent_paths(target, home, source, source_name)
        if paths is None:
            break
        definition, agent = paths
        name = agent.name
        label = _label(source_name)
        if not definition.is_file():
            continue
        if not agent.parent.is_dir():
            lines.append(f"ABSENT   {target.agent_rel}/{name} -- host has no "
                         f"agents directory; {label} not installed")
            continue
        astate, adetail = classify(agent, entry_for(agent.parent, name), definition)
        if astate == ABSENT:
            lines.append(f"MISSING  {target.agent_rel}/{name} -- {label} "
                         "not installed")
        elif astate == COPY_OURS:
            want = agent_bytes(target, definition, args)
            current = _hash_file(agent) == hashlib.sha256(want).hexdigest()
            lines.append(f"OK       {target.agent_rel}/{name} -- {label}"
                         + ("" if current else " (older than this checkout; "
                                               "re-run the installer)"))
        else:
            lines.append(f"PROBLEM  {target.agent_rel}/{name} -- "
                         f"{astate}: {adetail}")
            healthy = False

    for name in duplicates(target_dir, source):
        lines.append(f"DUPLICATE {target.rel}/{name} resolves to the same checkout; "
                     "the skill is discovered twice")

    if _dcio.is_within(source, target_dir):
        lines.append(f"DUPLICATE the checkout itself is inside {target.rel}; "
                     "the host discovers it directly as well")

    return healthy, lines


# --------------------------------------------------------------------------
# Compact reminder: an opt-in Claude Code Notification hook (idle prompt)
# --------------------------------------------------------------------------

HOOK_MARK = "--compact-hook"
# Claude Code hooks reference: idle_prompt fires about 60 seconds after Claude finishes
# responding if the user has not typed; no setting or env var for that delay is documented.
IDLE_DELAY_NOTE = ("Claude Code sends the idle notification about 60 seconds after a reply "
                   "(fixed by the host, not configurable; the 3 minute target cannot be set)")


def claude_settings_path(home: Path, explicit_home: bool) -> Path:
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg and not explicit_home:
        return Path(cfg).expanduser() / "settings.json"
    return home / ".claude" / "settings.json"


def _ours(group, mark: str = HOOK_MARK) -> bool:
    return isinstance(group, dict) and any(
        isinstance(h, dict) and mark in str(h.get("command", ""))
        for h in group.get("hooks") or [])


def hook_command(mark: str = HOOK_MARK) -> str:
    exe = Path(sys.executable).as_posix()
    return f'"{exe}" "{Path(__file__).resolve().as_posix()}" {mark}'


def _toggle_hook(path: Path, event: str, matcher: str, mark: str, on: bool,
                 label: str, note: str = "") -> tuple[str, str]:
    """Add or remove one of our hook groups. Idempotent; every other key is preserved."""
    raw = _dcio.read_text(path)
    try:
        data = json.loads(raw) if raw and raw.strip() else {}
    except ValueError as exc:
        raise DcError(f"{path} is not valid JSON ({exc}); left untouched")
    if not isinstance(data, dict):
        raise DcError(f"{path} is not a JSON object; left untouched")
    hooks = data.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        raise DcError(f"{path} `hooks` is not an object; left untouched")
    groups = hooks.get(event)
    if groups is None:
        groups = []
    if not isinstance(groups, list):
        raise DcError(f"{path} `hooks.{event}` is not a list; left untouched")
    others = [g for g in groups if not _ours(g, mark)]
    ours = [g for g in groups if _ours(g, mark)]
    tail = f". {note}" if note else ""
    if on:
        entry = {"matcher": matcher, "hooks": [{"type": "command", "command": hook_command(mark)}]}
        if ours == [entry]:
            return "OK", f"{label} already on in {path}{tail}"
        hooks[event] = others + [entry]
        data["hooks"] = hooks
        message = f"{label} on in {path}{tail}"
    else:
        if not ours:
            return "OK", f"{label} already off in {path}"
        if others:
            hooks[event] = others
        else:
            hooks.pop(event, None)
        if hooks:
            data["hooks"] = hooks
        else:
            data.pop("hooks", None)
        message = f"{label} off in {path}"
    path.parent.mkdir(parents=True, exist_ok=True)
    _dcio.atomic_write(path.resolve(), json.dumps(data, indent=2) + chr(10))  # write through a symlink
    return "OK", message


def compact_reminder(path: Path, on: bool) -> tuple[str, str]:
    """Add or remove our Notification(idle_prompt) hook."""
    return _toggle_hook(path, "Notification", "idle_prompt", HOOK_MARK, on,
                        "compact reminder", IDLE_DELAY_NOTE)


# Resume after /clear: an opt-in SessionStart hook (matcher `clear`). Claude Code adds a
# SessionStart hook's plain stdout to the new context (hooks reference; 10,000 char cap).
RESUME_HOOK_MARK = "--resume-hook-run"
RESUME_HOOK_NOTE = ("it resumes only a project that printed a PURGE or Recommended line in the "
                    "last 24 h, in a session started inside that project")


def resume_hook(path: Path, on: bool) -> tuple[str, str]:
    """Add or remove our SessionStart(clear) hook."""
    return _toggle_hook(path, "SessionStart", "clear", RESUME_HOOK_MARK, on, "resume hook",
                        RESUME_HOOK_NOTE)


def resume_hook_run() -> int:
    """Hook body: after /clear, hand the new session its resume when one is pending.

    Match order: the Claude Code process (CLAUDE_PID, else this hook's parent pid) against
    ~/.drainclamp/resume/<pid>.json, then the session folder's project marker. Silent on
    anything else; a hook must never disturb a session. Markers are one-shot. The last run
    is logged to ~/.drainclamp/resume-hook.log (pids, folder, match) for the live check.
    """
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        cwd = payload.get("cwd") if isinstance(payload, dict) else None
    except ValueError:
        cwd = None
    cwd = cwd or os.environ.get("CLAUDE_PROJECT_DIR")
    pids = [os.environ.get("CLAUDE_PID", "").strip(), str(os.getppid())]
    matched, text = "none", ""
    try:
        import dc_state
        import dc_project
        import dc_registry
        root = dc_state.take_session_resume(pids)
        if root is not None:
            matched = "session"
            dc_state.take_resume(root)
        elif cwd:
            folder = _dcio.project_root(cwd)
            if dc_state.take_resume(folder):
                root, matched = folder, "folder"
        if root is not None:
            lines = dc_project.capsule(root, dc_project.load(root / _dcio.AGENT_DIR_NAME))
            text = chr(10).join([
                "DrainClamp resume after /clear:", _dcio.LOAD_LINE, *lines,
                "On the user's first message (a short word such as go, next or continue), "
                "load that skill, then run this and continue from its Next line: "
                + dc_state.resume_command(root)])
        try:
            log = dc_registry.home_dir() / "resume-hook.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            _dcio.atomic_write(log, json.dumps({
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "cwd": cwd, "pids": pids, "matched": matched}) + chr(10))
        except OSError:
            pass
    except Exception:
        return _dcio.EXIT_OK
    if text:
        print(text[:9000])
    return _dcio.EXIT_OK


def compact_hook() -> int:
    """Hook body: run --compact-check for the session's project; when safe, notify. Never compacts."""
    root = os.environ.get("CLAUDE_PROJECT_DIR")
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        root = root or payload.get("cwd")
    except ValueError:
        pass
    if not root:
        return _dcio.EXIT_OK
    try:
        import dc_state
        safe, _ = dc_state.compact_check(_dcio.project_root(root))
    except Exception:
        return _dcio.EXIT_OK
    if safe:
        seq = chr(27) + "]777;notify;DrainClamp;safe to compact" + chr(7)
        print(json.dumps({"terminalSequence": seq}))
    return _dcio.EXIT_OK


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(prog="dc_install.py", description=__doc__)
    parser.add_argument("--host", default="all",
                        choices=[t.key for t in TARGETS] + ["all"],
                        help="which skill directory to act on (default: all "
                             "hosts already present)")
    parser.add_argument("--home", default=None,
                        help="treat this directory as home (for tests)")
    parser.add_argument("--check", action="store_true",
                        help="report what is installed and exit")
    parser.add_argument("--uninstall", action="store_true",
                        help="remove installs this installer owns")
    parser.add_argument("--copy", action="store_true",
                        help="install a snapshot copy instead of a link; it "
                             "will not track this checkout")
    parser.add_argument("--force", action="store_true",
                        help="overwrite or delete an edited copy we own; never "
                             "touches anything we do not own")
    parser.add_argument("--no-agent", action="store_true",
                        help="skip the subagent definitions (scout and Gate 6 roster)")
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would happen, change nothing")
    parser.add_argument("--agents-only", action="store_true",
                        help="act on the subagent definitions only, never the skill "
                             "(for a skill installed as a plugin)")
    parser.add_argument("--project", default=None,
                        help="take Codex agent models from this project's review config")
    parser.add_argument("--compact-reminder", nargs="?", const="on", choices=("on", "off"),
                        help="opt-in: install (on) or remove (off) a Claude Code idle-prompt "
                             "Notification hook that says 'DrainClamp: safe to compact'")
    parser.add_argument(HOOK_MARK, dest="compact_hook", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--resume-hook", nargs="?", const="on", choices=("on", "off"),
                        help="opt-in: install (on) or remove (off) a Claude Code SessionStart "
                             "hook that prints the resume capsule after /clear")
    parser.add_argument(RESUME_HOOK_MARK, dest="resume_hook_run", action="store_true",
                        help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.compact_hook:
        return compact_hook()
    if args.resume_hook_run:
        return resume_hook_run()
    if args.resume_hook:
        home = Path(args.home).expanduser().resolve() if args.home else Path.home()
        path = claude_settings_path(home, bool(args.home))
        if args.dry_run:
            print(f"DRY-RUN: would turn resume hook {args.resume_hook} in {path}")
            return _dcio.EXIT_OK
        status, message = resume_hook(path, args.resume_hook == "on")
        print(f"{status}: {message}")
        return _dcio.EXIT_OK
    if args.compact_reminder:
        home = Path(args.home).expanduser().resolve() if args.home else Path.home()
        path = claude_settings_path(home, bool(args.home))
        if args.dry_run:
            print(f"DRY-RUN: would turn compact reminder {args.compact_reminder} in {path}")
            return _dcio.EXIT_OK
        status, message = compact_reminder(path, args.compact_reminder == "on")
        print(f"{status}: {message}")
        return _dcio.EXIT_OK

    if args.check and args.uninstall:
        raise DcError("--check and --uninstall are mutually exclusive",
                      _dcio.EXIT_MISSING_REQUIRED)
    if args.agents_only and args.no_agent:
        raise DcError("--agents-only and --no-agent are mutually exclusive",
                      _dcio.EXIT_MISSING_REQUIRED)

    source = source_skill()
    home = Path(args.home).expanduser().resolve() if args.home else Path.home()
    targets = selected(args)
    # --check and agent installs render the roster; uninstall removes by ledger.
    roster = args.check or not (args.uninstall or args.no_agent)
    args.codex_models = host_models(args.project, "codex") if roster else {}
    args.grok_models = host_models(args.project, "grok") if roster else {}

    if args.check:
        problems = 0
        for target in targets:
            healthy, lines = check_one(target, home, source, args)
            if target.key == "agents" and not args.no_agent:
                lines += grok_check(home, args)
            problems += 0 if healthy else 1
            for line in lines:
                print(line)
        print(f"source: {source}")
        print(f"RESULT: {'PROBLEMS' if problems else 'OK'} "
              f"({len(targets) - problems}/{len(targets)} targets healthy)")
        return _dcio.EXIT_CHECK_FAILED if problems else _dcio.EXIT_OK

    act = uninstall_one if args.uninstall else install_one
    act_agent = uninstall_agent if args.uninstall else install_agent
    refused = 0
    for target in targets:
        outcomes = [] if args.agents_only else [act(target, home, source, args)]
        if not args.no_agent:
            outcomes.extend(act_agent(target, home, source, args, name) for name in AGENT_FILES)
            if target.key == "agents":
                outcomes.append(grok_pins(home, args))
        for outcome in outcomes:
            if outcome is None:
                continue
            status, message = outcome
            if status == "REFUSED":
                refused += 1
            print(f"{status}: {message}")

    verb = "uninstall" if args.uninstall else "install"
    print(f"RESULT: {verb} {'INCOMPLETE' if refused else 'OK'} "
          f"({refused} refused of {len(targets)} targets)")
    return _dcio.EXIT_CHECK_FAILED if refused else _dcio.EXIT_OK


if __name__ == "__main__":
    _dcio.run_cli(main)
