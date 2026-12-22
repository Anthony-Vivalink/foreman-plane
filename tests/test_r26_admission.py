"""R26: one holder, proven lease and terminal ownership across dispatchers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from unittest import mock

from test_r6_lease_authority import _Body
from test_r25_authorized_direct_directories import _Case, _DirectTreeBody, TASK

from foreman_plane.ledger import Ledger, iso, utcnow
from foreman_plane.runner import Dispatcher


class AdmissionTests(_Case):
    def fresh(self, body=None):
        return Dispatcher(self.config, runner=body or _Body(), ledger=Ledger(self.config.ledger_path))

    def staged_card(self):
        return f"【id】{TASK}\n【验收】{self.report}::contains=artefact\n"

    def run_card(self, dispatcher, *, force=False):
        return dispatcher.dispatch(self.staged_card(), agent="writer", workdir=self.home, force=force)

    def start(self, epoch):
        fields = dict(attempt_id=f"{TASK}-a{epoch:02}", epoch=epoch,
                      lease_expires_at=iso(utcnow() + timedelta(seconds=900)))
        for kind in ("attempt", "dispatch", "running"):
            self.ledger.append(kind, TASK, **fields)
        return fields

    def admit(self, epoch):
        return self.fresh()._commit_admission(TASK, f"{TASK}-a{epoch:02}", epoch, utcnow())[0]

    def assert_winner(self, epoch):
        view = self.fresh().ledger.decision_snapshot()
        state = view.state_of(TASK)
        self.assertEqual((state["status"], state["epoch"], state["verdict"]), ("done", epoch, "pass"))
        self.assertTrue(view.is_dependency_satisfied(TASK))
        self.assertEqual([r["epoch"] for r in self.events("done")].count(epoch), 1)
        self.assertFalse(self.admit(epoch), "a terminal owner cannot publish twice")

    def test_refusal_releases_task_and_two_real_redispatches_have_one_winner(self):
        # R24 §5.2: direct directory with one untouched, unproven child.
        (self.source / "other.py").write_bytes(b"OLD\n")
        _, first = self.dispatch(_DirectTreeBody(self.report, self.source, self.venv))
        self.assertEqual(first["commit_reason"], "unproven_baseline")
        self.assertFalse(first["ok"])
        fresh = self.fresh()
        state = fresh.ledger.decision_snapshot().state_of(TASK)
        self.assertEqual((state["status"], state["reason"]), ("refused", "unproven_baseline"))
        self.assertFalse(fresh.ledger.is_already_dispatched(TASK))
        self.assertFalse(fresh.ledger.is_dependency_satisfied(TASK))
        self.assertEqual(len(self.events("refused")), 1)
        self.assertEqual(self.events("done"), [])
        self.assertTrue(fresh._lease_loss_path(TASK, 1).exists())
        self.assertFalse(self.admit(1))
        self.assertFalse(fresh.heartbeat(TASK)["ok"])

        # Both requests pass the unlocked duplicate test before either can
        # register. Each plane uses its own Ledger and actually dispatches.
        barrier = Barrier(2, timeout=10)

        def compete(_):
            body = _Body()
            plane = self.fresh(body)
            gate = plane.gate

            def after_gate(*args, **kwargs):
                decision = gate(*args, **kwargs)
                barrier.wait()
                return decision

            def during_run(_):
                self.assertFalse(self.admit(1))
                self.assertTrue(self.admit(2))

            body.on_run = during_run
            with mock.patch.object(plane, "gate", side_effect=after_gate):
                return self.run_card(plane), body.calls

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(compete, range(2)))
        self.assertEqual(sum(calls for _, calls in results), 1)
        self.assertEqual([r["epoch"] for r, _ in results if r["ok"]], [2])
        self.assertEqual([r["reason"] for r, _ in results if not r["ok"]], ["duplicate_task"])
        self.assertEqual([r["epoch"] for r in self.events("dispatch")], [1, 2])
        self.assert_winner(2)

    def test_second_snapshot_rejects_bad_deadline_without_split_state_read(self):
        fields = self.start(1)
        self.assertTrue(self.admit(1))
        plane = self.fresh()
        original = plane.ledger.decision_snapshot
        calls = []

        def interleave():
            calls.append(1)
            if len(calls) == 2:
                self.ledger.append("heartbeat", TASK, **dict(fields, lease_expires_at="bad"))
            return original()

        with mock.patch.object(plane.ledger, "decision_snapshot", side_effect=interleave), \
                mock.patch.object(plane.ledger, "state_of", side_effect=AssertionError("split read")):
            self.assertEqual(plane._commit_admission(TASK, fields["attempt_id"], 1, utcnow()),
                             (False, "lease_invalid"))
        self.assertEqual(len(calls), 2)
        self.assertFalse(self.admit(1))
        self.assertFalse(self.fresh().heartbeat(TASK)["ok"])
        self.assertEqual(len(self.events("heartbeat")), 1)
        self.start(2)
        self.assertFalse(self.admit(1))
        self.assertTrue(self.admit(2))

    def test_time_spent_reading_the_second_view_counts(self):
        fields = self.start(1)
        plane = self.fresh()
        real_view = plane.ledger.decision_snapshot
        now = utcnow()
        clock = [now]
        snapshots = []

        def read():
            view = real_view()
            snapshots.append(view)
            if len(snapshots) == 2:
                clock[0] = now + timedelta(seconds=901)
            return view

        with mock.patch.object(plane.ledger, "decision_snapshot", side_effect=read), \
                mock.patch("foreman_plane.runner.utcnow", side_effect=lambda: clock[0]):
            self.assertEqual(plane._commit_admission(TASK, fields["attempt_id"], 1, now),
                             (False, "lease_expired"))
        self.assertEqual(len(snapshots), 2)
        self.assertFalse(self.admit(1), "proven loss is irreversible even if the clock goes back")

    def test_unreadable_loss_marker_blocks_without_forging_a_permanent_loss(self):
        fields = self.start(1)
        plane = self.fresh()
        path = plane._lease_loss_path(TASK, 1)
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b'\xff')
        self.assertEqual(plane._commit_admission(TASK, fields['attempt_id'], 1, utcnow()),
                         (False, 'unknown_state'))
        self.assertEqual(path.read_bytes(), b'\xff')
        self.assertFalse(self.fresh()._renew_lease(TASK, fields['attempt_id'], 1))
        self.assertFalse(self.events('superseded'))
        path.unlink()
        self.assertTrue(self.admit(1))

    def test_bad_owner_cannot_revoke_real_owner_or_a_future_generation(self):
        self.start(1)
        self.assertFalse(self.fresh()._commit_admission(TASK, "wrong", 1, utcnow())[0])
        self.assertFalse(self.admit(2))
        self.assertTrue(self.admit(1))
        self.start(2)
        self.assertFalse(self.admit(1))
        self.assertTrue(self.admit(2))

    def test_terminal_does_not_allow_reopening_by_same_generation(self):
        result = self.run_card(self.fresh())
        self.assertTrue(result["ok"], result)
        self.ledger.append("running", TASK, epoch=1, attempt_id=result["attempt_id"], lease_s=900)
        self.assert_winner(1)
        self.assertFalse(self.fresh().heartbeat(TASK)["ok"])
        self.assertEqual(self.run_card(self.fresh())["reason"], "duplicate_task")
        self.assertTrue(self.run_card(self.fresh(), force=True)["ok"])
        self.assert_winner(2)
        self.assertFalse(self.admit(1))

    def test_force_takeover_finishes_before_original_body_returns(self):
        # Disjoint outputs let the second plane really run before the old
        # receipt arrives. The loser must not publish even its own stage.
        loser, winner = _Body(), _Body()
        old_output = self.production / "loser.txt"
        results = []

        def check_ownership(_):
            self.assertFalse(self.admit(1))
            self.assertTrue(self.admit(2))

        def takeover(_):
            self.assertTrue(self.admit(1))
            results.append(self.run_card(self.fresh(winner), force=True))

        winner.on_run, loser.on_run = check_ownership, takeover
        original = self.fresh(loser).dispatch(
            f"【id】{TASK}\n【验收】{old_output}::contains=artefact\n",
            agent="writer", workdir=self.home,
        )
        self.assertEqual((loser.calls, winner.calls), (1, 1))
        self.assertTrue(results[0]["ok"])
        self.assertFalse(original["ok"])
        self.assertTrue(original["superseded"])
        self.assertFalse(old_output.exists())
        self.assertEqual([r["epoch"] for r in self.events("superseded")], [1])
        self.assertEqual([r["epoch"] for r in self.events("done")], [2])
        self.assert_winner(2)

    def test_a_winner_at_the_last_check_cannot_be_overwritten(self):
        plane = self.fresh()
        register = plane._close_accepted_version

        def compete(*args, **kwargs):
            result = register(*args, **kwargs)
            self.ledger.append("done", TASK, epoch=1, attempt_id=f"{TASK}-a01",
                               verdict="fail", acceptance_ok=False, commit_id="other")
            return result

        with mock.patch.object(plane, "_close_accepted_version", side_effect=compete):
            receipt = self.run_card(plane)
        self.assertFalse(receipt["ok"])
        self.assertTrue(receipt["superseded"])
        self.assertEqual([r["commit_id"] for r in self.events("done")], ["other"])
        self.assertEqual(self.fresh().ledger.state_of(TASK)["verdict"], "fail")
        self.assertFalse(self.fresh().ledger.is_dependency_satisfied(TASK))
        self.assertFalse(self.admit(1))
        self.assertTrue(self.run_card(self.fresh(), force=True)["ok"])
        self.assert_winner(2)

    def deferred_publication(self):
        plane = self.fresh()
        register = plane._close_accepted_version
        read = plane.ledger.read_view
        fail = []

        def arm(*args, **kwargs):
            result = register(*args, **kwargs)
            fail.append(True)
            return result

        def unavailable(*args, **kwargs):
            if fail and fail.pop():
                raise OSError("terminal view unavailable")
            return read(*args, **kwargs)

        with mock.patch.object(plane, "_close_accepted_version", side_effect=arm), \
                mock.patch.object(plane.ledger, "read_view", side_effect=unavailable):
            receipt = self.run_card(plane)
        self.assertTrue(receipt["terminal_deferred"])
        self.assertFalse(receipt["ok"])
        self.assertFalse(receipt["superseded"])
        self.assertIsNone(receipt["verdict"])
        self.assertTrue(plane._pending_closure_path(TASK).exists())
        self.assertTrue(plane._commit_journal_path(TASK).exists())
        self.assertFalse(self.admit(1))
        self.assertFalse(plane._lease_is_lost(TASK, 1))
        return plane

    def test_third_read_unknown_fences_writer_then_two_real_replays_close_once(self):
        plane = self.deferred_publication()
        original = Path.read_bytes
        reads = []

        def fail_third(path):
            if path == Path(self.config.ledger_path):
                reads.append(path)
                if len(reads) == 3:
                    raise OSError("third read unavailable")
            return original(path)

        with mock.patch.object(Path, "read_bytes", fail_third):
            self.assertFalse(self.fresh()._replay_pending_closures(TASK))
        self.assertGreaterEqual(len(reads), 3)
        self.assertTrue(plane._pending_closure_path(TASK).exists())
        self.assertEqual(self.events("done") + self.events("superseded"), [])
        self.assertEqual(self.fresh().ledger.state_of(TASK)["status"], "running")
        self.assertFalse(self.admit(1))
        self.assertFalse(plane._lease_is_lost(TASK, 1))
        barrier = Barrier(2, timeout=10)

        def replay(_):
            other = self.fresh()
            barrier.wait()
            return other._replay_pending_closures(TASK)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(replay, range(2))), [True, True])
        self.assert_winner(1)
        self.assertFalse(plane._pending_closure_path(TASK).exists())
        self.assertTrue(self.run_card(self.fresh(), force=True)["ok"])
        self.assert_winner(2)
        self.assertFalse(self.admit(1))

    def test_committed_journal_alone_fences_old_but_not_proven_successor(self):
        plane = self.deferred_publication()
        pending = plane._pending_closure_path(TASK)
        original = pending.read_bytes()
        pending.unlink()
        self.assertFalse(self.admit(1))
        self.assertFalse(plane._lease_is_lost(TASK, 1))
        self.start(2)
        self.assertTrue(self.admit(2))
        pending.write_bytes(b"[]")
        self.assertFalse(self.admit(2))
        self.assertFalse(plane._lease_is_lost(TASK, 2))
        pending.write_bytes(original)
        self.assertTrue(self.admit(2))
        self.assertFalse(self.admit(1))
