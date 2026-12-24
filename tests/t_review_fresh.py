"""Gate 6 checks for dc_review.py: an edit after the packet or the scope check is STALE."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, FIX, check, fails, finding, fixing_repo, git, green, make_repo, rv, set_roadmap, side)
import dc_review  # noqa: E402


# -- staleness counts every finished round, not only the last ------------------------------------
sr = make_repo("stale-rounds")
(sr / "c.py").write_text("C = 1\n", encoding="utf-8")
rv(sr, "config", "--mode", "milestone")
green(sr)
rv(sr, "packet", "--milestone", "m1")
rv(sr, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(sr, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rv(sr, "finish", "--round", "R1")
green(sr)
rv(sr, "packet", "--milestone", "m1", "--only", "a.py")
rv(sr, "run", "--round", "R2", "--role", "critic-a", "--model", "sonnet")
rv(sr, "ingest", "--round", "R2", "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
rv(sr, "finish", "--round", "R2")
(sr / "c.py").write_text("C = 2\n", encoding="utf-8")
code, out = rv(sr, "check", "--milestone", "m1")
check("an edit to a file only an earlier round reviewed is STALE (exit 5)", code == 5 and "c.py" in out, out)

print()
# Packet-time evidence and complete filename inventory define review freshness.
from unittest.mock import patch

def clean_round(name):
    fresh = make_repo(name)
    rv(fresh, 'config', '--mode', 'milestone')
    green(fresh)
    rc, out = rv(fresh, 'packet', '--milestone', 'm1')
    check(name + ' packet created', rc == 0, out)
    rv(fresh, 'run', '--round', 'R1', '--role', 'critic-a', '--model', 'test')
    rv(fresh, 'ingest', '--round', 'R1', '--role', 'critic-a', '--file', '-', stdin='NO FINDINGS\n')
    return fresh

inventory_root = clean_round('inventory-new')
rc, out = rv(inventory_root, 'finish', '--round', 'R1')
check('fresh round finishes', rc == 0, out)
(inventory_root / '.agent' / 'cache').mkdir()
(inventory_root / '.agent' / 'cache' / 'noise').write_bytes(b'noise')
rc, out = rv(inventory_root, 'check', '--milestone', 'm1')
check('agent cache noise does not stale review', rc == 0, out)
(inventory_root / '__pycache__').mkdir()
(inventory_root / '__pycache__' / 'a.cpython-312.pyc').write_bytes(b'built by a test run')
rc, out = rv(inventory_root, 'check', '--milestone', 'm1')
check('an untracked cache appearing after review does not stale it', rc == 0, out)
(inventory_root / "build").mkdir()
(inventory_root / "build" / "gen.py").write_text("G = 1\n", encoding="utf-8")
git(inventory_root, "add", "build/gen.py")
rc, out = rv(inventory_root, "check", "--milestone", "m1")
check("a new tracked file under build/ after review is STALE", rc == 5 and "build/gen.py" in out, out)
git(inventory_root, "rm", "-q", "--cached", "build/gen.py")
(inventory_root / "build" / "gen.py").unlink(); (inventory_root / "build").rmdir()
new_source = inventory_root / 'nueva_漢.py'
new_source.write_text('X = 1\n', encoding='utf-8')
rc, out = rv(inventory_root, 'check', '--milestone', 'm1')
check('new Unicode filename after review is STALE', rc == 5 and 'STALE' in out, out)
rc, out = set_roadmap(inventory_root, 'done')
check('new filename holds roadmap close', rc == 5 and 'STALE' in out, out)
new_source.unlink()
(inventory_root / 'b.py').unlink()
rc, out = rv(inventory_root, 'check', '--milestone', 'm1')
check('deleted tracked filename outside packet is STALE', rc == 5 and 'STALE' in out, out)

for mutation in ('existing', 'addition', 'deletion'):
    during = clean_round('during-' + mutation)
    if mutation == 'existing':
        (during / 'a.py').write_text(A_PY + '# changed after packet\n', encoding='utf-8')
    elif mutation == 'addition':
        (during / 'nueva_漢.py').write_text('X = 2\n', encoding='utf-8')
    else:
        (during / 'b.py').unlink()
    rc, out = rv(during, 'finish', '--round', 'R1')
    check('finish rejects unticketed ' + mutation + ' after packet',
          rc == 5 and 'STALE' in out and not side(during)['rounds'][0]['finished'], out)

for after_scope in (False, True):
    scoped = fixing_repo('fresh-scoped-' + str(after_scope),
                         finding('loop stops one item early', 'for i in range(len(items) - 1):'))
    rv(scoped, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py', '--file', '-',
       stdin='TICKET r1\n')
    (scoped / 'a.py').write_text(FIX, encoding='utf-8')
    rc, out = rv(scoped, 'scope', '--round', 'R1')
    check('genuine fix scope succeeds ' + str(after_scope), rc == 0, out)
    check('scope pins the accepted bytes ' + str(after_scope),
          (side(scoped)['rounds'][0]['fix'].get('checked_hashes') or {}).get('a.py')
          == dc_review._hash(scoped, 'a.py'))
    rv(scoped, 'resolve', '--id', 'r1', '--fixed')
    if after_scope:
        (scoped / 'a.py').write_text(FIX + '# edit after scope\n', encoding='utf-8')
    rc, out = rv(scoped, 'finish', '--round', 'R1')
    check('finish validates scoped bytes ' + str(after_scope),
          (rc == 5 and 'STALE' in out) if after_scope else (rc == 0 and 'REVIEW-PASS' in out), out)

legacy = clean_round('legacy-unfinished')
legacy_path = legacy / '.agent' / 'drainclamp-project.json'
legacy_data = json.loads(legacy_path.read_text(encoding='utf-8'))
legacy_data['review']['rounds'][0].pop('packet_stamp', None)
legacy_path.write_text(json.dumps(legacy_data), encoding='utf-8')
rc, out = rv(legacy, 'finish', '--round', 'R1')
check('legacy round without packet hashes refuses finish', rc == 5 and 'STALE' in out, out)
finished_legacy = clean_round('legacy-finished')
rv(finished_legacy, 'finish', '--round', 'R1')
legacy_path = finished_legacy / '.agent' / 'drainclamp-project.json'
legacy_data = json.loads(legacy_path.read_text(encoding='utf-8'))
legacy_data['review']['rounds'][0].pop('inventory', None)
legacy_path.write_text(json.dumps(legacy_data), encoding='utf-8')
rc, out = rv(finished_legacy, 'check', '--milestone', 'm1')
check('legacy finished inventory cannot falsely pass', rc in (5, 6) and 'REVIEW-PASS' not in out, out)
with patch.object(dc_review.subprocess, 'run', side_effect=OSError('git unavailable')):
    try:
        dc_review._inventory(finished_legacy)
        inventory_closed = False
    except dc_review.DcError:
        inventory_closed = True
check('inventory fails closed when Git unavailable', inventory_closed)

# A scoped round cannot absorb a newly introduced, unread source filename.
coverage_root = clean_round('filename-anchor')
rv(coverage_root, 'finish', '--round', 'R1')
(coverage_root / 'new.py').write_text('N = 1\n', encoding='utf-8')
green(coverage_root)
rv(coverage_root, 'packet', '--milestone', 'm1', '--only', 'a.py')
rv(coverage_root, 'run', '--round', 'R2', '--role', 'critic-a', '--model', 'test')
rv(coverage_root, 'ingest', '--round', 'R2', '--role', 'critic-a', '--file', '-', stdin='NO FINDINGS\n')
rc, out = rv(coverage_root, 'finish', '--round', 'R2')
check('scoped round does not absorb unread new filename', rc in (5, 6) and 'REVIEW-PASS' not in out, out)
rc, out = rv(coverage_root, 'check', '--milestone', 'm1')
check('unread new filename still holds check', rc in (5, 6) and 'REVIEW-PASS' not in out, out)
if not side(coverage_root)['rounds'][-1].get('finished'):
    rv(coverage_root, 'abort', '--round', 'R2', '--reason', 'review omitted new file')
green(coverage_root)
rv(coverage_root, 'packet', '--milestone', 'm1', '--only', 'new.py')
rv(coverage_root, 'run', '--round', 'R3', '--role', 'critic-a', '--model', 'test')
rv(coverage_root, 'ingest', '--round', 'R3', '--role', 'critic-a', '--file', '-', stdin='NO FINDINGS\n')
rc, out = rv(coverage_root, 'finish', '--round', 'R3')
check('round actually reviewing new file clears coverage', rc == 0 and 'REVIEW-PASS' in out, out)
(coverage_root / 'new.py').write_text('N = 2\n', encoding='utf-8')
rc, out = rv(coverage_root, 'check', '--milestone', 'm1')
check('reviewed new filename remains content-stamped', rc == 5 and 'STALE' in out, out)

# Each successful fixer batch remains evidence when a later ticket starts.
for edit_earlier in (False, True):
    batches = fixing_repo('accepted-batches-' + str(edit_earlier),
                          finding('loop stops early', 'for i in range(len(items) - 1):'),
                          finding('constant value is wrong', 'X = 1', file='b.py', line=1))
    rv(batches, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py', '--file', '-',
       stdin='TICKET r1\n')
    (batches / 'a.py').write_text(FIX, encoding='utf-8')
    rv(batches, 'scope', '--round', 'R1')
    rv(batches, 'resolve', '--id', 'r1', '--fixed')
    rv(batches, 'ticket', '--round', 'R1', '--id', 'r2', '--allow', 'b.py', '--file', '-',
       stdin='TICKET r2\n')
    (batches / 'b.py').write_text('X = 2\n', encoding='utf-8')
    rc, out = rv(batches, 'scope', '--round', 'R1')
    check('second independent fix scope succeeds ' + str(edit_earlier), rc == 0, out)
    rv(batches, 'resolve', '--id', 'r2', '--fixed')
    if edit_earlier:
        (batches / 'a.py').write_text(FIX + '# unchecked later edit\n', encoding='utf-8')
    rc, out = rv(batches, 'finish', '--round', 'R1')
    check('finish honors cumulative checked batches ' + str(edit_earlier),
          (rc == 5 and 'STALE' in out) if edit_earlier else (rc == 0 and 'REVIEW-PASS' in out), out)

# BLOCKED fixes may close by a user disposition when their bytes never changed.
for disposition in ('waive', 'dismiss'):
    blocked_ticket = fixing_repo('closed-ticket-' + disposition,
                                finding('loop stops early', 'for i in range(len(items) - 1):'))
    rv(blocked_ticket, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py', '--file', '-',
       stdin='TICKET r1\n')
    rv(blocked_ticket, 'scope', '--round', 'R1')
    rv(blocked_ticket, 'decide', '--set', 'r1=' + disposition + ':user accepts unchanged code')
    rc, out = rv(blocked_ticket, 'finish', '--round', 'R1')
    check('unchanged ticket can finish after user ' + disposition,
          rc == 0 and 'REVIEW-PASS' in out, out)
waived_change = fixing_repo('changed-waived-ticket',
                           finding('loop stops early', 'for i in range(len(items) - 1):'))
rv(waived_change, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py', '--file', '-',
   stdin='TICKET r1\n')
(waived_change / 'a.py').write_text(FIX, encoding='utf-8')
rv(waived_change, 'scope', '--round', 'R1')
rv(waived_change, 'decide', '--set', 'r1=waive:user accepts original behavior')
rc, out = rv(waived_change, 'finish', '--round', 'R1')
check('changed waived-only path is never blessed', rc == 5 and 'STALE' in out, out)

for unrelated in (False, True):
    addition = fixing_repo('fixed-addition-' + str(unrelated),
                          finding('loop stops early', 'for i in range(len(items) - 1):'))
    rv(addition, 'ticket', '--round', 'R1', '--id', 'r1', '--allow', 'a.py;new_test.py',
       '--file', '-', stdin='TICKET r1\n')
    (addition / 'a.py').write_text(FIX, encoding='utf-8')
    (addition / 'new_test.py').write_text('def test_sum():\n    assert 1 + 2 == 3\n', encoding='utf-8')
    rc, out = rv(addition, 'scope', '--round', 'R1')
    check('fixed-file addition passes scope ' + str(unrelated), rc == 0, out)
    rv(addition, 'resolve', '--id', 'r1', '--fixed')
    if unrelated:
        (addition / 'unrelated.py').write_text('U = 1\n', encoding='utf-8')
    rc, out = rv(addition, 'finish', '--round', 'R1')
    check('finish accepts only checked fixed additions ' + str(unrelated),
          (rc == 5 and 'STALE' in out) if unrelated else (rc == 0 and 'REVIEW-PASS' in out), out)

# A later checked batch for the same path supersedes its earlier checked hash.
shared_batch = fixing_repo('same-path-batches',
                          finding('loop stops early', 'for i in range(len(items) - 1):'),
                          finding('caller uses incomplete example', 'return parse([1, 2, 3])', line=9))
for fid, body in (('r1', FIX), ('r2', FIX.replace('parse([1, 2, 3])', 'parse([1, 2, 3, 4])'))):
    rv(shared_batch, 'ticket', '--round', 'R1', '--id', fid, '--allow', 'a.py', '--file', '-',
       stdin='TICKET ' + fid + '\n')
    (shared_batch / 'a.py').write_text(body, encoding='utf-8')
    rv(shared_batch, 'scope', '--round', 'R1')
    rv(shared_batch, 'resolve', '--id', fid, '--fixed')
archived = side(shared_batch)['rounds'][0].get('accepted_fix_batches') or []
check('earlier scope evidence is archived independently of current batch',
      len(archived) == 1 and archived[0].get('allow') == {'r1': ['a.py']}
      and archived[0].get('modified') == ['a.py']
      and archived[0].get('checked_hashes', {}).get('a.py') != dc_review._hash(shared_batch, 'a.py'))
rc, out = rv(shared_batch, 'finish', '--round', 'R1')
check('latest validated hash wins for a shared fixed path', rc == 0 and 'REVIEW-PASS' in out, out)

# Archived evidence cannot be rewritten after it is accepted by the latest scope.
archive_guard = fixing_repo('archive-guard',
                           finding('loop stops early', 'for i in range(len(items) - 1):'),
                           finding('constant value is wrong', 'X = 1', file='b.py', line=1))
for fid, filename, body in (('r1', 'a.py', FIX), ('r2', 'b.py', 'X = 2\n')):
    rv(archive_guard, 'ticket', '--round', 'R1', '--id', fid, '--allow', filename, '--file', '-',
       stdin='TICKET ' + fid + '\n')
    (archive_guard / filename).write_text(body, encoding='utf-8')
    rv(archive_guard, 'scope', '--round', 'R1')
    rv(archive_guard, 'resolve', '--id', fid, '--fixed')
archive_path = archive_guard / '.agent' / 'drainclamp-project.json'
archive_data = json.loads(archive_path.read_text(encoding='utf-8'))
archive_batches = archive_data['review']['rounds'][0].get('accepted_fix_batches') or []
if archive_batches:
    archive_batches[0]['checked_hashes']['a.py'] = 'forged archived hash'
    archive_path.write_text(json.dumps(archive_data), encoding='utf-8')
    rc, out = rv(archive_guard, 'finish', '--round', 'R1')
    archive_refused = rc == 5 and 'STALE' in out
else:
    archive_refused = False
    out = 'no archived evidence'
check('finish refuses archived evidence changed after scope', archive_refused, out)

# r45: a batch re-check needs a registered refuter/recheck run
nr = make_repo("no-recheck")
rv(nr, "config", "--mode", "milestone")
green(nr)
rv(nr, "packet", "--milestone", "m1")
rv(nr, "run", "--round", "R1", "--role", "critic-a", "--model", "sonnet")
rv(nr, "ingest", "--round", "R1", "--role", "critic-a", "--file", "-",
   stdin=finding("loop stops one item early", "for i in range(len(items) - 1):"))
rv(nr, "adjudicate", "--round", "R1", "--set", "r1=open", "--note", "fixture")
rv(nr, "decide", "--set", "r1=fix")
check("no-recheck fixture finding is fixing", [f["status"] for f in side(nr)["findings"]] == ["fixing"],
      side(nr)["findings"])
rc, out = rv(nr, "resolve", "--round", "R1", "--file", "-",
             stdin=json.dumps({"id": "r1", "verdict": "RESOLVED", "note": "fixture"}))
check("a batch resolve with no registered re-check run is refused",
      rc != 0 and "no registered re-check run" in out
      and [f["status"] for f in side(nr)["findings"]] == ["fixing"], out)


# -- an unreviewed file is never a pass --------------------------------------------------------
def put(root, rel, text):
    (root / rel).write_text(text, encoding="utf-8", newline="\n")


def commit(root, note="work"):
    git(root, "add", "-A", "--", ".", ":(exclude).agent")
    git(root, "commit", "-q", "-m", note)


def sha(root):
    return dc_review._git(root, "rev-parse", "HEAD").strip()


def fresh_repo(name):
    """a.py, b.py and c.py committed on main."""
    root = make_repo(name)
    put(root, "c.py", "C = 1\n")
    commit(root, "start")
    git(root, "branch", "-M", "main")
    rv(root, "config", "--mode", "milestone")
    return root


def review(root, *args, mid="m1"):
    green(root)
    code, out = rv(root, "packet", "--milestone", mid, *args)
    if code:
        return code, out
    rid = side(root)["rounds"][-1]["id"]
    rv(root, "run", "--round", rid, "--role", "critic-a", "--model", "sonnet")
    rv(root, "ingest", "--round", rid, "--role", "critic-a", "--file", "-", stdin="NO FINDINGS\n")
    code, done = rv(root, "finish", "--round", rid)
    return code, out + done


def state(root, mid="m1"):
    code, out = rv(root, "check", "--milestone", mid)
    return code, out


def listed(root, key="unreviewed"):
    out = rv(root, "check", "--milestone", "m1", "--json")[1]
    try:
        return json.loads(out).get(key)
    except ValueError:
        return out


def held(name, root, *files):
    code, out = rv(root, "check", "--milestone", "m1", "--json")
    try:
        got = json.loads(out)
    except ValueError:
        got = {}
    check(name, code == 6 and got.get("verdict") == "NOT-RUN" and got.get("unreviewed") == sorted(files),
          f"{got.get('verdict')} {got.get('detail')} {got.get('unreviewed')}")


def passed(name, root):
    code, out = state(root)
    check(name, code == 0 and "REVIEW-PASS" in out, out)


# a committed edit dropped by --only
u = fresh_repo("u-committed")
base = sha(u)
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
commit(u)
code, out = review(u, "--base", base, "--only", "a.py")
check("finish with a dropped file is not a pass", code == 6 and "REVIEW-PASS" not in out, out)
check("the packet line counts what --only left out", "--only left out 1" in out, out)
held("check names the committed file --only dropped", u, "c.py")
check("the stored verdict agrees with check", side(u)["rounds"][-1]["verdict"] == "NOT-RUN", side(u)["rounds"][-1])
check("check prints the pasteable line", "UNREVIEWED: SHOWING 1/1: c.py" in state(u)[1], state(u)[1])
check("status prints it too", "UNREVIEWED: SHOWING 1/1: c.py" in rv(u, "status", "--milestone", "m1")[1])
review(u, "--base", base, "--only", "c.py")
passed("a later --only round on it passes", u)

# the same with uncommitted edits, then a later edit to a file no round had
u = fresh_repo("u-open")
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
review(u, "--only", "a.py")
held("an uncommitted edit --only dropped is named", u, "c.py")
review(u, "--only", "c.py")
passed("a later round on the uncommitted edit passes", u)
put(u, "b.py", "X = 2\n")
held("an edit after the rounds to a file none had is named", u, "b.py")

# a narrowed edit that is put back stops being required
u = fresh_repo("u-reverted")
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
review(u, "--only", "a.py")
put(u, "c.py", "C = 1\n")
passed("a dropped edit that was reverted no longer blocks", u)

# deleted and renamed
for label, git_args, gone in (("delete", ("rm", "-q", "c.py"), "c.py"), ("rename", ("mv", "c.py", "d.py"), "d.py")):
    u = fresh_repo("u-" + label)
    base = sha(u)
    put(u, "a.py", A_PY + "# one\n")
    git(u, *git_args)
    commit(u)
    review(u, "--base", base, "--only", "a.py")
    held(label + ": named while unreviewed", u, gone)
    review(u, "--base", base, "--only", gone)
    passed(label + ": cleared by a round that holds it", u)

# not counted files are said, never named as unreviewed
u = fresh_repo("u-cache")
put(u, "a.py", A_PY + "# one\n")
(u / "__pycache__").mkdir()
(u / "__pycache__" / "a.cpython-312.pyc").write_bytes(b"cache")
review(u, "--only", "a.py")
passed("caches and .agent never block", u)
out = state(u)[1]
check("the not-counted line names them", "NOT COUNTED (cache or .agent): SHOWING " in out
      and "__pycache__/a.cpython-312.pyc" in out, out)
check("--json has not_counted", "__pycache__/a.cpython-312.pyc" in (listed(u, "not_counted") or []), listed(u, "not_counted"))

# skip
u = fresh_repo("u-skip")
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
green(u)
rv(u, "skip", "--milestone", "m1", "--reason", "docs only")
code, out = state(u)
check("a plain skip is REVIEW-SKIPPED", code == 0 and "REVIEW-SKIPPED" in out, out)
skipped = side(u)["rounds"][-1]
check("skip saves base_sha and changed", skipped.get("base_sha") and skipped.get("changed"), skipped)
review(u, "--only", "a.py")
code, out = state(u)
check("a skip then a small round stays REVIEW-SKIPPED", code == 0 and "REVIEW-SKIPPED" in out and "R1" in out, out)

# another milestone's rounds
u = fresh_repo("u-other-review")
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
review(u, mid="m2")
review(u, "--only", "a.py")
passed("another milestone's review of the same content covers", u)
put(u, "c.py", "C = 3\n")
review(u, "--only", "a.py")
held("an edit after the other milestone's review is not covered", u, "c.py")
u = fresh_repo("u-other-skip")
put(u, "a.py", A_PY + "# one\n")
put(u, "c.py", "C = 2\n")
rv(u, "skip", "--milestone", "m2", "--reason", "docs only")
review(u, "--only", "a.py")
held("another milestone's skip does not cover", u, "c.py")

# unknown base, unknown change set
u = fresh_repo("u-gone")
put(u, "a.py", A_PY + "# one\n")
review(u)
path = u / ".agent" / "drainclamp-project.json"
data = json.loads(path.read_text(encoding="utf-8"))
data["review"]["rounds"][0]["base_sha"] = "1" * 40
path.write_text(json.dumps(data), encoding="utf-8")
code, out = state(u)
check("a pinned base git cannot read is STALE", code == 5 and "STALE" in out and "R1" in out, out)
u = fresh_repo("u-nothing")
code, out = review(u, "--only", "a.py")
code, out = state(u)
check("nothing changed and no --base is NOT-RUN", code == 6 and "--base" in out, out)

# a repository with no commit yet
u = make_repo("u-unborn")
git(u, "branch", "-M", "trunk")  # the seed's commit must not stand as an unrelated main
git(u, "checkout", "-q", "--orphan", "new")
git(u, "add", "b.py")
rv(u, "config", "--mode", "milestone")
review(u, "--only", "a.py")
empty = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
check("an unborn HEAD pins the empty tree", side(u)["rounds"][0].get("base_sha") == empty, side(u)["rounds"][0])
commit(u)
held("the first commit cannot hide a dropped file", u, "b.py")

# branches: what main brought in, and what merging into main must not forget
u = fresh_repo("u-merge-in")
base = sha(u)
git(u, "checkout", "-q", "-b", "feat")
put(u, "a.py", A_PY + "# one\n")
commit(u)
git(u, "checkout", "-q", "main")
put(u, "b.py", "X = 2\n")
commit(u, "main work")
git(u, "checkout", "-q", "feat")
git(u, "merge", "-q", "--no-edit", "main")
review(u, "--base", base, "--only", "a.py")
passed("a file a merge from main brought in unchanged is not named", u)

u = fresh_repo("u-conflict")
git(u, "checkout", "-q", "-b", "feat")
put(u, "a.py", A_PY + "# one\n")
put(u, "b.py", "X = 2\n")
commit(u)
git(u, "checkout", "-q", "main")
put(u, "b.py", "X = 3\n")
commit(u, "main work")
git(u, "checkout", "-q", "feat")
try:
    git(u, "merge", "-q", "--no-edit", "main")
except Exception:
    put(u, "b.py", "X = 4\n")
    commit(u, "resolve")
review(u, "--only", "a.py")
held("a conflict resolved differently is named", u, "b.py")

for label, how in (("ff", "--ff-only"), ("merge commit", "--no-ff")):
    for with_base in (False, True):
        tag = f"{label}{' --base' if with_base else ''}"
        u = fresh_repo("u-merged-" + tag.replace(" ", ""))
        base = sha(u)
        git(u, "checkout", "-q", "-b", "feat")
        put(u, "a.py", A_PY + "# one\n")
        put(u, "c.py", "C = 2\n")
        commit(u)
        review(u, *(["--base", base] if with_base else []), "--only", "a.py")
        held(tag + ": on the branch the dropped file is named", u, "c.py")
        git(u, "checkout", "-q", "main")
        git(u, "merge", "-q", how, "--no-edit", "feat")
        held(tag + ": still named after merging into main", u, "c.py")

# a plain packet (no --only, no --base) on a branch does not hold the committed file either
u = fresh_repo("u-plain")
git(u, "checkout", "-q", "-b", "feat")
put(u, "c.py", "C = 2\n")
commit(u)
put(u, "a.py", A_PY + "# one\n")
review(u)
held("plain packet: the committed file is named on the branch", u, "c.py")
commit(u)
git(u, "checkout", "-q", "main")
git(u, "merge", "-q", "--ff-only", "feat")
held("plain packet: still named after merging into main", u, "c.py")

u = fresh_repo("u-no-main")
git(u, "branch", "-M", "trunk")
put(u, "a.py", A_PY + "# one\n")
review(u, "--only", "a.py")
put(u, "c.py", "C = 2\n")
commit(u)
held("no main branch: the pinned base finds a later commit", u, "c.py")

u = fresh_repo("u-on-main")
put(u, "a.py", A_PY + "# one\n")
review(u, "--only", "a.py")
put(u, "c.py", "C = 2\n")
commit(u)
held("on main itself the pinned base finds a later commit", u, "c.py")

u = fresh_repo("u-unrelated")
git(u, "checkout", "-q", "--orphan", "lone")
commit(u, "lone")
put(u, "a.py", A_PY + "# one\n")
review(u)
code, out = state(u)
check("no merge base with main is NOT-RUN with the reason", code == 6 and "merge base" in out, out)


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
