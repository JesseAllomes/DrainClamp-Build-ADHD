"""PII push gate (dc_pii.py): pii-redact parity, the smart name rule, the pre-push scan.

Sample PII is assembled at run time (J(...)) so that no line of this file matches a
detector and trips the gate on its own repository.
"""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "drainclamp-build-adhd" / "scripts"
REPO = SCRIPTS.parent.parent.parent
os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real config
# never the machine-wide pre-push hook: its scanner would refuse the fixtures pushed here
os.environ["GIT_CONFIG_GLOBAL"] = str(Path(tempfile.mkdtemp(prefix="dcgit-")) / "gitconfig")
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
sys.path.insert(0, str(SCRIPTS))
import dc_pii  # noqa: E402

fails = []


def check(name, cond, detail=""):
    detail = str(detail) if detail else ""
    print(f"{'PASS' if cond else 'FAIL'}  {name}{'  ' + detail if detail else ''}")
    if not cond:
        fails.append(name)


def J(*parts):
    return "".join(parts)


def kinds(text, **kw):
    return [f["kind"] for f in dc_pii.scan(text, **kw)]


def values(text, **kw):
    return [f["value"] for f in dc_pii.scan(text, **kw)]


JANE = J("Ja", "ne")
SMITH = J("Smi", "th")
EMAIL = J("jane", "@", "acme.com")
MOBILE = J("0412", " 345", " 678")

# 1. parity with pii-redact's own test cases (hooks/pii-redact.test.ts), its default modes
check("email and phone", kinds(J("email ", EMAIL, " or ring ", MOBILE), name_mode="all")
      == ["EMAIL", "PHONE"])
check("TFN with separators", kinds(J("TFN 123", " 456", " 782 for the file"), name_mode="all") == ["TFN"])
mixed = J("Participant ", JANE, " ", SMITH, " and D", "r Robert O'", "Brien met; roster: Ngu", "yen, Van.")
check("names in all mode, title and Last, First",
      [dc_pii.short_name(v) for v in values(mixed, name_mode="all")]
      == [J(JANE, " S."), "Robert O.", "Van N."], values(mixed, name_mode="all"))
ctx = J(JANE, " ", SMITH, " rang. Client: ", JANE, " ", SMITH, ".")
found = dc_pii.scan(ctx, name_mode="context")
check("context mode leaves the bare name alone", len(found) == 1 and found[0]["start"] > 10, found)
gov = J("CRN 123", " 456 789A, My Aged Care A", "C1234", "5678, TAC claim 12", "345678, DVA NX12",
        "3456, ABN 51 824", " 753 556, passport PA123", "4567")
check("government identifiers", kinds(gov, name_mode="all")
      == ["CENTRELINK", "AGEDCARE", "TAC", "DVA", "ABN", "PASSPORT"], kinds(gov, name_mode="all"))
listed = J(JANE, " ", SMITH, ", Van Ngu", "yen and Bob Jo", "nes at the Mil", "dura office")
terms = [J(JANE, " ", SMITH), J("Ngu", "yen, Van"), J("Mil", "dura")]
check("listed mode masks only the list", values(listed, name_mode="listed", terms=terms)
      == [J(JANE, " ", SMITH), J("Van Ngu", "yen"), J("Mil", "dura")])
check("allowlist domain and extra terms", kinds(J("Mil", "dura office <", EMAIL, "> rang"),
      terms=[J("Mil", "dura")], allowlist=["@acme.com"], name_mode="all") == ["NAME"])
check("a landline in a page", kinds(J("<p>Call us on (03) 5021", " 1234</p>")) == ["PHONE"])
key = J("sk-", "ant-api03-", "abcdefghijklmnopqrstuvwxyz0123456789")
sec = J("ANTHROPIC_API_KEY=", key, "; refresh_", "token: \"rt_9f8e7d6c5b4a3210zz\"; const token = request.headers.token")
check("secrets, and a code reference left alone", kinds(sec) == ["SECRET", "SECRET"], kinds(sec))
check("a reserved test domain is not an email", kinds(J("a", "@b.example.invalid")) == [])
check("a no-reply mailbox is no person's address", kinds(J("Co-Authored-By: C <noreply", "@anthropic.com>"))
      == [] and kinds(J("1+u@users", ".noreply.github.com")) == [])
check("a Luhn-valid run not starting 2-6 is not a card", kinds(J("1761", "234567890", "12")) == []
      and kinds(J("4111 1111", " 1111 1111")) == ["CARD"])

# 2. the smart name rule (the gate default): people, not Title Case phrases
for text, want in [
        (J(JANE, " ", SMITH, " rang about the roster."), [J(JANE, " ", SMITH)]),
        (J(JANE, " ", SMITH, " Support Worker"), [J(JANE, " ", SMITH)]),
        (J("Participant: Ju", "ne Taylor"), [J("Ju", "ne Taylor")]),
        (J("Dear M", "r Ngu", "yen"), [J("M", "r Ngu", "yen")]),
        (J("D", "r Jo", "nes"), [J("D", "r Jo", "nes")]),
        (J("Jos", "é Garc", "ía joined"), [J("Jos", "é Garc", "ía")]),
        (J(SMITH, ", ", JANE, ";Le", "e, Kim"), [J(SMITH, ", ", JANE), J("Le", "e, Kim")]),
        (J(SMITH.upper(), ", ", JANE.upper(), "\t38h"), [J(SMITH.upper(), ", ", JANE.upper())]),
        ("Payment for Weekday Day Rate", []), ("Name: Base Rate", []),
        ("Rate, Hours, Allowance", []), (J("Yesterday, ", JANE, " called"), []),
        ("Mon Tue Wed", []), ("Run Gate 4 then Context Purged", []), ("Mark Complete", []),
        ("NDIS Worker Screening Check", []), ("Claude Code session", []), ("Grant Access", []),
        ("License\n\nCopyright", [])]:
    check(f"smart: {text!r}", values(text) == want, values(text))

# 3. the pre-push scan over a real repository and remote
tmp = Path(tempfile.mkdtemp(prefix="dcpii-"))
home = tmp / "home"
home.mkdir()
(tmp / "no-names.txt").write_text("", encoding="utf-8")
(home / "config.json").write_text(json.dumps({"pii_names_file": str(tmp / "no-names.txt")}),
                                  encoding="utf-8")
remote = tmp / "remote.git"
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
repo = tmp / "repo"
subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True, capture_output=True)


def git(*args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def commit(files, msg="change"):
    for rel, body in files.items():
        p = repo / rel
        if body is None:
            p.unlink()
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        (p.write_bytes if isinstance(body, bytes) else lambda b: p.write_text(b, encoding="utf-8"))(body)
    git("add", "-A")
    git("commit", "-q", "-m", msg)
    return git("rev-parse", "HEAD")


def pii(*args, stdin=""):
    proc = subprocess.run([sys.executable, "-B", str(SCRIPTS / "dc_pii.py"), "--root", str(repo),
                           "--home", str(home), *args], input=stdin, capture_output=True,
                          text=True, encoding="utf-8")
    return proc.returncode, proc.stdout + proc.stderr


def prepush():
    """The ref line git hands a pre-push hook for `git push origin HEAD:main`."""
    try:
        rsha = git("rev-parse", "origin/main")
    except subprocess.CalledProcessError:
        rsha = dc_pii.ZERO
    return pii("prepush", stdin=f"refs/heads/main {git('rev-parse', 'HEAD')} refs/heads/main {rsha}\n")


def push():
    git("push", "-q", "origin", "HEAD:main")
    git("fetch", "-q")


commit({"README.md": "Nothing personal here.\n"}, "start")
rc, out = prepush()
check("a clean first push passes", rc == 0 and "clean" in out, out)
push()

c1 = commit({"owner.txt": J("owner ", EMAIL, "\n")}, "add owner")
commit({"owner.txt": None}, "drop owner")
rc, out = prepush()
check("PII added then deleted is still refused (every commit scanned)",
      rc != 0 and f"{c1[:8]} owner.txt:1  EMAIL" in out, out)
check("the refusal never prints the value", EMAIL not in out, out)
git("reset", "-q", "--hard", "origin/main")

commit({"notes.txt": "ok\n"}, J("call ", MOBILE))
rc, out = prepush()
check("a commit message is scanned", rc != 0 and "(commit message):1  PHONE" in out, out)
git("reset", "-q", "--hard", "origin/main")

commit({J(JANE, "_", SMITH, "_payslip.txt"): "x\n"}, "file")
rc, out = prepush()
check("a file name is scanned", rc != 0 and "(file name)" in out and "NAME" in out, out)
git("reset", "-q", "--hard", "origin/main")

buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("[Content_Types].xml", "<Types/>")
    z.writestr("xl/sharedStrings.xml", J("<sst><si><t>TFN 123", " 456 782</t></si></sst>"))
commit({"rates.xlsx": buf.getvalue()}, "sheet")
rc, out = prepush()
check("text inside an .xlsx is scanned", rc != 0 and "rates.xlsx" in out and "TFN" in out, out)
git("reset", "-q", "--hard", "origin/main")

commit({"logo.png": b"\x89PNG\r\n\x1a\n\0\0\0binary"}, "logo")
rc, out = prepush()
check("an unreadable binary is refused", rc != 0 and "logo.png  UNSCANNABLE" in out, out)
commit({dc_pii.ALLOW_FILE: "path *.png  logo, no people\n"}, "allow logo")
rc, out = prepush()
check("a path rule in the pushed allow file lets it through", rc == 0, out)
push()

c2 = commit({"team.md": J("Contact ", JANE, " ", SMITH, " for help\n")}, "team")
rc, out = prepush()
check("a person's name is refused", rc != 0 and "team.md:1  NAME" in out, out)
rc, out = pii("allow", "--at", f"{c2}:team.md:1", "--kind", "NAME", "--reason", "public author")
allow_text = (repo / dc_pii.ALLOW_FILE).read_text(encoding="utf-8")
check("allow writes a hashed rule, never the value", rc == 0 and SMITH not in allow_text
      and dc_pii.value_hash(J(JANE, " ", SMITH)) in allow_text, (out, allow_text))
rc, out = prepush()
check("an allow rule not yet committed does not count", rc != 0, out)
git("add", "-A")
git("commit", "-q", "-m", "allow author")
rc, out = prepush()
check("the committed allow rule lets the name through", rc == 0, out)
push()

commit({dc_pii.ALLOW_FILE: "nonsense line\n"}, "break allow")
rc, out = prepush()
check("a malformed allow file refuses (fail closed)", rc != 0 and "fail closed" in out, out)
git("reset", "-q", "--hard", "origin/main")

head = git("rev-parse", "HEAD")
rc, out = pii("prepush", stdin=f"refs/heads/dc/proj-c1 {head} refs/heads/dc/proj-c1 {dc_pii.ZERO}\n")
check("a builder branch dc/* is never pushed", rc != 0 and "stays local" in out, out)
rc, out = pii("prepush", stdin=f"refs/heads/main {head} refs/heads/dc/x {dc_pii.ZERO}\n")
check("nor is anything pushed onto a dc/* remote branch", rc != 0 and "stays local" in out, out)
rc, out = pii("prepush", stdin=f"(delete) {dc_pii.ZERO} refs/heads/old {git('rev-parse', 'HEAD')}\n")
check("deleting a remote branch publishes nothing", rc == 0, out)
rc, out = prepush()
check("commits already on the remote are not scanned again", rc == 0 and "0 commit(s)" in out, out)

(home / "config.json").write_text("{not json", encoding="utf-8")
commit({"a.txt": "fine\n"}, "fine")
rc, out = prepush()
check("an unreadable config refuses (fail closed)", rc != 0 and "fail closed" in out, out)
(home / "config.json").write_text("{}", encoding="utf-8")

# history audit: --remote sees only what the remote holds; --full lists everything
commit({"local.txt": J("ring ", MOBILE, "\n")}, "local only")
rc, out = pii("scan", "--history", "--remote", "origin")
check("a remote history audit ignores unpushed commits", rc == 0 and "clean" in out, out)
rc, out = pii("scan", "--history", "--full")
check("a full-history audit sees local commits too", rc != 0 and "local.txt:1  PHONE" in out, out)
git("reset", "-q", "--hard", "origin/main")

# 4. drift against a pii-redact checkout
src = tmp / "pii-redact"
subprocess.run(["git", "init", "-q", "-b", "main", str(src)], check=True)
(src / "hooks").mkdir()
(src / "hooks" / "redact.ts").write_text("// detectors v2\n", encoding="utf-8")
subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(src), "add", "-A"], check=True)
subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(src), "commit", "-q",
                "-m", "v2"], check=True)
(home / "config.json").write_text(json.dumps({"pii_redact_repo": str(src), "pii_redact_ref": "main"}),
                                  encoding="utf-8")
rc, out = pii("drift")
check("a changed pii-redact detector file warns", rc != 0 and "changed since the port" in out, out)
saved = dict(dc_pii.PORTED_FROM)
dc_pii.PORTED_FROM["sha256"] = hashlib.sha256(b"// detectors v2\n").hexdigest()
check("a matching hash is quiet", dc_pii.cmd_drift(str(home)) == 0)
dc_pii.PORTED_FROM.update(saved)
(home / "config.json").write_text("{}", encoding="utf-8")
rc, out = pii("drift")
check("drift with no pii_redact_repo says it was not checked", rc == 0 and "not checked" in out, out)

# 5. this repository's own files pass its gate (with its committed allow file)
rules = dc_pii.parse_allow((REPO / dc_pii.ALLOW_FILE).read_text(encoding="utf-8")
                           if (REPO / dc_pii.ALLOW_FILE).exists() else "")
listed_files = subprocess.run(["git", "-C", str(REPO), "ls-files", "-co", "--exclude-standard"],
                              capture_output=True, text=True).stdout.splitlines()
hits = []
for rel in listed_files:
    p = REPO / rel
    if not p.is_file() or rel.startswith("tests/fixtures/"):
        continue
    try:
        blob = p.read_bytes()
    except OSError:
        continue
    dc_pii.scan_blob(REPO, hits, {"name_mode": "smart", "terms": [], "allowlist": [], "paths": True}, rules,
                     "WORKTREE", rel, blob)
check("the repository's own files scan clean", not hits,
      [f"{h['where']}:{h['line']} {h['kind']}" for h in hits[:10]])

# 6. review R12 hardening: tags, XML attributes, diff headers, masked file names, allow rules,
#    Office parts, and the destination remote of a new branch
OPTS = {"name_mode": "smart", "terms": [], "allowlist": []}
NORULES = {"values": set(), "paths": []}
ZERO = dc_pii.ZERO

# r49: an annotated tag's message is scanned
git("tag", "-a", "-m", J("contact ", EMAIL), "v-pii")
tag_sha = git("rev-parse", "v-pii")
rc, out = pii("prepush", stdin=f"refs/tags/v-pii {tag_sha} refs/tags/v-pii {ZERO}\n")
check("an annotated tag message is scanned", rc != 0 and "(tag message)" in out and EMAIL not in out, out)
git("tag", "-d", "v-pii")

# r50: contact details held in XML attribute values are scanned
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("word/document.xml", "<w:document/>")
    z.writestr("word/_rels/document.xml.rels",
               J('<Relationships><Relationship Id="rId1" Type="link" Target="mailto:', EMAIL,
                 '" TargetMode="External"/></Relationships>'))
hits = []
dc_pii.scan_blob(repo, hits, OPTS, NORULES, "WORKTREE", "x.docx", buf.getvalue())
check("a mailto: attribute in an Office part is scanned", any(h["kind"] == "EMAIL" for h in hits), hits)

# r55: opaque Office parts are refused, media is not
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("word/document.xml", "<w:document/>")
    z.writestr("word/embeddings/sheet.xlsx", b"PK-opaque")
hits = []
dc_pii.scan_blob(repo, hits, OPTS, NORULES, "WORKTREE", "x.docx", buf.getvalue())
check("an embedded object in an Office file is UNSCANNABLE",
      any(h["kind"] == "UNSCANNABLE" and h["where"] == "x.docx" for h in hits), hits)
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("word/document.xml", "<w:document/>")
    z.writestr("word/media/image1.png", b"\x89PNG")
hits = []
dc_pii.scan_blob(repo, hits, OPTS, NORULES, "WORKTREE", "x.docx", buf.getvalue())
check("media images in an Office file are not refused", not hits, hits)

# r51: an added line starting "++ " is content, not a file header
base = git("rev-parse", "HEAD")
commit({"pp.txt": J("one\n++ ", EMAIL, "\nring ", MOBILE, "\n")}, "plus plus")
rc, out = pii("scan", "--range", f"{base}..HEAD")
check("an added line beginning '++ ' is scanned", rc != 0 and "pp.txt:2  EMAIL" in out, out)
check("later lines of that file are still scanned", "pp.txt:3  PHONE" in out, out)
git("reset", "-q", "--hard", base)

# r52: a flagged file name is withheld from the refusal
fname = J("Ma", "ry_", "Ngu", "yen_payslip.txt")
commit({fname: "x\n"}, "named file")
rc, out = prepush()
check("a flagged file name is never printed", rc != 0 and J("Ma", "ry") not in out and J("Ngu", "yen") not in out
      and "payslip" not in out and "file name withheld sha256:" in out and "git show --name-only" in out, out)
git("reset", "-q", "--hard", base)

# r53: an allow rule that matches everything fails closed; a push adding rules says so
for glob in ["*", "**", "*/*", "**/*", "*.*"]:
    try:
        dc_pii.parse_allow(f"path {glob}  x\n")
        refused = False
    except dc_pii.DcError:
        refused = True
    check(f"allow path rule {glob!r} is refused", refused)
commit({dc_pii.ALLOW_FILE: "path *  x\n"}, "allow everything")
rc, out = prepush()
check("an allow-everything path rule fails closed", rc != 0 and "line 1" in out
      and "matches everything" in out, out)
git("reset", "-q", "--hard", base)
existing_allow = (repo / dc_pii.ALLOW_FILE).read_text(encoding="utf-8") \
    if (repo / dc_pii.ALLOW_FILE).exists() else ""
commit({dc_pii.ALLOW_FILE: existing_allow + "path docs/a.txt  reason\n"}, "allow a doc")
rc, out = prepush()
check("a push that adds an allow rule says so",
      "this push adds 1 allow rule(s): path sha256:" in out and "docs/a.txt" not in out, out)
git("reset", "-q", "--hard", base)

# r48: a new branch pushed to a second remote is scanned in full
remote_b = tmp / "remote-b.git"
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote_b)], check=True)
git("remote", "add", "b", str(remote_b))
old = commit({"old.txt": J("owner ", EMAIL, "\n")}, "old contact")
git("push", "-q", "origin", "HEAD:main")
git("fetch", "-q", "origin")
new_branch = f"refs/heads/main {old} refs/heads/fresh {ZERO}\n"
rc, out = pii("prepush", "--remote", "b", stdin=new_branch)
check("a new branch to a second remote scans commits only the first holds",
      rc != 0 and f"{old[:8]} old.txt:1  EMAIL" in out, out)
rc, out = pii("prepush", "--remote", "origin", stdin=new_branch)
check("a new branch excludes commits the destination remote already has", rc == 0, out)
rc, out = pii("prepush", "--remote", str(remote_b), stdin=new_branch)
check("a URL as the remote scans everything (fail closed)", rc != 0 and "old.txt:1  EMAIL" in out, out)
rc, out = pii("prepush", stdin=new_branch)
check("no remote name scans everything (fail closed)", rc != 0 and "old.txt:1  EMAIL" in out, out)

# review R13 additions
keep = git("rev-parse", "HEAD")


def restore_remote():
    git("reset", "-q", "--hard", keep)
    git("push", "-q", "-f", "origin", f"{keep}:main")
    git("fetch", "-q", "origin")


# r54: a configured names file that is missing fails closed; a BOM is stripped
try:
    dc_pii.options({"pii_names_file": str(tmp / "missing-names.txt")})
    missing_msg = None
except dc_pii.DcError as exc:
    missing_msg = str(exc)
check("a configured but missing names file fails closed", missing_msg is not None
      and "not found" in missing_msg, missing_msg)
(tmp / "bom-names.txt").write_text("﻿" + J("Ngu", "yen") + "\n", encoding="utf-8")
(tmp / "plain-names.txt").write_text(J("Ngu", "yen") + "\n", encoding="utf-8")
bom_terms = dc_pii.options({"pii_names_file": str(tmp / "bom-names.txt")})["terms"]
plain_terms = dc_pii.options({"pii_names_file": str(tmp / "plain-names.txt")})["terms"]
check("a BOM on the first name is stripped", bom_terms == plain_terms and bool(bom_terms),
      (bom_terms, plain_terms))
try:
    dc_pii.options({})
    default_ok = True
except dc_pii.DcError:
    default_ok = False
check("no configured names file does not raise", default_ok)

# r66: a tel: attribute with no '@' is scanned
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("word/document.xml", "<w:document/>")
    z.writestr("word/_rels/document.xml.rels",
               J('<Relationships><Relationship Id="rId1" Type="link" Target="tel:',
                 MOBILE.replace(" ", ""), '" TargetMode="External"/></Relationships>'))
hits = []
dc_pii.scan_blob(repo, hits, OPTS, NORULES, "WORKTREE", "x.docx", buf.getvalue())
check("a tel: attribute without '@' in an Office part is scanned",
      any(h["kind"] == "PHONE" for h in hits), hits)

# r78: whitespace round '=' does not hide an attribute value
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("word/document.xml", "<w:document/>")
    z.writestr("word/_rels/document.xml.rels",
               J('<Relationships><Relationship Id="rId1" Type="link" Target = "mailto:', EMAIL,
                 '" TargetMode="External"/></Relationships>'))
hits = []
dc_pii.scan_blob(repo, hits, OPTS, NORULES, "WORKTREE", "x.docx", buf.getvalue())
check("an attribute with spaces round '=' is scanned", any(h["kind"] == "EMAIL" for h in hits), hits)

# r71: bracket classes are wildcards too
for glob in ["[!/]*", "*[!~]", "[a-z]*/*"]:
    try:
        dc_pii.parse_allow(J("path ", glob, "  x\n"))
        refused = False
    except dc_pii.DcError:
        refused = True
    check(f"allow path rule {glob!r} is refused", refused)
for glob in ["src/[ab]*.py", "[ab].txt"]:
    try:
        ok_rules = dc_pii.parse_allow(J("path ", glob, "  x\n"))
        accepted = glob in ok_rules["paths"]
    except dc_pii.DcError:
        accepted = False
    check(f"allow path rule {glob!r} is accepted", accepted)

# r73: the added-rules line never prints a glob
cur_allow = (repo / dc_pii.ALLOW_FILE).read_text(encoding="utf-8") \
    if (repo / dc_pii.ALLOW_FILE).exists() else ""
commit({dc_pii.ALLOW_FILE: cur_allow + J("path ", "Ma", "ry_", "Ngu", "yen_payslip.pdf  binary\n")},
       "allow a named file")
rc, out = prepush()
check("an added path rule is shown as a hash, never its glob",
      "path sha256:" in out and J("Ma", "ry") not in out and J("Ngu", "yen") not in out, out)
git("reset", "-q", "--hard", keep)

# r76: an inner annotated tag's message is scanned
git("tag", "-a", "-m", J("ring ", MOBILE), "v-inner")
git("tag", "-a", "-m", "outer", "v-outer", "v-inner")
outer_sha = git("rev-parse", "v-outer")
rc, out = pii("prepush", stdin=f"refs/tags/v-outer {outer_sha} refs/tags/v-outer {ZERO}\n")
check("an inner annotated tag message is scanned",
      rc != 0 and "(tag message)" in out and MOBILE.replace(" ", "") not in out
      and MOBILE not in out, out)
git("tag", "-d", "v-outer")
git("tag", "-d", "v-inner")

# r75: a hit in a modified file with a flagged name withholds the name
named = J("Ma", "ry_", "Ngu", "yen_notes.txt")
commit({named: "x\n"}, "named file")
push()
commit({named: "x\n" + J("mail ", EMAIL, "\n")}, "add contact to named file")
rc, out = prepush()
check("a hit in a modified file with a flagged name never prints the name",
      rc != 0 and "EMAIL" in out and J("Ma", "ry") not in out and J("Ngu", "yen") not in out
      and "file name withheld sha256:" in out, out)
restore_remote()

# r63: an unreadable allow file on the remote side counts every new rule as added
commit({dc_pii.ALLOW_FILE: "nonsense line\n"}, "break remote allow")
push()
commit({dc_pii.ALLOW_FILE: "path docs/b.txt  fixture\n"}, "valid allow")
rc, out = prepush()
check("an unreadable old allow file counts every new rule as added",
      "this push adds 1 allow rule(s)" in out and "Traceback" not in out, out)
restore_remote()

# local user paths: a finding only for a public destination. Built from pieces; `gh` is never run.
import argparse  # noqa: E402
import contextlib  # noqa: E402

BS, WHO = chr(92), J("zed", "q")
HOME_DIR = J("Us", "ers")
paths = [J("C:", BS, HOME_DIR, BS, WHO, BS, "a.log"), J("C:/", HOME_DIR, "/", WHO, "/a.log"),
         J("C:", BS, BS, HOME_DIR, BS, BS, WHO, BS, BS), J("/c/", HOME_DIR, "/", WHO, "/x"),
         J('"/', HOME_DIR, "/", WHO, '/x"'), J("/ho", "me/", WHO, "/x"), J("file:///ho", "me/", WHO, "/x"),
         J("C:", BS, HOME_DIR, BS, WHO), J("C:", BS, HOME_DIR, BS, WHO, " Q", BS, "a"),
         J("C:", BS, HOME_DIR, BS, "z", chr(233), "d", BS),
         J("C:", BS, HOME_DIR, BS, WHO, ">"), J("PS C:", BS, HOME_DIR, BS, WHO, "> git status"),
         J("PS C:", BS, HOME_DIR, BS, WHO, "> cd /tmp"),
         # nothing after the name
         J('HOME="/ho', "me/", WHO, '"'), J("cd /", HOME_DIR, "/", WHO), J("/c/", HOME_DIR, "/", WHO, " x"),
         # a placeholder in the words after the name
         J("C:", BS, HOME_DIR, BS, WHO, " or %APPDATA%", BS, "tool"),
         J("C:", BS, HOME_DIR, BS, WHO, " (and/or D:", BS, "data)")]
for text in paths:
    check(f"user path found, shape {paths.index(text)}",
          [f["kind"] for f in dc_pii.user_paths(text)] == ["USERPATH"])
names = ["<name>", "{user}", "%USERNAME%", "$USER", "*", "...", "username", "Public", "Default", "runner", "me"]
quiet = [J("C:", BS, HOME_DIR, BS, n, BS) for n in names] + [J("/ho", "me/", n, "/") for n in names]
quiet += [J("https://host/ho", "me/page/x"), J("https://host:80/ho", "me/", WHO, "/"),
          J("GET /us", "ers/123/posts"), J("src/", HOME_DIR, "/models/a.py"), J("$BASE/ho", "me/", WHO, "/"),
          J("C:", BS, HOME_DIR, BS), J("the /ho", "me/ folder")]
got = [t for t in quiet if dc_pii.user_paths(t)]
check("placeholders, generic names and URLs pass", not got, got)
ends = [dc_pii.user_paths(J("C:", BS, HOME_DIR, BS, WHO, tail))[0] for tail in ("", ")", ").", "." + BS)]
check("punctuation after a path is not part of it", {f["value"] for f in ends} == {ends[0]["value"]}
      and all(f["end"] - f["start"] == len(f["value"]) for f in ends), [f["value"][-3:] for f in ends])
for part, attr in (("xl/workbook.xml", J('<x15ac:absPath url="C:', BS, HOME_DIR, BS, WHO, BS, 'Docs"/>')),
                   ("xl/_rels/a.rels", J('<Relationship Target="file:///C:/', HOME_DIR, "/", WHO, '%20q/b.xlsx"/>'))):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(part, attr)
    hits = []
    dc_pii.scan_blob(repo, hits, {**OPTS, "paths": True}, NORULES, "WORKTREE", "x.xlsx", buf.getvalue())
    check(f"a user path in an attribute of {part} is found", any(h["kind"] == "USERPATH" for h in hits), hits)
check("local commits and scan() leave paths alone", not dc_pii.scan(paths[1]))

base = git("rev-parse", "HEAD")
leak = commit({"run.txt": J("log at ", paths[1], "\n")}, "a log path")
ref = f"refs/heads/main {leak} refs/heads/main {base}\n"
rc, out = pii("prepush", "--remote", "origin", stdin=ref)
check("a user path holds a push to a remote that can't be checked",
      rc != 0 and f"{leak[:8]} run.txt:1  USERPATH" in out, out)
check("the user name is never printed", WHO not in out, out)
asked = []


def pushed(private, refs):
    real, dc_pii.remote_private = dc_pii.remote_private, lambda root, remote: asked.append(remote) or private
    out = io.StringIO()
    try:
        with contextlib.redirect_stderr(out):
            rc = dc_pii.cmd_prepush(repo, refs, str(home), "origin")
    finally:
        dc_pii.remote_private = real
    return rc, out.getvalue()


rc, out = pushed(True, ref)
check("a private remote may hold it", rc == 0 and asked == ["origin"], (rc, out, asked))
rc, out = pushed(False, ref)
check("a public remote may not", rc != 0 and "USERPATH" in out, out)
del asked[:]
rc, out = pushed(True, f"refs/heads/main {base} refs/heads/main {base}\n")
check("with no user path nobody is asked about the remote", rc == 0 and not asked, (out, asked))
rc, out = pii("allow", "--at", f"{leak}:run.txt:1", "--kind", "USERPATH", "--reason", "a sample")
check("allow works for a user path, hashed", rc == 0 and WHO not in out
      and WHO not in (repo / dc_pii.ALLOW_FILE).read_text(encoding="utf-8"), out)
commit({}, "allow the sample")
rc, out = prepush()
check("the allowed path passes", rc == 0, out)
git("reset", "-q", "--hard", base)

mixed = commit({"m.txt": J("C:/", HOME_DIR, "/", EMAIL, "/f\n")}, "folder named by address")
rc, out = pushed(True, f"refs/heads/main {mixed} refs/heads/main {base}\n")
check("an address inside a path is still refused for a private remote",
      rc != 0 and "m.txt:1  EMAIL" in out and "USERPATH" not in out, out)
git("reset", "-q", "--hard", base)
check("a remote that is not on GitHub can't be checked",
      not dc_pii.remote_private(repo, "origin") and not dc_pii.remote_private(repo, None))

# the real question to gh, with a stand-in for gh itself
git("remote", "add", "hub", "https://github.com/o/r.git")
real_which, real_run, gh = dc_pii.shutil.which, dc_pii.subprocess.run, str(tmp / "bin" / "gh")


def gh_says(answer, rc=0):
    def run(argv, **kw):
        if argv[0] != gh:
            return real_run(argv, **kw)
        asked.append(argv)
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, rc, answer, b"")
    del asked[:]
    dc_pii.shutil.which, dc_pii.subprocess.run = (lambda name: gh), run
    try:
        return dc_pii.remote_private(repo, "hub")
    finally:
        dc_pii.shutil.which, dc_pii.subprocess.run = real_which, real_run


check("a repository gh calls private is private", gh_says(b"true\n") is True
      and "repos/o/r" in asked[0], asked)
check("one it calls public is not", gh_says(b"false\n") is False and asked)
check("a gh that fails, can't start or hangs counts as public",
      not gh_says(b"true\n", 1) and asked and not gh_says(OSError("no gh")) and asked
      and not gh_says(subprocess.TimeoutExpired("gh", 1)) and asked)

# a scan of the whole history: one public remote among several is enough
leak = commit({"h.txt": J("log at ", paths[1], "\n")}, "a path in the history")


def history(public):
    real, dc_pii.remote_private = dc_pii.remote_private, lambda root, remote: remote not in public
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            rc = dc_pii.cmd_scan(repo, argparse.Namespace(range=None, tree=False, remote=None, full=True), str(home))
    finally:
        dc_pii.remote_private = real
    return rc, out.getvalue()


rc, out = history({"hub"})
check("a public second remote keeps user paths in a history scan", rc != 0 and "USERPATH" in out, out)
rc, out = history(set())
check("with only private remotes they are left out", "USERPATH" not in out, out)

shutil.rmtree(tmp, ignore_errors=True)
print("FAILURES: " + (", ".join(fails) if fails else "none"))
sys.exit(1 if fails else 0)
