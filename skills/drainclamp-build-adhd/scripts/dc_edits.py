#!/usr/bin/env python3
"""Exact edits recorded with a Gate 6 ticket, and putting them in all-or-nothing.

`dc_review.py ticket --edits` records them and `dc_review.py apply` runs them; this
module holds the checks and the file work, and knows nothing of rounds or findings.
Every edit is checked and built in memory first. The write keeps a journal, so a
broken or killed run puts the old files back.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path

import _dcio
import dc_map
from _dcio import DcError

BOM = b"\xef\xbb\xbf"
JOURNAL = "journal.json"
BARRED = (".git", ".agent")


def sha(data) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


# -- paths ---------------------------------------------------------------------------

def key(root: Path, rel: str) -> str:
    """One value for every spelling of one file (letter case and short names on Windows)."""
    return os.path.normcase(os.path.realpath(root / rel))


def safe_path(root: Path, value: str) -> str:
    """`value` as a plain relative POSIX path an edit may write, or DcError."""
    text = str(value or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    parts = text.split("/")

    def bad(why: str) -> DcError:
        return DcError(f"bad path {value!r}: {why}")

    if not text or text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise bad("not a relative path")
    for part in parts:
        if part in ("", ".", "..") or part != part.rstrip(". ") or ":" in part or "\0" in part:
            raise bad("'..', ':', an empty part or a trailing dot or space")
        if part.lower() in BARRED:
            raise bad("inside .git or .agent")
    at = root
    for part in parts:
        at = at / part
        if dc_map.is_link(at):
            raise bad("a symlink or junction is on the way")
    real = Path(os.path.realpath(at))
    base = Path(os.path.realpath(root))
    if base not in real.parents:
        raise bad("leaves the project")
    # a short name (GIT~1) only shows what it is once resolved
    if any(p.lower() in BARRED for p in real.relative_to(base).parts):
        raise bad("inside .git or .agent")
    return text


# -- the recorded list ---------------------------------------------------------------

def parse(root: Path, text: str, allow: list[str]) -> list[dict]:
    """The edits file as given to `ticket --edits`, checked whole before anything is stored."""
    try:
        edits = json.loads(text.lstrip("\ufeff"))
    except ValueError as exc:
        raise DcError(f"--edits is not JSON: {exc}")
    if not isinstance(edits, list) or not edits:
        raise DcError("--edits must be a non-empty JSON list")
    allowed = {key(root, p) for p in allow}
    out = []
    for n, e in enumerate(edits, 1):
        def bad(why: str) -> DcError:
            return DcError(f"--edits edit {n}: {why}; nothing stored")

        if not isinstance(e, dict):
            raise bad("not an object")
        create = "create" in e
        want = {"file", "create", "new"} if create else {"file", "old", "new"}
        if set(e) != want:
            raise bad(f"its keys must be {', '.join(sorted(want))}")
        if create and e["create"] is not True:
            raise bad("'create' must be true")
        for name in want - {"create"}:
            if not isinstance(e[name], str):
                raise bad(f"'{name}' must be a string")
            try:
                e[name].encode("utf-8")
            except UnicodeError:
                raise bad(f"'{name}' is not valid text")
        if not create:
            if not e["old"]:
                raise bad("empty 'old'")
            if _lf(e["old"]) == _lf(e["new"]):
                raise bad("'old' and 'new' are the same")
            if "\r" in _lf(e["old"]) + _lf(e["new"]):
                raise bad("a lone carriage return")
        try:
            rel = safe_path(root, e["file"])
        except DcError as exc:
            raise bad(str(exc))
        if key(root, rel) not in allowed:
            raise bad(f"{rel} is outside --allow")
        out.append({**e, "file": rel})
    return out


def summary(edit: dict) -> dict:
    """What the sidecar keeps of one edit."""
    create = bool(edit.get("create"))
    return {"file": edit["file"], "kind": "create" if create else "replace",
            "old_sha256": "" if create else sha(edit["old"]), "new_sha256": sha(edit["new"])}


# -- in memory -----------------------------------------------------------------------

def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def _replace(data: bytes, old: str, new: str, where: str) -> bytes:
    bom = BOM if data.startswith(BOM) else b""
    try:
        text = data[len(bom):].decode("utf-8")
    except UnicodeError:
        raise DcError(f"{where}: not UTF-8; give it to dca-fixer")
    crlf = text.count("\r\n")
    if text.count("\r") != crlf or (crlf and text.count("\n") != crlf):
        raise DcError(f"{where}: mixed line endings; give it to dca-fixer")
    text, old, new = _lf(text), _lf(old), _lf(new)
    at = text.find(old)
    if at < 0:
        raise DcError(f"{where}: the old text is not there")
    if text.find(old, at + 1) >= 0:  # from at + 1: overlapping matches count too
        raise DcError(f"{where}: the old text is there more than once")
    text = text[:at] + new + text[at + len(old):]
    if crlf:
        text = text.replace("\n", "\r\n")
    return bom + text.encode("utf-8")


def plan(root: Path, tickets: list[dict]) -> dict:
    """Every edit of every ticket, in order, without writing.

    `tickets`: [{id, allow: [rel], edits: [edit], recorded: [summary]}]. Returns
    {key: {file, old: bytes or None, new: bytes}}; the first mismatch raises.
    """
    files: dict[str, dict] = {}
    for t in tickets:
        edits, recorded, fid = t["edits"], t["recorded"], t["id"]
        if not isinstance(edits, list) or len(edits) != len(recorded):
            raise DcError(f"{fid}: its edits file does not hold the {len(recorded)} recorded edit(s)")
        allowed = {key(root, p) for p in t["allow"]}
        for n, (edit, rec) in enumerate(zip(edits, recorded), 1):
            where = f"{fid} edit {n} ({rec['file']})"
            try:
                same = summary(edit) == rec
            except (KeyError, TypeError, AttributeError, UnicodeError):
                same = False
            if not same:
                raise DcError(f"{where}: the edits file differs from the recorded sha256")
            try:
                rel = safe_path(root, rec["file"])
            except DcError as exc:
                raise DcError(f"{where}: {exc}")
            k = key(root, rel)
            if k not in allowed:
                raise DcError(f"{where}: not in the ticket's --allow")
            entry = files.get(k)
            path = root / rel
            if rec["kind"] == "create":
                if entry or os.path.lexists(path):
                    raise DcError(f"{where}: create, but the file exists")
                _check_parents(root, k, files, where)
                files[k] = {"file": rel, "old": None, "new": edit["new"].encode("utf-8")}
                continue
            if not entry:
                if not path.is_file():
                    raise DcError(f"{where}: no such file")
                data = path.read_bytes()
                entry = files[k] = {"file": rel, "old": data, "new": data}
            entry["new"] = _replace(entry["new"], edit["old"], edit["new"], where)
    return files


def _check_parents(root: Path, k: str, files: dict, where: str) -> None:
    """A new file's folders must be folders, on disk and among the other new files."""
    base = os.path.normcase(os.path.realpath(root))
    parent = os.path.dirname(k)
    while len(parent) > len(base):
        if parent in files or os.path.isfile(parent):
            raise DcError(f"{where}: a file is where a folder is needed")
        parent = os.path.dirname(parent)
    if any(other.startswith(k + os.sep) for other in files):
        raise DcError(f"{where}: a file is where a folder is needed")


# -- on disk -------------------------------------------------------------------------

def _current(path: Path) -> str | None:
    return sha(path.read_bytes()) if path.is_file() else None


def _drop(folder: Path) -> None:
    """Remove the apply folder; the journal goes first, so a part-removed folder means nothing."""
    (folder / JOURNAL).unlink(missing_ok=True)
    for p in folder.glob("*"):
        try:
            os.chmod(p, 0o600)  # a copied read-only mode would keep Windows from removing it
        except OSError:
            pass
    shutil.rmtree(folder, ignore_errors=True)


def write(root: Path, folder: Path, apply_id: str, files: dict, token: str = "") -> None:
    """Stage, journal, then replace one by one; any exception puts the old files back."""
    if folder.exists():
        _drop(folder)  # left by a kill before its journal: nothing was replaced
    folder.mkdir(parents=True)
    rows, folders = [], []
    for n, f in enumerate(files.values()):
        path = root / f["file"]
        (folder / f"new-{n}").write_bytes(f["new"])
        backup = None
        if f["old"] is not None:
            backup = f"old-{n}"
            (folder / backup).write_bytes(f["old"])
            shutil.copymode(path, folder / f"new-{n}")
        rows.append({"file": f["file"], "old": None if f["old"] is None else sha(f["old"]),
                     "new": sha(f["new"]), "backup": backup})
        missing = []
        for parent in Path(f["file"]).parents:
            if parent == Path(".") or (root / parent).exists():
                break
            missing.append(parent.as_posix())
        folders += [p for p in reversed(missing) if p not in folders]
    _dcio.atomic_write(folder / JOURNAL,
                       json.dumps({"apply": apply_id, "token": token, "files": rows,
                                   "folders": folders}) + "\n")
    try:
        for rel in folders:
            (root / rel).mkdir()
        for n, row in enumerate(rows):
            os.replace(folder / f"new-{n}", root / row["file"])
    except BaseException:
        restore(root, folder)
        raise


def restore(root: Path, folder: Path) -> list[str]:
    """Put the old files back from the journal. All files are judged before any is touched."""
    try:
        journal = json.loads((folder / JOURNAL).read_text(encoding="utf-8"))
        todo = []
        for row in journal["files"]:
            path = root / safe_path(root, row["file"])
            now = _current(path)
            if now == row["old"] and (now is not None or not os.path.lexists(path)):
                continue
            if now != row["new"]:
                raise DcError(f"APPLY BROKEN OFF: {row['file']} is neither the old nor the new content; "
                              "nothing touched. Restore it by hand (old copies are beside the journal)")
            saved = None
            if row["backup"]:
                saved = folder / Path(row["backup"]).name
                if _current(saved) != row["old"]:
                    raise DcError(f"APPLY BROKEN OFF: the saved copy of {row['file']} is damaged; "
                                  "nothing touched")
            todo.append((row["file"], path, saved))
        folders = [root / safe_path(root, p) for p in journal["folders"]]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DcError(f"APPLY BROKEN OFF: cannot use {folder.name}/{JOURNAL} ({exc}); nothing touched")
    for _, path, saved in todo:
        if saved is None:
            path.unlink()
        else:
            tmp = folder / "restore"
            shutil.copyfile(saved, tmp)
            shutil.copymode(path, tmp)
            os.replace(tmp, path)
    for p in reversed(folders):
        try:
            p.rmdir()
        except OSError:
            pass  # not made yet, or holds something else by now
    _drop(folder)
    return [rel for rel, _, _ in todo]


def recover(root: Path, folder: Path, recorded: bool) -> list[str]:
    """After a run that did not finish: the record decides. Recorded means the write was whole."""
    if not recorded:
        return restore(root, folder)
    _drop(folder)
    return []


def journal_id(folder: Path) -> str | None:
    """The apply id of an unfinished write in `folder`, or None when there is none."""
    path = folder / JOURNAL
    if not path.exists():
        return None
    try:
        return str(json.loads(path.read_text(encoding="utf-8"))["apply"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def finish(folder: Path) -> None:
    _drop(folder)


def journal_token(folder: Path) -> str | None:
    """Who wrote the unfinished write in `folder`; None when there is none, or it does not say."""
    try:
        return json.loads((folder / JOURNAL).read_text(encoding="utf-8"))["token"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
