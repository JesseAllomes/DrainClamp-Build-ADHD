"""Gate 6 checks for dc_review.py: an edit after the packet or the scope check is STALE."""
import home_guard  # noqa: F401  first: a throwaway home, never the real one
import json
import os
import sys
import tempfile

os.environ.setdefault("DRAINCLAMP_HOME", tempfile.mkdtemp(prefix="dcreg-"))  # never the real registry
os.environ["DRAINCLAMP_NO_CODEX"] = "1"  # only t_review.py has the Codex checks
from review_fixtures import (  # noqa: E402
    A_PY, check, clean_round, fails, git, green, make_repo, rv, set_roadmap, side)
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


print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
