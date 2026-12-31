"""`dc_review.py apply`: what `ticket --edits` records, and everything apply refuses."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry

from review_fixtures import (  # noqa: E402
    check, fails, side, LOOP, SUM, NEW, apply, dr, hand, link, made, refused, repo, ticket,
    unlink)
import _dcio  # noqa: E402
import dc_edits  # noqa: E402

# -- recording ------------------------------------------------------------------------------------
rec = repo("record")
stored = (rec / ".agent" / "drainclamp-project.json").read_bytes()
outside = tempfile.mkdtemp(prefix="dcout-")
link(rec / "j", outside)
for name, edits, said in (
        ("not JSON", "[", "not JSON"),
        ("an empty list", [], "non-empty"),
        ("not a list", {}, "non-empty"),
        ("not an object", [1], "not an object"),
        ("a missing key", [{"file": "a.py", "old": "x"}], "keys must be"),
        ("an unknown key", [{**LOOP, "why": "x"}], "keys must be"),
        ("a wrong type", [{**LOOP, "new": 3}], "must be a string"),
        ("create not true", [{**NEW, "create": 1}], "must be true"),
        ("an empty old", [{**LOOP, "old": ""}], "empty 'old'"),
        ("old equal to new", [{**LOOP, "new": LOOP["old"]}], "are the same"),
        ("a lone CR", [{**LOOP, "new": "a\rb"}], "carriage return"),
        ("a surrogate", '[{"file":"a.py","old":"x","new":"\\ud800"}]', "not valid text"),
        ("outside --allow", [{**LOOP, "file": "c.py"}], "outside --allow"),
        ("a later bad edit", [LOOP, {**LOOP, "file": "c.py"}], "edit 2")):
    rc, out = ticket(rec, "r1", edits)
    check(f"not recorded: {name}", rc != 0 and said in out
          and (rec / ".agent" / "drainclamp-project.json").read_bytes() == stored, (rc, out))
for bad in ("../x.py", "/x.py", "C:/x.py", "a.py:s", "d./x.py", "d /x.py", ".git/config", "s/.GIT/x",
            ".Agent/x", "s/.agent/x", "d//x", "j/x.py", "j"):
    try:
        dc_edits.safe_path(rec, bad)
        check(f"bad path {bad!r}", False)
    except _dcio.DcError as exc:
        check(f"bad path {bad!r}", "bad path" in str(exc), exc)
unlink(rec / "j")
check("a plain path passes, backslashes and ./ turned", dc_edits.safe_path(rec, ".\\d\\x.py") == "d/x.py")
rc, out = ticket(rec, "r1", [{**LOOP, "file": ".agent/x"}], allow=".agent/x")
check("a bad path is refused at once", rc != 0 and "bad path" in out, out)
rc, out = dr(rec, "ticket", "--round", "R1", "--id", "r1", "--allow", "a.py", "--file", "-", "--edits", "-")
check("--file and --edits can't both be -", rc != 0 and "both" in out, out)

ticket(rec, "r1", [LOOP])
ticket(rec, "r2", [SUM])
exact = side(rec)["rounds"][0]["exact"]
check("the record: ids in stored order, sha256 of ticket and texts",
      [e["id"] for e in exact] == ["r1", "r2"] and exact[0]["ticket_sha256"] == dc_edits.sha("TICKET r1")
      and exact[0]["edits"] == [{"file": "a.py", "kind": "replace", "old_sha256": dc_edits.sha(LOOP["old"]),
                                 "new_sha256": dc_edits.sha(LOOP["new"])}]
      and json.loads((rec / exact[0]["path"]).read_text(encoding="utf-8")) == [LOOP], exact)
md = rec / ".agent" / "review" / "R1" / "tickets.md"
check("tickets.md names the edits file and count",
      "exact edits: review/R1/edits/r1.json (1)" in md.read_text(encoding="utf-8"))
ticket(rec, "r1", [LOOP, SUM])
check("storing again moves it to the end", [e["id"] for e in side(rec)["rounds"][0]["exact"]] == ["r2", "r1"])
ticket(rec, "r2", None)
check("storing without --edits drops the entry", [e["id"] for e in side(rec)["rounds"][0]["exact"]] == ["r1"])

# -- refusals at apply ----------------------------------------------------------------------------
for n, (name, change, said, ids) in enumerate((
        ("a closed round", lambda r: r["rounds"][0].update(aborted="x"), ["closed"], ()),
        ("an id that is not fixing", lambda r: r["findings"][0].update(status="open"), ["r1", "open"], ("r1",)),
        ("a ticket of another round", lambda r: r["findings"][0].update(ticket_round="R0"), ["r1", "no ticket"], ("r1",)),
        ("a changed ticket text", lambda r: r["findings"][0].update(ticket="other"), ["r1", "differs"], ()),
        ("an id outside the fix's allow", lambda r: r["rounds"][0]["fix"]["allow"].pop("r1"), ["r1", "allow"], ()),
        ("a file outside the ticket's allow", lambda r: r["rounds"][0]["fix"]["allow"].update(r1=["b.py"]),
         ["r1", "a.py", "--allow"], ()),
        ("a changed sha in the record", lambda r: r["rounds"][0]["exact"][1]["edits"][0].update(new_sha256="0"),
         ["r2 edit 1", "a.py", "sha256"], ()),
        ("a changed count in the record", lambda r: r["rounds"][0]["exact"][0]["edits"].clear(), ["r1", "recorded"], ()),
        ("an unknown id", lambda r: None, ["r9"], ("r9",)),
        ("an id given twice", lambda r: None, ["twice"], ("r1", "r1")))):
    root = made(f"ref-{n}", [LOOP], [SUM])
    hand(root, change)
    refused(name, root, said, *ids)

root = made("ref-tamper", [LOOP], [SUM])
(root / ".agent" / "review" / "R1" / "edits" / "r2.json").write_text(
    json.dumps([{**SUM, "new": "total = 0"}]), encoding="utf-8")
refused("a changed edits file (the first ticket is fine)", root, ["r2 edit 1", "a.py", "sha256"])
(root / ".agent" / "review" / "R1" / "edits" / "r2.json").unlink()
refused("a missing edits file", root, ["r2", "missing"])

refused("a ticket with no exact texts", made("ref-plain", [LOOP], None), ["r2", "dca-fixer"], "r2")
refused("no exact texts at all", made("ref-none", None, None), ["nothing to apply", "r1 r2", "dca-fixer"])


def mismatch(name, said, *tickets, setup=None, **kw):
    root = made(name, *tickets, **kw)
    if setup:
        setup(root)
    refused(name, root, said)


mismatch("old-missing", ["r2 edit 1", "a.py", "not there"], [LOOP], [{**SUM, "old": "nowhere"}])
mismatch("old-twice", ["r1 edit 1", "a.py", "more than once"], [{**LOOP, "old": "items"}])
mismatch("old-overlaps", ["r1 edit 2", "b.py", "more than once"],
         [LOOP, {"file": "b.py", "old": "aa", "new": "b"}],
         setup=lambda r: (r / "b.py").write_bytes(b"aaa\n"))
mismatch("later-sees-earlier", ["r2 edit 1", "a.py", "not there"], [LOOP], [{**LOOP, "new": "x"}])
mismatch("create-exists", ["r1 edit 2", "b.py", "exists"], [LOOP, NEW])
mismatch("create-twice", ["r2 edit 1", "n.py", "exists"],
         [{**NEW, "file": "n.py"}], [{**NEW, "file": "n.py", "new": "Z"}], allow="n.py")
mismatch("file-as-folder", ["r1 edit 2", "n/x", "folder"],
         [{**NEW, "file": "n"}, {**NEW, "file": "n/x"}], allow="n;n/x")
mismatch("file-as-folder-disk", ["r1 edit 1", "b.py/x", "folder"], [{**NEW, "file": "b.py/x"}], allow="b.py/x")
mismatch("no-such-file", ["r1 edit 1", "n.py", "no such file"], [{**LOOP, "file": "n.py"}], allow="n.py")
for name, data, said in (("mixed-endings", b"X = 1\r\nY = 2\n", "mixed"), ("lone-cr", b"X = 1\rY\n", "mixed"),
                         ("not-utf8", b"X = 1\n\xff\n", "not UTF-8")):
    mismatch(name, ["r1 edit 2", "b.py", said, "dca-fixer"], [LOOP, {"file": "b.py", "old": "X", "new": "Z"}],
             setup=lambda r, data=data: (r / "b.py").write_bytes(data))
mismatch("junction-after-record", ["r1 edit 2", "d/x", "symlink or junction"],
         [LOOP, {**NEW, "file": "d/x"}], allow="a.py;d/x", setup=lambda r: link(r / "d", outside))

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
