"""M4 tests: ROI-2 (the failure reason reaches the alert chain) and ROI-3
(the three convergence items — switch configuration, the attempt
directory, the switch audit event).

Everything here runs **offline**: a stub execution body, a temporary foreman
home and no network / no real agent.  The shell wrapper test only runs the
real ``run_cli_agent.sh`` far enough to see the fail-fast path, it never
starts a real CLI agent.

Covered:

* ``config.resolve_enforced`` — missing / illegal values mean *not
  configured*, the module constant stays the fallback and the home
  ``settings.json`` can flip a switch;
* ``Dispatcher._enforced`` — configuration wins over the module constant,
  and with no configuration every switch is ``False`` (完全等价于现状);
* ``Dispatcher._audit_gate_switch`` — a flip writes exactly one
  ``gate_switch_changed`` event, an unchanged plane writes none;
* ``Dispatcher._fail_alert`` — the alert carries ``stderr_tail`` /
  ``failure_reason`` / ``exit_code`` and a never-empty
  ``acceptance_reason``; a body that failed on stdout still explains
  itself;
* ``Dispatcher._attempt_dir`` — the attempt directory always lives under
  the foreman home, never under the workdir;
* ``run_cli_agent.sh`` — a ``FOREMAN_WORKDIR`` that is not a directory
  fails fast (exit 66) instead of silently falling back.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.acceptance import AcceptanceResult  # noqa: E402
from foreman_plane.config import (  # noqa: E402
    ENFORCED_KEYS,
    describe,
    load_config,
    resolve_enforced,
)
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.runner import (  # noqa: E402
    ENFORCED_SWITCH_NAMES,
    FAIL_ALERT_STDERR_MAX_CHARS,
    GATE_SWITCH_EVENT,
    Dispatcher,
    RunResult,
)

WRAPPER = Path(
    os.environ.get("FOREMAN_TASKS_ROOT") or (Path.home() / "foreman-tasks")
) / "agents" / "run_cli_agent.sh"

TASK = "T-20261220-917"
LEGACY_CARD = f"【id】{TASK}\n请实现并产出报告。\n"


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
class StubRunner:
    """Fake execution body — no network, no real agent."""

    def __init__(self, exit_code: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.agent = "stub"
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[str] = []

    def run(self, task, workdir=None, timeout_s=None, agent=None, task_id=None):
        self.calls.append(task)
        return RunResult(
            exit_code=self.exit_code,
            stdout=self.stdout,
            stderr=self.stderr,
            duration_s=0.01,
        )


class M4TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"stub": {"command": ""}}}), encoding="utf-8"
        )

    def settings(self, payload: dict) -> None:
        (self.home / "settings.json").write_text(json.dumps(payload), encoding="utf-8")

    def config(self):
        return load_config({"FOREMAN_HOME": str(self.home)})

    def dispatcher(self, runner=None) -> Dispatcher:
        return Dispatcher(self.config(), runner=runner or StubRunner())

    def events(self, dispatcher: Dispatcher, name: str) -> list[dict]:
        return [e for e in dispatcher.ledger.events() if e["event"] == name]


# ----------------------------------------------------------------------
# 1. the four switches are configuration driven
# ----------------------------------------------------------------------
class M4EnforcedConfigTests(M4TestCase):
    def test_without_configuration_every_switch_is_false(self) -> None:
        """默认行为与现状完全等价：四个开关全 False。"""
        dispatcher = self.dispatcher()
        for name in ENFORCED_KEYS:
            self.assertFalse(dispatcher._enforced(name), name)
        self.assertEqual(
            dispatcher._enforced_snapshot(),
            {"permission": False, "concurrency": False, "fail_alert": False, "model_evidence": False},
        )

    def test_missing_enforced_block_means_not_configured(self) -> None:
        self.assertEqual(resolve_enforced({}), {key: None for key in ENFORCED_KEYS})
        self.assertEqual(resolve_enforced({"enforced": None}), {key: None for key in ENFORCED_KEYS})
        self.assertEqual(resolve_enforced({"enforced": 3}), {key: None for key in ENFORCED_KEYS})

    def test_illegal_switch_values_fall_back_to_not_configured(self) -> None:
        for value in (1, 0, "maybe", [], {}, "maybe-not", None):
            with self.subTest(value=value):
                resolved = resolve_enforced({"enforced": {"concurrency": value}})
                self.assertIsNone(resolved["concurrency"])
                self.assertFalse(self.dispatcher()._enforced("concurrency"))

    def test_legal_switch_values_are_booleans(self) -> None:
        for value, expected in (
            (True, True),
            (False, False),
            ("true", True),
            ("false", False),
            ("on", True),
            ("off", False),
        ):
            with self.subTest(value=value):
                resolved = resolve_enforced({"enforced": {"concurrency": value}})
                self.assertIs(resolved["concurrency"], expected)

    def test_settings_json_can_flip_a_switch(self) -> None:
        self.settings({"enforced": {"concurrency": True}})
        dispatcher = self.dispatcher()
        self.assertTrue(dispatcher._enforced("concurrency"))
        self.assertFalse(dispatcher._enforced("permission"))
        self.assertFalse(dispatcher._enforced("fail_alert"))
        self.assertFalse(dispatcher._enforced("model_evidence"))

    def test_configured_value_overrides_the_module_constant(self) -> None:
        self.settings({"enforced": {"concurrency": False}})
        with patch("foreman_plane.runner.CONCURRENCY_GATE_ENFORCED", True):
            dispatcher = self.dispatcher()
            self.assertFalse(dispatcher._enforced("concurrency"))

    def test_module_constant_stays_the_fallback_when_not_configured(self) -> None:
        with patch("foreman_plane.runner.CONCURRENCY_GATE_ENFORCED", True):
            dispatcher = self.dispatcher()
            self.assertTrue(dispatcher._enforced("concurrency"))
            self.assertFalse(dispatcher._enforced("permission"))

    def test_describe_exposes_the_enforced_block(self) -> None:
        self.settings({"enforced": {"fail_alert": True}})
        described = describe(self.config())["enforced"]
        self.assertEqual(described["fail_alert"], True)
        self.assertIsNone(described["permission"])


# ----------------------------------------------------------------------
# 2. the switch audit event
# ----------------------------------------------------------------------
class M4SwitchAuditTests(M4TestCase):
    def test_nothing_changed_means_no_audit_event(self) -> None:
        dispatcher = self.dispatcher()
        dispatcher.dispatch(LEGACY_CARD, agent="stub")
        dispatcher.dispatch(LEGACY_CARD.replace(TASK, "T-20261220-918"), agent="stub")
        self.assertEqual(self.events(dispatcher, GATE_SWITCH_EVENT), [])

    def test_a_flip_writes_exactly_one_audit_event(self) -> None:
        dispatcher = self.dispatcher()
        dispatcher.dispatch(LEGACY_CARD, agent="stub")

        self.settings({"enforced": {"concurrency": True}})
        flipped = Dispatcher(self.config(), runner=StubRunner())
        flipped.dispatch(LEGACY_CARD.replace(TASK, "T-20261220-919"), agent="stub")

        audits = self.events(flipped, GATE_SWITCH_EVENT)
        self.assertEqual(len(audits), 1, audits)
        audit = audits[0]
        self.assertTrue(audit["enforced"]["concurrency"])
        self.assertFalse(audit["previous_enforced"]["concurrency"])
        self.assertEqual(audit["changed"]["concurrency"], {"before": False, "after": True})
        self.assertNotIn("permission", audit["changed"], "只有真正翻转的开关才算变化")
        self.assertEqual(audit["previous_enforced"]["permission"], False)
        self.assertIn("detected_at", audit)
        self.assertIn("actor", audit)

    def test_the_dispatch_event_carries_the_enforced_snapshot(self) -> None:
        dispatcher = self.dispatcher()
        dispatcher.dispatch(LEGACY_CARD, agent="stub")
        dispatches = self.events(dispatcher, "dispatch")
        self.assertEqual(len(dispatches), 1)
        snapshot = dispatches[0]["enforced"]
        self.assertEqual(set(snapshot), set(ENFORCED_SWITCH_NAMES))
        self.assertFalse(any(snapshot.values()))


# ----------------------------------------------------------------------
# 3. the failure reason reaches the alert chain
# ----------------------------------------------------------------------
class M4FailAlertEvidenceTests(M4TestCase):
    def failing(self, stderr: str = "", stdout: str = "", exit_code: int = 1):
        dispatcher = self.dispatcher(StubRunner(exit_code=exit_code, stdout=stdout, stderr=stderr))
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertFalse(receipt["ok"], receipt)
        alerts = self.events(dispatcher, "fail_alert")
        self.assertEqual(len(alerts), 1, alerts)
        return alerts[0]

    def test_the_alert_carries_the_stderr_tail_and_the_reason(self) -> None:
        alert = self.failing(stderr="Error: the agent ran out of credits\nstack line")
        self.assertEqual(alert["stderr_tail"], "Error: the agent ran out of credits\nstack line")
        self.assertEqual(alert["failure_reason"], "Error: the agent ran out of credits")
        self.assertEqual(alert["exit_code"], 1)
        self.assertTrue(alert["acceptance_reason"])
        self.assertFalse(alert["timed_out"])

    def test_the_stderr_tail_is_capped(self) -> None:
        alert = self.failing(stderr="x" * 5000)
        self.assertLessEqual(len(alert["stderr_tail"]), FAIL_ALERT_STDERR_MAX_CHARS)
        self.assertEqual(alert["stderr_tail"], "x" * FAIL_ALERT_STDERR_MAX_CHARS)

    def test_a_body_that_failed_on_stdout_still_explains_itself(self) -> None:
        alert = self.failing(stdout="Fatal: the card could not be parsed")
        self.assertIn("Fatal", alert["stderr_tail"])
        self.assertIn("Fatal", alert["failure_reason"])

    def test_acceptance_reason_is_never_empty(self) -> None:
        alert = self.failing(stderr="boom")
        self.assertTrue(alert["acceptance_reason"])

    def test_the_real_reason_wins_over_the_acceptance_category(self) -> None:
        card = f"【id】{TASK}\n【acceptance】out.md::min_bytes=10\n请实现并产出报告。\n"
        dispatcher = self.dispatcher(
            StubRunner(exit_code=1, stderr="dsh: PI_AI_ERROR: You have no credits remaining.")
        )
        receipt = dispatcher.dispatch(card, agent="stub")
        self.assertFalse(receipt["ok"], receipt)
        alert = self.events(dispatcher, "fail_alert")[0]
        self.assertEqual(
            alert["acceptance_reason"],
            "dsh: PI_AI_ERROR: You have no credits remaining.",
        )
        self.assertEqual(alert["acceptance_reason_category"], "artifact_missing")
        self.assertEqual(alert["dedup_key"], f"{TASK}|artifact_missing")
        self.assertEqual(alert["failure_reason"], alert["acceptance_reason"])

    def test_without_a_result_the_alert_keeps_its_old_shape(self) -> None:
        dispatcher = self.dispatcher()
        card = parse_task_card(LEGACY_CARD)
        record = dispatcher._fail_alert(
            card,
            "stub",
            "fail",
            AcceptanceResult(ok=False, path=None, checks=[], reason=None),
            __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
            "tester",
            "T-20261220-917-a01",
        )
        self.assertIsNotNone(record)
        self.assertEqual(record["stderr_tail"], "")
        self.assertEqual(record["failure_reason"], "")
        self.assertEqual(record["acceptance_reason"], "verdict_fail")

    def test_a_green_run_never_alerts(self) -> None:
        dispatcher = self.dispatcher(StubRunner(exit_code=0))
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(self.events(dispatcher, "fail_alert"), [])


# ----------------------------------------------------------------------
# 4. the attempt directory has one place
# ----------------------------------------------------------------------
class M4AttemptDirTests(M4TestCase):
    def test_the_attempt_dir_lives_under_the_home(self) -> None:
        dispatcher = self.dispatcher()
        with tempfile.TemporaryDirectory() as workdir:
            path = dispatcher._attempt_dir(workdir, "T-20261220-917-a01")
            self.assertEqual(path, self.home / "attempts" / "T-20261220-917-a01")
            self.assertTrue(path.is_dir())
            self.assertFalse(
                (Path(workdir) / "attempts").exists(),
                "the workdir must not collect an attempts/ folder any more",
            )

    def test_the_receipt_points_at_the_home_attempt_dir(self) -> None:
        dispatcher = self.dispatcher()
        with tempfile.TemporaryDirectory() as workdir:
            receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub", workdir=workdir)
            attempt_dir = Path(receipt["attempt_dir"])
            self.assertEqual(attempt_dir.parent.parent, self.home)
            self.assertEqual(attempt_dir.parent.name, "attempts")
            self.assertFalse((Path(workdir) / "attempts").exists())


# ----------------------------------------------------------------------
# 5. the shell wrapper fails fast instead of silently falling back
# ----------------------------------------------------------------------
class M4WrapperFailFastTests(unittest.TestCase):
    @unittest.skipUnless(WRAPPER.exists(), "run_cli_agent.sh is not installed here")
    def test_a_missing_workdir_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "card.md"
            card.write_text(LEGACY_CARD, encoding="utf-8")
            missing = Path(tmp) / "definitely-not-a-directory-917"
            proc = subprocess.run(
                ["bash", str(WRAPPER), "dshagent", str(card)],
                capture_output=True,
                text=True,
                timeout=120,
                env={**os.environ, "FOREMAN_WORKDIR": str(missing)},
            )
            self.assertEqual(proc.returncode, 66, proc.stdout + proc.stderr)
            self.assertIn("FOREMAN_WORKDIR", proc.stderr)
            self.assertIn("not a directory", proc.stderr)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
