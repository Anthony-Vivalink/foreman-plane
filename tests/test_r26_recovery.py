"""R24 §5: replay on another plane, never by borrowing an old decision."""

import json
import os
from pathlib import Path
from unittest.mock import patch

from test_r18_no_false_pass import OTHER_TASK, TASK, _Body, _Case

from foreman_plane.accepted import fold_source_proof
from foreman_plane.ledger import Ledger, LedgerRepairError, utcnow


class RecoveryTests(_Case):
    def setUp(self):
        super().setUp()
        d = self.dispatcher()
        self.pending = d._pending_closure_path(TASK)
        self.authority = d._authority_path(TASK)
        self.journal = d._commit_journal_path(TASK)
        self.child = self.tree / 'item.md'

    def interrupt(self, event='accepted_version', *, tree=False):
        d = self.dispatcher(_Body(inside=(('item.md', 'NEW\n'),)))
        append = d.ledger.append

        def fail(name, *args, **kwargs):
            if name == event:
                raise OSError('crash before ' + name)
            return append(name, *args, **kwargs)

        with patch.object(d.ledger, 'append', side_effect=fail):
            r = d.dispatch(self.card(writable=[self.tree] if tree else None),
                           agent='writer', workdir=str(self.home))
        self.assertTrue(r['terminal_deferred'], r)
        self.assertFalse(r['ok'])
        self.assertTrue(self.journal.exists())
        self.assertTrue(self.authority.exists())
        self.assertFalse(self.events('done'))
        return json.loads(self.pending.read_bytes())

    def replay(self):
        d = self.dispatcher()
        self.assertIsNot(d.ledger, self.ledger)
        return d._replay_pending_closures(TASK)

    def terminal(self, r, verdict='pass', commit=None):
        return Ledger(self.config.ledger_path).append(
            'done', TASK, attempt_id=r['attempt_id'], epoch=r['epoch'],
            verdict=verdict, acceptance_ok=verdict == 'pass',
            commit_id=commit or r['commit_id'])

    def assert_untouched(self):
        self.assertTrue(self.pending.exists())
        self.assertTrue(self.journal.exists())
        self.assertFalse(self.events('accepted_version'))
        self.assertFalse(self.events('final_proven'))
        self.assertFalse(self.events('superseded'))

    def test_same_commit_old_receipt_cannot_discharge_new_pending(self):
        r = self.interrupt()
        old = self.terminal(r, 'fail')
        with patch('foreman_plane.ledger.os.fsync', side_effect=OSError('lost sync')):
            with self.assertRaises(LedgerRepairError):
                self.terminal(r)
        self.assertFalse(self.replay())
        self.assert_untouched()
        view = Ledger(self.config.ledger_path).decision_snapshot()
        self.assertFalse(view.is_dependency_satisfied(TASK))
        self.assertFalse(view.write_is_proven(TASK, 'done', r['attempt_id'], 1,
                                              r['commit_id'], old['op_id']))
        self.terminal(r)
        self.assertTrue(self.replay())
        self.assertFalse(self.pending.exists() or self.journal.exists())
        self.assertEqual(len(self.events('accepted_version')), 1)
        self.assertEqual(len(self.events('done')), 3)
        self.assertTrue(self.dispatcher().ledger.is_dependency_satisfied(TASK))

    def test_single_candidate_even_with_op_id_is_not_the_winner(self):
        r = self.interrupt()
        other = self.terminal(r, 'fail', 'different')
        self.assertFalse(self.dispatcher().ledger.write_is_proven(
            TASK, 'done', r['attempt_id'], 1, r['commit_id'], other['op_id']))
        self.assertFalse(self.replay())
        self.assert_untouched()
        self.authority.write_bytes(b'\xff')
        self.assertFalse(self.replay())
        self.assert_untouched()
        self.assertEqual(self.authority.read_bytes(), b'\xff')
        self.assertEqual(self.events('done'), [other])

    def test_matching_commit_but_different_original_verdict_is_not_already(self):
        r = self.interrupt()
        self.terminal(r, 'fail')
        self.assertFalse(self.replay())
        self.assert_untouched()
        self.assertEqual(self.dispatcher().ledger.state_of(TASK)['verdict'], 'fail')

    def test_unreadable_third_view_before_any_registration_or_loss(self):
        r = self.interrupt()
        real = Path.read_bytes
        reads = []

        def fail(path):
            if path == Path(self.config.ledger_path):
                reads.append(path)
                if len(reads) == 3:
                    raise OSError('third read')
            return real(path)

        with patch.object(Path, 'read_bytes', fail):
            self.assertFalse(self.replay())
        self.assertGreaterEqual(len(reads), 3)
        self.assert_untouched()
        d = self.dispatcher()
        self.assertEqual(d.ledger.state_of(TASK)['status'], 'running')
        self.assertFalse(d._lease_is_lost(TASK, 1))
        self.assertFalse(d._commit_admission(TASK, r['attempt_id'], 1, utcnow())[0])
        self.assertTrue(self.replay())
        self.assertEqual(len(self.events('done')), 1)

    def test_missing_authority_and_bad_plan_never_recreated(self):
        self.interrupt()
        old = self.authority.read_bytes()
        self.authority.unlink()
        self.assertFalse(self.replay())
        self.assert_untouched()
        self.assertFalse(self.authority.exists())
        self.authority.write_bytes(old)
        data = json.loads(self.journal.read_bytes())
        data['ops'][0]['dst'] = str(self.aux)
        self.journal.write_text(json.dumps(data))
        self.assertFalse(self.replay())
        self.assert_untouched()
        self.assertEqual(self.authority.read_bytes(), old)
        body = _Body()
        self.assertEqual(self.dispatch(body)['reason'], 'closure_pending')
        self.assertFalse(body.ran)

    def test_journal_without_pending_requires_original_evidence(self):
        self.interrupt()
        self.pending.unlink()
        raw = self.journal.read_bytes()
        data = json.loads(raw)
        for bad in ({}, {'raw_verdict': 'fail', 'acceptance_ok': False}):
            data['meta']['evidence'] = bad
            self.journal.write_text(json.dumps(data))
            self.assertFalse(self.replay())
            self.assertTrue(self.journal.exists())
            self.assertFalse(self.events('done') or self.events('accepted_version'))
        self.journal.write_bytes(raw)
        self.assertTrue(self.replay())
        self.assertFalse(self.journal.exists())
        self.assertEqual(len(self.events('done')), 1)
        self.assertEqual(len(self.events('accepted_version')), 1)

    def test_pending_only_live_bytes_checked_even_after_done(self):
        r = self.interrupt()
        self.journal.unlink()
        self.terminal(r)
        self.report.write_text('OTHER')
        self.assertFalse(self.replay())
        self.assertTrue(self.pending.exists())
        self.assertFalse(self.events('accepted_version'))
        self.report.write_text('GOOD\n')
        self.assertTrue(self.replay())
        self.assertEqual(len(self.events('done')), 1)
        self.assertFalse(self.pending.exists())

    def test_same_commit_label_on_an_unrelated_registration_blocks_replay(self):
        r = self.interrupt()
        self.ledger.append('accepted_version', TASK, attempt_id=r['attempt_id'], epoch=1,
                           commit_id=r['commit_id'], final=str(self.report), kind='file',
                           rel='', sha256='0' * 64, exists=True, generation={'finals': {}})
        self.assertFalse(self.replay())
        self.assertEqual(len(self.events('accepted_version')), 1)
        self.assertFalse(self.events('done') or self.events('final_proven'))
        self.assertTrue(self.pending.exists() and self.journal.exists())
        self.assertFalse(self.dispatcher().ledger.is_dependency_satisfied(TASK))

    def test_unverified_terminal_append_keeps_both_inputs_until_real_retry(self):
        r = self.interrupt('done')
        plane = self.dispatcher()
        append = plane.ledger.append

        def fail(name, *args, **kwargs):
            if name == 'done':
                with patch('foreman_plane.ledger.os.fsync', side_effect=OSError('sync fail')):
                    return append(name, *args, **kwargs)
            return append(name, *args, **kwargs)

        with patch.object(plane.ledger, 'append', side_effect=fail):
            self.assertFalse(plane._replay_pending_closures(TASK))
        self.assertEqual(len(self.events('done')), 1)
        self.assertFalse(self.replay())
        self.assertFalse(self.dispatcher().ledger.is_dependency_satisfied(TASK))
        self.assertTrue(self.pending.exists() and self.journal.exists())
        self.terminal(r)
        self.assertTrue(self.replay())
        self.assertEqual(len(self.events('accepted_version')), 1)
        self.assertEqual(len(self.events('done')), 2)
        self.assertFalse(self.pending.exists() or self.journal.exists())

    def test_newer_winner_must_match_authority_and_live_manifest(self):
        r = self.interrupt()
        saved = self.pending.read_bytes()
        self.assertTrue(self.replay())
        current = self.dispatch(_Body(content='GOOD new\n'))
        self.assertTrue(current['ok'])
        self.assertGreater(current['epoch'], r['epoch'])
        newest = self.authority.read_bytes()
        self.pending.write_bytes(saved)  # stale record reappears after a crash
        self.authority.write_text(json.dumps({**json.loads(newest), 'commit_id': 'other'}))
        self.assertFalse(self.replay())
        self.assertTrue(self.pending.exists())
        self.authority.write_bytes(newest)
        self.report.write_text('BAD')
        self.assertFalse(self.replay())
        self.assertTrue(self.pending.exists())
        self.report.write_text('GOOD new\n')
        self.assertTrue(self.replay())
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.authority.read_bytes(), newest)
        self.assertEqual(len(self.events('done')), 2)
        self.assertEqual(len(self.events('accepted_version')), 2)

    def test_directory_sync_failure_restores_pending_and_retry_is_idempotent(self):
        self.interrupt('done')
        raw = self.pending.read_bytes()
        sync = os.fsync
        injected = []

        def fail(fd):
            if not injected and os.path.samefile(fd, self.pending.parent) and not self.pending.exists():
                injected.append(True)
                raise OSError('directory fsync')
            sync(fd)

        with patch('os.fsync', side_effect=fail):
            self.assertFalse(self.replay())
        self.assertTrue(injected)
        self.assertEqual(self.pending.read_bytes(), raw)
        self.assertTrue(self.replay())
        self.assertEqual(len(self.events('done')), 1)
        self.assertEqual(len(self.events('accepted_version')), 1)
        self.assertFalse(self.pending.exists() or self.journal.exists())

    def test_seed_rewrite_does_not_clear_a_replacement_mark_during_replay(self):
        self.mark_unproven(self.child, OTHER_TASK)
        r = self.interrupt(tree=True)
        frozen = r['manifest'][str(self.tree)]['closure']['rewrite_marks']
        self.assertEqual(frozen, {'item.md': 1})
        self.mark_unproven(self.child, OTHER_TASK)
        self.assertFalse(self.replay())
        self.assert_untouched()
        _, marks = fold_source_proof(self.dispatcher().ledger.events())
        self.assertEqual(marks[str(self.child)]['mark_seq'], 2)

    def test_real_seed_mark_cleared_only_by_its_own_switched_item(self):
        self.mark_unproven(self.child, OTHER_TASK)
        self.interrupt(tree=True)
        self.assertTrue(self.replay())
        self.assertEqual([e['final'] for e in self.events('final_proven')], [str(self.child)])
        _, marks = fold_source_proof(self.dispatcher().ledger.events())
        self.assertFalse(marks)
        self.assertTrue(self.dispatcher().ledger.is_dependency_satisfied(TASK))

    def test_late_untouched_child_not_cleared_by_parent_publication(self):
        self.assertTrue(self.dispatch(_Body(inside=(('item.md', 'KNOWN'),)), [self.tree])['ok'])
        body = _Body(inside=(('sibling.md', 'SECOND'),))
        body.on_run = lambda: self.mark_unproven(self.child, OTHER_TASK)
        result = self.dispatch(body, [self.tree])
        self.assertFalse(result['ok'])
        self.assertEqual(self.child.read_text(), 'KNOWN')
        _, marks = fold_source_proof(self.dispatcher().ledger.events())
        self.assertIn(str(self.child), marks)
        self.assertFalse(self.events('final_proven'))
        self.assertFalse(self.dispatcher().ledger.is_dependency_satisfied(TASK))
