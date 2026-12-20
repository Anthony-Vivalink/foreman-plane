"""Step 2b tests: concurrency gate (grey) + fail_alert event contract.

Covers, without network / real agents / changes to the installed package:

* ``config.resolve_concurrency`` — defaults, ``agents.json`` and the
  optional ``settings.json``, illegal values falling back to 1;
* ``Dispatcher._concurrency_check`` / ``_concurrency_lock_dir`` —
  lock file content, release on normal **and exceptional** exit, stale
  locks (dead pid / timeout / corrupt), additive event fields, the
  ``CONCURRENCY_GATE_ENFORCED`` switch;
* ``Dispatcher._fail_alert`` — one ``fail_alert`` right after a red
  ``done``, 24h dedup on ``task_id + acceptance_reason`` read back from
  the ledger, pass never alerting, append-only queue file, no external
  delivery;
* backward compatibility: a legacy card still produces the exact old
  event sequence and receipt behaviour.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import (  # noqa: E402
    DEFAULT_CONCURRENCY_LIMIT,
    describe,
    load_config,
    load_settings,
    resolve_concurrency,
)
from foreman_plane.ledger import iso, utcnow  # noqa: E402
from foreman_plane.runner import (  # noqa: E402
    CONCURRENCY_GATE_ENFORCED,
    CONCURRENCY_LOCK_STALE_S,
    FAIL_ALERT_ENFORCED,
    FAIL_ALERT_QUEUE_FILE,
    FAIL_ALERT_WINDOW_S,
    Dispatcher,
    RunResult,
)

TASK = "T-20261218-51"
LEGACY_CARD = f"【id】{TASK}\n请实现并产出报告。\n"


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
class StubRunner:
    """Fake execution body — no network, no real agent.

    R5-FIX: the body works in the **isolation area** of the attempt, so
    an artefact it produces is written into ``workdir`` (the attempt
    directory) and not into the working directory of the dispatcher.
    """

    def __init__(
        self,
        exit_code: int = 0,
        raises: bool = False,
        artefact: str | None = None,
        artefact_name: str = "out.md",
    ) -> None:
        self.agent = "stub"
        self.exit_code = exit_code
        self.raises = raises
        self.artefact = artefact
        self.artefact_name = artefact_name
        self.calls: list[str] = []

    def run(self, task, workdir=None, timeout_s=None, agent=None, task_id=None):
        self.calls.append(task)
        if self.raises:
            raise RuntimeError("execution body exploded")
        if self.artefact is not None and workdir:
            path = Path(workdir) / self.artefact_name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.artefact, encoding="utf-8")
        return RunResult(exit_code=self.exit_code, stdout="ok", stderr="", duration_s=0.01)


class LockProbeRunner(StubRunner):
    """Remembers the lock files that existed while the body was running."""

    def __init__(self, lock_dir: Path, **kwargs) -> None:
        super().__init__(**kwargs)
        self.lock_dir = lock_dir
        self.snapshot: list[str] | None = None
        self.payload: dict | None = None

    def run(self, task, workdir=None, timeout_s=None, agent=None, task_id=None):
        self.snapshot = sorted(path.name for path in self.lock_dir.glob("*.lock"))
        if self.snapshot:
            self.payload = json.loads(
                (self.lock_dir / self.snapshot[0]).read_text(encoding="utf-8")
            )
        return super().run(task, workdir, timeout_s, agent, task_id)


class Step2bTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"stub": {"command": ""}}}), encoding="utf-8"
        )
        self.lock_dir = self.home / "locks" / "concurrency"

    def config(self):
        return load_config({"FOREMAN_HOME": str(self.home)})

    def dispatcher(self, runner=None) -> Dispatcher:
        return Dispatcher(self.config(), runner=runner or StubRunner())

    def seed_lock(
        self,
        name: str = "seed.lock",
        *,
        pid=None,
        agent: str = "stub",
        task_id: str = "T-20261218-01",
        ts=None,
        raw=None,
    ) -> Path:
        """Write a lock file as a *different* dispatch would have."""
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        path = self.lock_dir / name
        if raw is not None:
            path.write_text(raw, encoding="utf-8")
        else:
            path.write_text(
                json.dumps(
                    {
                        "pid": os.getpid() if pid is None else pid,
                        "task_id": task_id,
                        "agent": agent,
                        "ts": ts or iso(utcnow()),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        return path

    def locks(self) -> list[Path]:
        return sorted(self.lock_dir.glob("*.lock")) if self.lock_dir.is_dir() else []

    def dispatch_event(self, dispatcher: Dispatcher) -> dict:
        events = [e for e in dispatcher.ledger.events() if e["event"] == "dispatch"]
        self.assertEqual(len(events), 1)
        return events[0]

    def kinds(self, dispatcher: Dispatcher) -> list[str]:
        return [e["event"] for e in dispatcher.ledger.events()]


# ----------------------------------------------------------------------
# 1. concurrency configuration
# ----------------------------------------------------------------------
class Step2bConfigTests(Step2bTestCase):
    def test_no_settings_defaults_to_one(self) -> None:
        self.assertEqual(
            resolve_concurrency({}),
            {"max_global": DEFAULT_CONCURRENCY_LIMIT, "max_per_agent": DEFAULT_CONCURRENCY_LIMIT},
        )
        self.assertEqual(self.config().concurrency, {"max_global": 1, "max_per_agent": 1})

    def test_concurrency_from_agents_json_settings(self) -> None:
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"stub": {"command": ""}},
                        "concurrency": {"max_global": 3, "max_per_agent": 2}}),
            encoding="utf-8",
        )
        self.assertEqual(self.config().concurrency, {"max_global": 3, "max_per_agent": 2})

    def test_concurrency_from_settings_json(self) -> None:
        (self.home / "settings.json").write_text(
            json.dumps({"concurrency": {"max_global": 4}}), encoding="utf-8"
        )
        self.assertEqual(self.config().concurrency, {"max_global": 4, "max_per_agent": 1})
        self.assertEqual(load_settings(self.home)["concurrency"], {"max_global": 4})

    def test_partial_block_defaults_the_missing_key(self) -> None:
        self.assertEqual(
            resolve_concurrency({"concurrency": {"max_global": 7}}),
            {"max_global": 7, "max_per_agent": 1},
        )

    def test_illegal_values_all_fall_back_to_one(self) -> None:
        for value in (None, 0, -3, True, False, "abc", "", 1.5, [], {}, "0", "-2"):
            with self.subTest(value=value):
                self.assertEqual(
                    resolve_concurrency(
                        {"concurrency": {"max_global": value, "max_per_agent": value}}
                    ),
                    {"max_global": 1, "max_per_agent": 1},
                )

    def test_wrong_block_type_defaults_to_one(self) -> None:
        for block in (None, 3, "three", [1, 2], True):
            with self.subTest(block=block):
                self.assertEqual(
                    resolve_concurrency({"concurrency": block}),
                    {"max_global": 1, "max_per_agent": 1},
                )

    def test_numeric_string_is_a_legal_limit(self) -> None:
        self.assertEqual(
            resolve_concurrency({"concurrency": {"max_global": "4", "max_per_agent": 2.0}}),
            {"max_global": 4, "max_per_agent": 2},
        )

    def test_describe_exposes_concurrency(self) -> None:
        self.assertEqual(describe(self.config())["concurrency"], {"max_global": 1, "max_per_agent": 1})

    def test_settings_json_does_not_disturb_existing_lease_setting(self) -> None:
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {}, "lease_s": 42}), encoding="utf-8"
        )
        (self.home / "settings.json").write_text(
            json.dumps({"concurrency": {"max_per_agent": 3}}), encoding="utf-8"
        )
        config = self.config()
        self.assertEqual(config.lease_s, 42)
        self.assertEqual(config.concurrency, {"max_global": 1, "max_per_agent": 3})


# ----------------------------------------------------------------------
# 2. concurrency locks and grey mode
# ----------------------------------------------------------------------
class Step2bConcurrencyLockTests(Step2bTestCase):
    def test_lock_is_acquired_during_run_and_released_after_dispatch(self) -> None:
        runner = LockProbeRunner(self.lock_dir)
        receipt = self.dispatcher(runner).dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(len(runner.snapshot or []), 1)
        payload = runner.payload or {}
        self.assertEqual(payload.get("pid"), os.getpid())
        self.assertEqual(payload.get("task_id"), TASK)
        self.assertEqual(payload.get("agent"), "stub")
        self.assertIn("ts", payload)
        self.assertEqual(self.locks(), [], "a dispatched task must not hold the slot forever")

    def test_lock_is_released_on_exception(self) -> None:
        dispatcher = self.dispatcher(StubRunner(raises=True))
        with self.assertRaises(RuntimeError):
            dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertEqual(self.locks(), [], "try/finally must release the lock on the exception path")
        self.assertNotIn("done", self.kinds(dispatcher))

    def test_grey_mode_records_additive_fields_only(self) -> None:
        dispatcher = self.dispatcher()
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_active"], 0)
        self.assertEqual(event["concurrency_active_agent"], 0)
        self.assertEqual(event["concurrency_limit"], {"max_global": 1, "max_per_agent": 1})
        self.assertEqual(event["concurrency_limit_global"], 1)
        self.assertEqual(event["concurrency_limit_agent"], 1)
        self.assertEqual(event["concurrency_observed"]["active_global"], 0)
        self.assertEqual(event["concurrency_observed"]["stale_locks"], 0)
        self.assertFalse(event["concurrency_over_limit"])
        self.assertIsNone(event["concurrency_limit_reason"])
        self.assertEqual(event["concurrency_admission"], "record_only")
        self.assertFalse(event["concurrency_gate_enforced"])
        self.assertTrue(event["concurrency_lock_acquired"])
        self.assertEqual(event["concurrency_notes"], [])
        self.assertEqual(event["concurrency_stale_locks"], [])
        self.assertEqual(receipt["notes"], [])

    def test_grey_mode_never_blocks_when_over_limit(self) -> None:
        self.seed_lock()
        dispatcher = self.dispatcher()
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        self.assertFalse(receipt["blocked"])
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_active"], 1)
        self.assertTrue(event["concurrency_over_limit"])
        self.assertIn("max_global", event["concurrency_limit_reason"])
        self.assertTrue(any("recorded, not blocked" in note for note in event["concurrency_notes"]))
        self.assertTrue(any("recorded, not blocked" in note for note in receipt["notes"]))
        self.assertNotIn("blocked", self.kinds(dispatcher))
        # one live lock (the seed) plus no leftover of our own
        self.assertEqual(self.locks(), [self.lock_dir / "seed.lock"])

    def test_per_agent_limit_is_observed_independently(self) -> None:
        config = self.config()
        config.concurrency = {"max_global": 5, "max_per_agent": 1}
        self.seed_lock(agent="stub")
        dispatcher = Dispatcher(config, runner=StubRunner())
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_active"], 1)
        self.assertEqual(event["concurrency_active_agent"], 1)
        self.assertEqual(event["concurrency_limit_reason"], "max_per_agent")

    def test_lock_of_another_agent_does_not_consume_the_agent_slot(self) -> None:
        config = self.config()
        config.concurrency = {"max_global": 5, "max_per_agent": 1}
        self.seed_lock(agent="other")
        dispatcher = Dispatcher(config, runner=StubRunner())
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_active"], 1)
        self.assertEqual(event["concurrency_active_agent"], 0)
        self.assertIsNone(event["concurrency_limit_reason"])

    def test_two_live_locks_are_counted_in_concurrency_observed(self) -> None:
        config = self.config()
        config.concurrency = {"max_global": 3, "max_per_agent": 2}
        self.seed_lock("a.lock", agent="stub")
        self.seed_lock("b.lock", agent="other")
        dispatcher = Dispatcher(config, runner=StubRunner())
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_active"], 2)
        self.assertEqual(event["concurrency_active_agent"], 1)
        self.assertEqual(event["concurrency_observed"]["active_global"], 2)
        self.assertEqual(event["concurrency_observed"]["active_agent"], 1)
        self.assertEqual(len(event["concurrency_observed"]["active_lock_files"]), 2)
        self.assertFalse(event["concurrency_over_limit"])


class Step2bStaleLockTests(Step2bTestCase):
    def test_stale_lock_by_dead_pid_is_removed_and_reported(self) -> None:
        path = self.seed_lock("dead.lock", pid=99999999)
        dispatcher = self.dispatcher()
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_observed"]["stale_locks"], 1)
        self.assertEqual(event["concurrency_stale_locks"][0]["reason"], "pid_gone")
        self.assertEqual(event["concurrency_stale_locks"][0]["lock"], "dead.lock")
        self.assertEqual(event["concurrency_active"], 0)
        self.assertFalse(path.exists())
        self.assertEqual(self.locks(), [])
        self.assertTrue(any("stale concurrency lock" in note for note in event["concurrency_notes"]))

    def test_stale_lock_by_timeout_is_removed_and_reported(self) -> None:
        old = iso(utcnow() - timedelta(seconds=CONCURRENCY_LOCK_STALE_S + 60))
        self.seed_lock("old.lock", ts=old)
        dispatcher = self.dispatcher()
        dispatcher.dispatch(LEGACY_CARD, agent="stub")
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_stale_locks"][0]["reason"], "lock_timeout")
        self.assertEqual(event["concurrency_observed"]["stale_locks"], 1)
        self.assertEqual(self.locks(), [])

    def test_corrupt_lock_is_reported_as_stale(self) -> None:
        self.seed_lock("broken.lock", raw="this is not json")
        dispatcher = self.dispatcher()
        dispatcher.dispatch(LEGACY_CARD, agent="stub")
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_stale_locks"][0]["reason"], "lock_unreadable")
        self.assertFalse((self.lock_dir / "broken.lock").exists())

    def test_lock_without_a_timestamp_is_stale_even_with_a_live_pid(self) -> None:
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        (self.lock_dir / "no-ts.lock").write_text(
            json.dumps({"pid": os.getpid(), "task_id": "X", "agent": "stub"}), encoding="utf-8"
        )
        dispatcher = self.dispatcher()
        dispatcher.dispatch(LEGACY_CARD, agent="stub")
        event = self.dispatch_event(dispatcher)
        self.assertEqual(event["concurrency_stale_locks"][0]["reason"], "lock_timeout")

    def test_pid_alive_helper_never_signals_a_real_process(self) -> None:
        self.assertTrue(Dispatcher._pid_alive(os.getpid()))
        self.assertFalse(Dispatcher._pid_alive(0))
        self.assertFalse(Dispatcher._pid_alive("not-a-pid"))
        self.assertFalse(Dispatcher._pid_alive(None))


class Step2bEnforcedConcurrencyTests(Step2bTestCase):
    def test_gray_switches_default_off(self) -> None:
        self.assertFalse(CONCURRENCY_GATE_ENFORCED)
        self.assertFalse(FAIL_ALERT_ENFORCED)

    def test_enforced_switch_blocks_with_concurrency_limit(self) -> None:
        self.seed_lock()
        dispatcher = self.dispatcher()
        with patch("foreman_plane.runner.CONCURRENCY_GATE_ENFORCED", True):
            receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertFalse(receipt["ok"])
        self.assertTrue(receipt["blocked"])
        self.assertEqual(receipt["reason"], "concurrency_limit")
        events = dispatcher.ledger.events()
        blocked = [e for e in events if e["event"] == "blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["reason"], "concurrency_limit")
        self.assertEqual(blocked[0]["concurrency_active"], 1)
        self.assertEqual(blocked[0]["concurrency_limit"], {"max_global": 1, "max_per_agent": 1})
        self.assertEqual(blocked[0]["concurrency_observed"]["active_global"], 1)
        self.assertTrue(blocked[0]["concurrency_gate_enforced"])
        self.assertFalse([e for e in events if e["event"] in ("attempt", "dispatch", "running")])
        # no lock of our own was acquired on a refused dispatch
        self.assertEqual(self.locks(), [self.lock_dir / "seed.lock"])

    def test_enforced_switch_allows_a_free_slot(self) -> None:
        dispatcher = self.dispatcher()
        with patch("foreman_plane.runner.CONCURRENCY_GATE_ENFORCED", True):
            receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(self.dispatch_event(dispatcher)["concurrency_admission"], "enforced")
        self.assertEqual(self.locks(), [])


# ----------------------------------------------------------------------
# 3. fail_alert event contract + 24h dedup
# ----------------------------------------------------------------------
class Step2bFailAlertTests(Step2bTestCase):
    def fail_dispatch(self, dispatcher: Dispatcher, card: str = LEGACY_CARD, **kwargs) -> dict:
        return dispatcher.dispatch(card, agent="stub", **kwargs)

    def alerts(self, dispatcher: Dispatcher) -> list[dict]:
        return [e for e in dispatcher.ledger.events() if e["event"] == "fail_alert"]

    def queue_lines(self) -> list[dict]:
        path = self.home / FAIL_ALERT_QUEUE_FILE
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_fail_verdict_emits_fail_alert_right_after_done(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        receipt = self.fail_dispatch(dispatcher)
        self.assertEqual(receipt["verdict"], "fail")
        kinds = self.kinds(dispatcher)
        self.assertEqual(kinds[-2:], ["done", "fail_alert"])
        alert = self.alerts(dispatcher)[0]
        self.assertEqual(alert["task_id"], TASK)
        self.assertEqual(alert["verdict"], "fail")
        # M4（ROI-2）：告警必须带失败原因 —— 验收没给分类时用 verdict 回落，
        # 且旧的分类仍单独留在 acceptance_reason_category（dedup_key 不变）。
        self.assertEqual(alert["acceptance_reason"], "verdict_fail")
        self.assertIsNone(alert["acceptance_reason_category"])
        self.assertEqual(alert["agent"], "stub")
        self.assertIn("ts", alert)
        self.assertIn("alert_ts", alert)
        self.assertEqual(alert["dedup_key"], f"{TASK}|")
        self.assertEqual(alert["window_s"], FAIL_ALERT_WINDOW_S)
        self.assertFalse(alert["fail_alert_enforced"])
        self.assertIn("attempt_id", alert)

    def test_fail_alert_queue_is_append_only_and_machine_readable(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        self.fail_dispatch(dispatcher)
        lines = self.queue_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["task_id"], TASK)
        self.assertEqual(lines[0]["verdict"], "fail")
        self.assertEqual(lines[0]["agent"], "stub")
        self.assertIn("ts", lines[0])
        self.assertEqual(lines[0]["dedup_key"], f"{TASK}|")

    def test_acceptance_red_emits_alert_with_the_reason(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=0))
        card = f"【id】{TASK}\n【验收】missing.md::contains=结论\n干活。\n"
        receipt = self.fail_dispatch(dispatcher, card)
        self.assertFalse(receipt["acceptance_ok"])
        alert = self.alerts(dispatcher)[0]
        self.assertEqual(alert["verdict"], "fail")
        self.assertEqual(alert["acceptance_reason"], "artifact_missing")
        self.assertEqual(alert["dedup_key"], f"{TASK}|artifact_missing")
        self.assertEqual(self.kinds(dispatcher)[-2:], ["done", "fail_alert"])

    def test_pass_never_alerts(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=0))
        receipt = self.fail_dispatch(dispatcher)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["verdict"], "pass")
        self.assertEqual(self.alerts(dispatcher), [])
        self.assertEqual(self.queue_lines(), [])

    def test_pass_with_an_accepted_artefact_never_alerts(self) -> None:
        # R5-FIX: the body writes the artefact into the isolation area
        dispatcher = self.dispatcher(StubRunner(exit_code=0, artefact="结论 ok\n"))
        card = f"【id】{TASK}\n【验收】out.md::contains=结论\n干活。\n"
        receipt = self.fail_dispatch(dispatcher, card, workdir=str(self.home))
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["acceptance_ok"])
        self.assertEqual(self.alerts(dispatcher), [])

    def test_24h_dedup_same_key_emits_once(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        self.fail_dispatch(dispatcher)
        self.fail_dispatch(dispatcher, force=True)
        self.assertEqual(len(self.alerts(dispatcher)), 1)
        self.assertEqual(len(self.queue_lines()), 1)
        self.assertEqual(self.kinds(dispatcher).count("done"), 2)

    def test_different_acceptance_reason_is_a_new_alert(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=0, artefact="x\n"))
        first = self.fail_dispatch(
            dispatcher, f"【id】{TASK}\n【验收】missing.md\n干活。\n"
        )
        second = self.fail_dispatch(
            dispatcher,
            f"【id】{TASK}\n【验收】out.md::min_bytes=999\n干活。\n",
            force=True,
            workdir=str(self.home),
        )
        self.assertEqual(first["acceptance_reason"], "artifact_missing")
        self.assertEqual(second["acceptance_reason"], "acceptance_criterion_failed")
        alerts = self.alerts(dispatcher)
        self.assertEqual(len(alerts), 2)
        self.assertEqual(
            {a["dedup_key"] for a in alerts},
            {f"{TASK}|artifact_missing", f"{TASK}|acceptance_criterion_failed"},
        )
        self.assertEqual(len(self.queue_lines()), 2)

    def test_different_task_id_is_a_new_alert(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        self.fail_dispatch(dispatcher)
        other = "【id】T-20261218-52\n干活。\n"
        self.fail_dispatch(dispatcher, other)
        self.assertEqual(len(self.alerts(dispatcher)), 2)

    def test_history_from_the_ledger_dedups_without_a_queue_file(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        dispatcher.ledger.append(
            "fail_alert",
            TASK,
            ts=iso(utcnow()),
            dedup_key=f"{TASK}|",
            verdict="fail",
            acceptance_reason=None,
            agent="stub",
        )
        self.fail_dispatch(dispatcher)
        self.assertEqual(len(self.alerts(dispatcher)), 1)
        self.assertEqual(self.queue_lines(), [], "a deduped alert must not be appended")

    def test_alert_older_than_24h_is_emitted_again(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        dispatcher.ledger.append(
            "fail_alert",
            TASK,
            ts=iso(utcnow() - timedelta(hours=25)),
            dedup_key=f"{TASK}|",
            verdict="fail",
            acceptance_reason=None,
            agent="stub",
        )
        self.fail_dispatch(dispatcher)
        self.assertEqual(len(self.alerts(dispatcher)), 2)
        self.assertEqual(len(self.queue_lines()), 1)

    def test_exactly_23h_old_alert_is_still_deduped(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        dispatcher.ledger.append(
            "fail_alert",
            TASK,
            ts=iso(utcnow() - timedelta(hours=23)),
            dedup_key=f"{TASK}|",
            verdict="fail",
            acceptance_reason=None,
            agent="stub",
        )
        self.fail_dispatch(dispatcher)
        self.assertEqual(len(self.alerts(dispatcher)), 1)

    def test_legacy_alert_without_dedup_key_is_derived_from_its_fields(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        dispatcher.ledger.append(
            "fail_alert", TASK, ts=iso(utcnow()), verdict="fail", acceptance_reason=None
        )
        self.fail_dispatch(dispatcher)
        self.assertEqual(len(self.alerts(dispatcher)), 1)

    def test_dedup_key_is_task_id_plus_acceptance_reason(self) -> None:
        self.assertEqual(Dispatcher._fail_alert_dedup_key(TASK, "artifact_missing"), f"{TASK}|artifact_missing")
        self.assertEqual(Dispatcher._fail_alert_dedup_key(None, None), "|")

    def test_enforced_switch_is_pure_record_only(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        with patch("foreman_plane.runner.FAIL_ALERT_ENFORCED", True), patch(
            "foreman_plane.runner.subprocess.run"
        ) as run, patch("foreman_plane.runner.os.system") as system:
            self.fail_dispatch(dispatcher)
        run.assert_not_called()
        system.assert_not_called()
        self.assertTrue(self.alerts(dispatcher)[0]["fail_alert_enforced"])
        self.assertEqual(len(self.queue_lines()), 1)


# ----------------------------------------------------------------------
# 4. backward compatibility
# ----------------------------------------------------------------------
class Step2bBackwardCompatTests(Step2bTestCase):
    def test_legacy_event_sequence_is_unchanged(self) -> None:
        dispatcher = self.dispatcher()
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(self.kinds(dispatcher), ["attempt", "dispatch", "running", "done"])

    def test_legacy_receipt_shape_is_unchanged(self) -> None:
        receipt = self.dispatcher().dispatch(LEGACY_CARD, agent="stub")
        for key in ("ok", "blocked", "dispatched", "task_id", "verdict", "acceptance_ok",
                    "attempt_id", "epoch", "attempt_dir", "notes"):
            self.assertIn(key, receipt)
        self.assertEqual(receipt["verdict"], "pass")
        self.assertFalse(receipt["blocked"])
        self.assertEqual(receipt["notes"], [])
        self.assertNotIn("snapshot_dir", receipt)
        self.assertNotIn("rollback_script", receipt)

    def test_blocked_gate_still_writes_only_blocked(self) -> None:
        dispatcher = self.dispatcher()
        card = f"【id】{TASK}\n【depends_on】T-20990101-99\n干活。"
        receipt = dispatcher.dispatch(card, agent="stub")
        self.assertEqual(receipt["reason"], "dependency_unknown")
        self.assertEqual(self.kinds(dispatcher), ["blocked"])
        self.assertEqual(self.locks(), [], "a gate refusal must not acquire a concurrency lock")

    def test_ledger_fold_ignores_fail_alert_kind(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=3))
        dispatcher.dispatch(LEGACY_CARD, agent="stub")
        state = dispatcher.ledger.state_of(TASK)
        assert state is not None
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["verdict"], "fail")
        self.assertEqual(state["last_event"], "fail_alert")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
