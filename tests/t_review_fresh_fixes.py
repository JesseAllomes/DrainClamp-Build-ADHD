"""Gate 6 checks for dc_review.py: only bytes a scope check accepted can finish a round with fixes."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, FIX, check, commit, fails, finding, fixing_repo, fresh_repo, git, green, held, listed, make_repo, on_branch,
    passed, put, review, rv, sha, side, state)
import dc_review  # noqa: E402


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


# r303/r309, r305: a fix never stamps a file its round's packet did not hold
def fixed_round(root, *args, mid='m1'):
    """A round on a.py whose checked fix also writes c.py; returns what finish printed."""
    def step(*cmd, stdin=None):
        """A set-up step that exits wrong fails by name, or later checks pass on nothing."""
        code, out = rv(root, *cmd, stdin=stdin)
        if code:
            check(f'fixed_round {root.name} {mid}: {cmd[0]} exits 0', False, out)

    green(root)
    step('packet', '--milestone', mid, *args)
    rid = side(root)['rounds'][-1]['id']
    for role in ('critic-a', 'refuter'):
        step('run', '--round', rid, '--role', role, '--model', 'sonnet')
    step('ingest', '--round', rid, '--role', 'critic-a', '--file', '-',
         stdin=finding('loop stops one item early', 'for i in range(len(items) - 1):'))
    fid = side(root)['findings'][-1]['id']
    step('adjudicate', '--round', rid, '--set', fid + '=open', '--note', 'fixture')
    step('decide', '--set', fid + '=fix')
    step('ticket', '--round', rid, '--id', fid, '--allow', 'a.py;c.py', '--file', '-',
         stdin='TICKET ' + fid + '\n')
    (root / 'a.py').write_text(FIX, encoding='utf-8')
    put(root, 'c.py', 'C = 9\n')
    step('scope', '--round', rid)
    step('resolve', '--id', fid, '--fixed')
    out = rv(root, 'finish', '--round', rid)[1]  # may exit non-zero while others are open
    if not fix_round(root, mid).get('finished'):
        check(f'fixed_round {root.name} {mid}: the round is recorded as finished', False, out)
    return out


def fix_round(root, mid):
    """The last round when it is `mid`'s, else empty: a refused packet leaves an older one last."""
    last = (side(root)['rounds'] or [{}])[-1]
    return last if last.get('milestone') == mid else {}


def changed(name, c=True):
    root = fresh_repo(name)
    put(root, 'a.py', A_PY + '# one\n')
    if c:
        put(root, 'c.py', 'C = 2\n')
    return root


STILL = 'STILL TO REVIEW'
u = changed('fix-left-out', c=False)
out = fixed_round(u, '--only', 'a.py;c.py')
check('the fixture left c.py out', side(u)['rounds'][0]['left_out'] == ['c.py'], side(u)['rounds'][0])
check('r303: a fix does not stamp a left-out file', 'REVIEW-PASS' not in out
      and 'c.py' not in side(u)['rounds'][0]['stamp'], out)
check('finish names the left-out file as still to be reviewed', STILL in out and 'c.py' in out.split(STILL)[-1], out)
held('check holds the left-out file a fix wrote', u, 'c.py')
review(u, '--only', 'c.py')
passed('a later round that holds the left-out file lifts it', u)

u = changed('fix-narrowed')
out = fixed_round(u, '--only', 'a.py')
check('a fix does not stamp a narrowed file', 'REVIEW-PASS' not in out and STILL in out
      and 'c.py' not in side(u)['rounds'][0]['stamp'], out)
held('check holds the narrowed file a fix wrote', u, 'c.py')
review(u, '--only', 'c.py')
passed('a later round that holds the narrowed file lifts it', u)

u = changed('fix-narrowed-other')
fixed_round(u, '--only', 'a.py', mid='m2')
other = fix_round(u, 'm2')
check("r305: the other milestone's fix finished, wrote c.py and did not stamp it",
      bool(other.get('finished')) and 'a.py' in other.get('stamp', {}) and 'c.py' not in other['stamp']
      and (u / 'c.py').read_text(encoding='utf-8') == 'C = 9\n', other)
review(u, '--only', 'a.py')
held("r305: another milestone's fix on a narrowed file does not cover it", u, 'c.py')


# records saved before this rule hold the stamp already
def old_stamp(root, at=0):
    path = root / '.agent' / 'drainclamp-project.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    data['review']['rounds'][at]['stamp'].update(dc_review._stamps(root, ['c.py']))
    path.write_text(json.dumps(data), encoding='utf-8')


u = changed('old-narrowed')
review(u, '--only', 'a.py')
old_stamp(u)
held('an old stamp on a narrowed file is not a review', u, 'c.py')
u = changed('old-left-out', c=False)
review(u, '--only', 'a.py;c.py')
put(u, 'c.py', 'C = 9\n')
old_stamp(u)
held('an old stamp on a left-out file is not a review', u, 'c.py')
u = changed('old-other')
review(u, '--only', 'a.py', mid='m2')
old_stamp(u)
review(u, '--only', 'a.py')
held("another milestone's old stamp on a narrowed file does not cover it", u, 'c.py')

# a fix stamp over a real earlier one must not hide that the file moved
for mid in ('m1', 'm2'):
    u = changed('old-moved-' + mid)
    review(u)
    put(u, 'c.py', 'C = 3\n')
    review(u, '--only', 'a.py', mid=mid)
    old_stamp(u, 1)
    code, out = state(u)
    check('an old fix stamp does not hide an edit, round of ' + mid,
          code == 5 and 'STALE' in out and 'c.py' in out, out)

# without --base, a committed file is "unchanged" only against HEAD
u = on_branch('fix-committed')
put(u, 'c.py', 'C = 2\n')
commit(u)
out = fixed_round(u, '--only', 'a.py')
last = side(u)['rounds'][0]
check('a fix does not stamp a committed file the round narrowed away',
      'c.py' not in last['stamp'] and 'REVIEW-PASS' not in out,
      (last['narrowed'], last['narrowed_unchanged'], out))
held('check holds the committed file a fix wrote', u, 'c.py')

# committed since the old stamp: the later round must still show it from the merge base
u = on_branch('old-committed')
put(u, 'c.py', 'C = 2\n')
review(u, '--only', 'a.py')
old_stamp(u)
commit(u)
review(u, '--only', 'c.py')
seen = (u / '.agent' / 'review' / side(u)['rounds'][-1]['id'] / 'packet.md').read_text(encoding='utf-8')
check('the later packet shows the committed edit', '| C = 2' in seen, seen)
passed('a later round lifts an old stamp on committed work', u)

# narrowed with no change since the base: the fix's stamp stands
u = fresh_repo('fix-unchanged')
base = sha(u)
put(u, 'a.py', A_PY + '# one\n')
put(u, 'c.py', 'C = 2\n')
commit(u)
put(u, 'c.py', 'C = 1\n')
out = fixed_round(u, '--base', base, '--only', 'a.py')
check('a narrowed file unchanged since the base keeps the fix stamp',
      side(u)['rounds'][0]['narrowed_unchanged'] == ['c.py'] and 'c.py' in side(u)['rounds'][0]['stamp']
      and STILL not in out and 'REVIEW-PASS' in out, out)


# in main, another milestone's round counts only from where this one's diff would have started
def merged(name, with_base):
    """c.py committed on a branch, dropped by m1's one round, then merged; returns (root, base, tip)."""
    root = fresh_repo(name)
    base = sha(root)
    git(root, 'checkout', '-q', '-b', 'feat')
    put(root, 'a.py', A_PY + '# one\n')
    put(root, 'c.py', 'C = 2\n')
    commit(root)
    review(root, *(['--base', base] if with_base else []), '--only', 'a.py')
    git(root, 'checkout', '-q', 'main')
    git(root, 'merge', '-q', '--ff-only', 'feat')
    put(root, 'c.py', 'C = 3\n')
    return root, base, sha(root)


for label, with_base in (('no-base', False), ('base', True)):
    u, base, tip = merged('main-head-' + label, with_base)
    review(u, '--only', 'c.py', mid='m2')
    held("r302: another milestone's HEAD-only round does not count in main, m1 " + label, u, 'c.py')
    u, base, tip = merged('main-pin-' + label, with_base)
    review(u, '--base', tip, '--only', 'c.py', mid='m2')
    held("r302: nor does one with --base at this milestone's pin, m1 " + label, u, 'c.py')
u, base, tip = merged('main-early', True)
review(u, '--base', base, '--only', 'c.py', mid='m2')
passed('a --base where this diff started counts in main', u)

# "unchanged since this round's base" says nothing of what an earlier round was not shown
for mid in ('m1', 'm2'):
    u = fresh_repo('later-base-' + mid)
    base = sha(u)
    put(u, 'a.py', A_PY + '# one\n')
    put(u, 'c.py', 'C = 2\n')
    commit(u)
    review(u, '--base', base, '--only', 'a.py')
    put(u, 'a.py', A_PY + '# two\n')
    out = fixed_round(u, '--base', sha(u), '--only', 'a.py', mid=mid)
    if mid == 'm1':  # m2 has no rounds of its own on main, so c.py is not in its change set at all
        check('the fixture narrowed c.py away unchanged',
              side(u)['rounds'][-1]['narrowed_unchanged'] == ['c.py'], side(u)['rounds'][-1])
    name = 'a later base does not let a fix stamp cover an earlier gap, round of ' + mid
    if mid == 'm1':
        held(name, u, 'c.py')
    else:  # a.py is unreviewed for m1 too: m2's base is after m1's pin
        other = fix_round(u, 'm2')
        check(name, bool(other.get('finished')) and 'c.py' in other.get('stamp', {})
              and 'c.py' in listed(u), (other, listed(u)))
    if mid == 'm1':
        check('finish names it as still to be reviewed', STILL in out and 'c.py' in out.split(STILL)[-1], out)
        review(u, '--base', base, '--only', 'c.py')
        passed('a later round from the earlier base lifts it', u)

# a later finished round that shows a left-out file clears it from what the milestone is owed
u = fresh_repo('owed-cleared')
base = sha(u)
put(u, 'a.py', A_PY + '# one\n')
put(u, 'c.py', 'C = 2\n')
commit(u)
review(u, '--base', base, '--only', 'a.py')
review(u, '--base', base, '--only', 'c.py')
put(u, 'a.py', A_PY + '# two\n')
out = fixed_round(u, '--base', sha(u), '--only', 'a.py')
last = fix_round(u, 'm1')
check("a fix stamp counts once an earlier gap was shown",
      last.get('narrowed_unchanged') == ['c.py'] and 'c.py' in last.get('stamp', {})
      and STILL not in out, (last, out))

# a file new since the first review, stamped by an old record while unshown
u = changed('old-new', c=False)
review(u, '--only', 'a.py')
put(u, 'd.py', 'D = 1\n')
review(u, '--only', 'a.py')
data = json.loads((u / '.agent' / 'drainclamp-project.json').read_text(encoding='utf-8'))
data['review']['rounds'][-1]['stamp'].update(dc_review._stamps(u, ['d.py']))
(u / '.agent' / 'drainclamp-project.json').write_text(json.dumps(data), encoding='utf-8')
held('an old stamp on a new unshown file is not a review', u, 'd.py')


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
