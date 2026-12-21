"""Step 3 tests: model override evidence (grey) + idempotency spec written down.

Covers, without network / real agents / changes to the installed package:

* the additive ``[model]`` contract marker (bracketed + full-width forms,
  honest ``model_declared`` / ``model_unparsed`` flags, colon prose ignored);
* ``Dispatcher._model_applied`` / ``_model_evidence`` / ``_read_actual_model``
  and the ``model_evidence`` fields of the ``dispatch`` / ``done`` events
  and the receipt for the 有 / 无 / mismatch / unverified branches;
* ``MODEL_EVIDENCE_ENFORCED=False`` (只记不拦, no fail, only fields + note)
  and the reserved fail-closed ``True`` switch;
* the 0.3.0 state-based idempotency rule (blocked / stale / running with a
  live or expired lease / done / cancelled / legacy no-lease), the
  ``--force`` ↔ attempt/epoch relationship, the "no bypass run_seq" rule
  and the docstrings that write the spec down;
* backward compatibility: a legacy card still produces the exact old event
  sequence, receipt shape and gate behaviour, with no model evidence at all.

No network, no real agent, no change to the installed foreman_plane.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.ledger import Ledger, iso  # noqa: E402
from foreman_plane.runner import (  # noqa: E402
    MODEL_EVIDENCE_ACTUAL_KEYS,
    MODEL_EVIDENCE_ENFORCED,
    Dispatcher,
    RunResult,
    _has_model_slot,
    _read_actual_model,
)

TASK = "T-20261218-71"
MOMENT = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)
LEGACY_CARD = f"【id】{TASK}\n请实现并产出报告。\n"

#: agent spec of the fake harness launcher: a ``{model}`` injection slot,
#: exactly like ``codebuddyagent``'s ``cli_command`` in the real agents.json.
STUB_SPEC = {
    "command": "",
    "cli_command": "/bin/codebuddy -p {card} --model {model} --output-format json",
}


# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------
class StubRunner:
    """Fake execution body — no network, no real agent.

    R5-FIX: the body works in the **isolation area** of the attempt, so
    the artefact it produces is written into ``workdir`` (the attempt
    directory) and not into the working directory of the dispatcher.
    """

    def __init__(
        self,
        exit_code: int = 0,
        artefact: dict | None = None,
        artefact_name: str = "out.json",
    ) -> None:
        self.agent = "stub"
        self.exit_code = exit_code
        self.artefact = artefact
        self.artefact_name = artefact_name
        self.calls: list[str] = []

    def run(self, task, workdir=None, timeout_s=None, agent=None, task_id=None):
        self.calls.append(task)
        if self.artefact is not None and workdir:
            path = Path(workdir) / self.artefact_name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self.artefact, ensure_ascii=False), encoding="utf-8")
        return RunResult(exit_code=self.exit_code, stdout="ok", stderr="", duration_s=0.01)


class Step3TestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.write_agents(STUB_SPEC)
        self.artefact: dict | None = None
        self.artefact_name = "out.json"

    def write_agents(self, spec: dict) -> None:
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"stub": spec}}), encoding="utf-8"
        )

    def config(self):
        return load_config({"FOREMAN_HOME": str(self.home)})

    def dispatcher(self, runner=None) -> Dispatcher:
        if runner is None:
            runner = StubRunner(
                artefact=self.artefact, artefact_name=self.artefact_name
            )
        return Dispatcher(self.config(), runner=runner)

    def model_card(self, model: str = "hy4std", acceptance: str = "out.json::contains=结论") -> str:
        return (
            f"[id] {TASK}\n"
            f"[model] {model}\n"
            f"[acceptance] {acceptance}\n"
            "干活。\n"
        )

    def write_artifact(self, payload: dict, name: str = "out.json") -> Path:
        path = self.home / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        # R5-FIX: the body produces the artefact inside the isolation
        # area of the attempt — the stub writes it there.
        self.artefact = payload
        self.artefact_name = name
        return path

    def dispatch_event(self, dispatcher: Dispatcher) -> dict:
        events = [e for e in dispatcher.ledger.events() if e["event"] == "dispatch"]
        self.assertEqual(len(events), 1)
        return events[0]

    def done_event(self, dispatcher: Dispatcher) -> dict:
        events = [e for e in dispatcher.ledger.events() if e["event"] == "done"]
        self.assertEqual(len(events), 1)
        return events[0]

    def kinds(self, dispatcher: Dispatcher) -> list[str]:
        return [e["event"] for e in dispatcher.ledger.events()]

    def run_model_dispatch(self, dispatcher: Dispatcher, card: str | None = None):
        return dispatcher.dispatch(card or self.model_card(), agent="stub", workdir=str(self.home))


# ----------------------------------------------------------------------
# 1. the additive [model] contract marker
# ----------------------------------------------------------------------
class Step3ContractTests(Step3TestCase):
    def test_canonical_model_marker(self) -> None:
        card = parse_task_card(
            "[id] T-20261218-71\n[model] hy4std\n"
            "[acceptance] out.json::contains=结论\n干活。\n"
        )
        self.assertEqual(card.task_id, TASK)
        self.assertEqual(card.model, "hy4std")
        self.assertTrue(card.model_declared)
        self.assertFalse(card.model_unparsed)
        self.assertEqual(card.acceptance, "out.json::contains=结论")

    def test_full_width_model_marker(self) -> None:
        card = parse_task_card(f"【id】{TASK}\n【model】 glm-5.3-flash \n")
        self.assertEqual(card.model, "glm-5.3-flash")
        self.assertTrue(card.model_declared)
        self.assertFalse(card.model_unparsed)

    def test_model_annotations_are_tolerated(self) -> None:
        card = parse_task_card(f"[id] {TASK}\n[model] hy4std (override)\n")
        self.assertEqual(card.model, "hy4std")

    def test_no_model_marker_leaves_flags_honest(self) -> None:
        card = parse_task_card(LEGACY_CARD)
        self.assertIsNone(card.model)
        self.assertFalse(card.model_declared)
        self.assertFalse(card.model_unparsed)

    def test_declared_but_unparseable_model(self) -> None:
        card = parse_task_card(f"[id] {TASK}\n[model] !!!\n")
        self.assertIsNone(card.model)
        self.assertTrue(card.model_declared)
        self.assertTrue(card.model_unparsed)

    def test_colon_model_prose_is_not_a_marker(self) -> None:
        card = parse_task_card(f"[id] {TASK}\nmodel: hy4std\nThe model: is prose.\n")
        self.assertIsNone(card.model)
        self.assertFalse(card.model_declared)
        self.assertFalse(card.model_unparsed)

    def test_bracketed_model_does_not_disturb_other_markers(self) -> None:
        card = parse_task_card(
            f"[id] {TASK}\n[model] hy4std\n"
            "[depends_on] T-20261217-40\n[acceptance] out.json::min_bytes=1\n"
        )
        self.assertEqual(card.task_id, TASK)
        self.assertEqual(card.depends_on, ["T-20261217-40"])
        self.assertEqual(card.acceptance, "out.json::min_bytes=1")


# ----------------------------------------------------------------------
# 2. model evidence helpers
# ----------------------------------------------------------------------
class Step3EvidenceHelperTests(Step3TestCase):
    def test_has_model_slot(self) -> None:
        self.assertTrue(_has_model_slot("codebuddy -p {card} --model {model}"))
        self.assertTrue(_has_model_slot("codebuddy --model=hy4std"))
        self.assertFalse(_has_model_slot("/bin/bash run_task.sh stub {task}"))

    def test_applied_from_the_template_slot(self) -> None:
        self.assertEqual(self.dispatcher()._model_applied("stub", "hy4std"), "hy4std")
        self.assertIsNone(self.dispatcher()._model_applied("stub", None))

    def test_applied_from_explicit_spec_value(self) -> None:
        self.write_agents({**STUB_SPEC, "cli_model": "glm-5.3-flash"})
        self.assertEqual(self.dispatcher()._model_applied("stub", "hy4std"), "glm-5.3-flash")
        self.assertEqual(self.dispatcher()._model_applied("stub", None), "glm-5.3-flash")

    def test_applied_is_null_without_an_observable_channel(self) -> None:
        self.write_agents({"command": ""})
        self.assertIsNone(self.dispatcher()._model_applied("stub", "hy4std"))
        self.assertIsNone(self.dispatcher()._model_applied("unknown-agent", "hy4std"))

    def test_read_actual_model_from_top_level(self) -> None:
        path = self.write_artifact({"actual_model": "hy4std", "text": "结论"})
        self.assertEqual(_read_actual_model(path), "hy4std")

    def test_read_actual_model_from_nested_evidence(self) -> None:
        path = self.write_artifact({"evidence": {"actual_model": "glm-5.3-flash"}})
        self.assertEqual(_read_actual_model(path), "glm-5.3-flash")

    def test_read_actual_model_of_every_documented_key(self) -> None:
        for key in MODEL_EVIDENCE_ACTUAL_KEYS:
            with self.subTest(key=key):
                path = self.write_artifact({key: "hy4std"})
                self.assertEqual(_read_actual_model(path), "hy4std")

    def test_read_actual_model_is_null_when_unavailable(self) -> None:
        self.assertIsNone(_read_actual_model(None))
        self.assertIsNone(_read_actual_model(self.home / "missing.json"))
        (self.home / "plain.txt").write_text("not json", encoding="utf-8")
        self.assertIsNone(_read_actual_model(self.home / "plain.txt"))
        self.assertIsNone(_read_actual_model(self.write_artifact({"text": "no model here"})))
        self.assertIsNone(_read_actual_model(self.write_artifact({"actual_model": 42})))

    def test_switch_defaults_off(self) -> None:
        self.assertFalse(MODEL_EVIDENCE_ENFORCED)


# ----------------------------------------------------------------------
# 3. model_evidence in dispatch / done / receipt
# ----------------------------------------------------------------------
class Step3EvidenceDispatchTests(Step3TestCase):
    def test_legacy_path_has_no_model_evidence_at_all(self) -> None:
        dispatcher = self.dispatcher()
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(self.kinds(dispatcher), ["attempt", "dispatch", "running", "done"])
        for event in dispatcher.ledger.events():
            self.assertNotIn("model_evidence", event)
            self.assertNotIn("model_evidence", event.get("detail") or {})
        self.assertNotIn("model_evidence", receipt)
        self.assertEqual(receipt["notes"], [])

    def test_verified_evidence_is_recorded_everywhere(self) -> None:
        self.write_artifact({"actual_model": "hy4std", "text": "结论"})
        dispatcher = self.dispatcher()
        receipt = self.run_model_dispatch(dispatcher)
        self.assertTrue(receipt["ok"], receipt)
        dispatch_evidence = self.dispatch_event(dispatcher)["model_evidence"]
        self.assertEqual(dispatch_evidence["requested"], "hy4std")
        self.assertEqual(dispatch_evidence["applied"], "hy4std")
        self.assertIsNone(dispatch_evidence["actual"])  # readback not known yet
        self.assertIsNone(dispatch_evidence["verified"])
        self.assertEqual(dispatch_evidence["reason"], "model_override_unverified")
        self.assertEqual(dispatch_evidence["admission"], "record_only")
        self.assertFalse(dispatch_evidence["model_evidence_enforced"])
        done_evidence = self.done_event(dispatcher)["model_evidence"]
        self.assertEqual(done_evidence["requested"], "hy4std")
        self.assertEqual(done_evidence["applied"], "hy4std")
        self.assertEqual(done_evidence["actual"], "hy4std")
        self.assertTrue(done_evidence["verified"])
        self.assertIsNone(done_evidence["reason"])
        self.assertEqual(receipt["model_evidence"], done_evidence)
        self.assertEqual(receipt["notes"], [])
        # R15-FIX (R14-EVAL §6-1): a closed commit records the **accepted
        # version** of the finals it published — that record is the
        # baseline the next generation is checked against.
        self.assertEqual(
            self.kinds(dispatcher),
            ["attempt", "dispatch", "running", "accepted_version", "done"],
        )

    def test_mismatch_is_recorded_not_failed(self) -> None:
        self.write_artifact({"actual_model": "glm-5.3-flash", "text": "结论"})
        dispatcher = self.dispatcher()
        receipt = self.run_model_dispatch(dispatcher)
        evidence = receipt["model_evidence"]
        self.assertFalse(evidence["verified"])
        self.assertEqual(evidence["reason"], "model_override_mismatch")
        self.assertEqual(evidence["actual"], "glm-5.3-flash")
        self.assertTrue(any("recorded, not failed (grey mode)" in n for n in receipt["notes"]))
        self.assertEqual(receipt["verdict"], "pass")
        self.assertTrue(receipt["ok"], receipt)
        self.assertNotIn("fail_alert", self.kinds(dispatcher))
        self.assertEqual(self.done_event(dispatcher)["model_evidence"], evidence)

    def test_unverified_without_readback_only_adds_a_note(self) -> None:
        self.write_artifact({"text": "结论"})  # artefact accepted, no actual_model
        dispatcher = self.dispatcher()
        receipt = self.run_model_dispatch(dispatcher)
        evidence = receipt["model_evidence"]
        self.assertIsNone(evidence["actual"])
        self.assertIsNone(evidence["verified"])
        self.assertEqual(evidence["reason"], "model_override_unverified")
        self.assertTrue(any("recorded, not failed (grey mode)" in n for n in receipt["notes"]))
        self.assertEqual(receipt["verdict"], "pass")
        self.assertTrue(receipt["ok"], receipt)
        self.assertNotIn("fail_alert", self.kinds(dispatcher))

    def test_unobservable_applied_is_unverified_even_with_matching_actual(self) -> None:
        self.write_agents({"command": ""})  # no {model} slot, no explicit model
        self.write_artifact({"actual_model": "hy4std", "text": "结论"})
        dispatcher = self.dispatcher()
        receipt = self.run_model_dispatch(dispatcher)
        evidence = receipt["model_evidence"]
        self.assertEqual(evidence["requested"], "hy4std")
        self.assertIsNone(evidence["applied"])
        self.assertEqual(evidence["actual"], "hy4std")
        self.assertIsNone(evidence["verified"])
        self.assertEqual(evidence["reason"], "model_override_unverified")
        self.assertEqual(receipt["verdict"], "pass")

    def test_requested_applied_mismatch_wins_over_the_readback(self) -> None:
        self.write_agents({**STUB_SPEC, "cli_model": "glm-5.3-flash"})
        self.write_artifact({"actual_model": "glm-5.3-flash", "text": "结论"})
        dispatcher = self.dispatcher()
        receipt = self.run_model_dispatch(dispatcher)
        evidence = receipt["model_evidence"]
        self.assertEqual(evidence["applied"], "glm-5.3-flash")
        self.assertFalse(evidence["verified"])
        self.assertEqual(evidence["reason"], "model_override_mismatch")
        self.assertEqual(self.dispatch_event(dispatcher)["model_evidence"]["reason"],
                         "model_override_mismatch")

    def test_actual_only_adds_additive_fields_to_done_and_receipt(self) -> None:
        self.write_artifact({"actual_model": "hy4std", "text": "结论"})
        dispatcher = self.dispatcher()
        card = f"[id] {TASK}\n[acceptance] out.json::contains=结论\n干活。\n"
        receipt = self.run_model_dispatch(dispatcher, card)
        self.assertNotIn("model_evidence", self.dispatch_event(dispatcher))
        evidence = receipt["model_evidence"]
        self.assertIsNone(evidence["requested"])
        self.assertIsNone(evidence["applied"])
        self.assertEqual(evidence["actual"], "hy4std")
        self.assertIsNone(evidence["verified"])
        self.assertEqual(self.done_event(dispatcher)["model_evidence"], evidence)
        self.assertEqual(receipt["verdict"], "pass")

    def test_evidence_never_changes_the_gate_or_acceptance(self) -> None:
        self.write_artifact({"actual_model": "some-other-model", "text": "结论"})
        dispatcher = self.dispatcher()
        receipt = self.run_model_dispatch(dispatcher)
        self.assertTrue(receipt["acceptance_ok"])
        self.assertFalse(receipt["blocked"])
        self.assertTrue(receipt["dispatched"])
        self.assertNotIn("blocked", self.kinds(dispatcher))


class Step3EnforcedEvidenceTests(Step3TestCase):
    def test_enforced_switch_fails_closed_on_mismatch(self) -> None:
        self.write_artifact({"actual_model": "glm-5.3-flash", "text": "结论"})
        dispatcher = self.dispatcher()
        with patch("foreman_plane.runner.MODEL_EVIDENCE_ENFORCED", True):
            receipt = self.run_model_dispatch(dispatcher)
        self.assertEqual(receipt["verdict"], "fail")
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["model_evidence"]["admission"], "enforced")
        self.assertTrue(receipt["model_evidence"]["model_evidence_enforced"])
        self.assertTrue(any("failed closed (enforced)" in n for n in receipt["notes"]))
        self.assertEqual(self.done_event(dispatcher)["verdict"], "fail")

    def test_enforced_switch_fails_closed_when_unverified(self) -> None:
        self.write_artifact({"text": "结论"})
        dispatcher = self.dispatcher()
        with patch("foreman_plane.runner.MODEL_EVIDENCE_ENFORCED", True):
            receipt = self.run_model_dispatch(dispatcher)
        self.assertEqual(receipt["verdict"], "fail")
        self.assertEqual(receipt["model_evidence"]["reason"], "model_override_unverified")

    def test_enforced_switch_passes_a_verified_override(self) -> None:
        self.write_artifact({"actual_model": "hy4std", "text": "结论"})
        dispatcher = self.dispatcher()
        with patch("foreman_plane.runner.MODEL_EVIDENCE_ENFORCED", True):
            receipt = self.run_model_dispatch(dispatcher)
        self.assertEqual(receipt["verdict"], "pass")
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["notes"], [])

    def test_enforced_switch_does_not_block_the_dispatch(self) -> None:
        self.write_artifact({"actual_model": "glm-5.3-flash", "text": "结论"})
        dispatcher = self.dispatcher()
        with patch("foreman_plane.runner.MODEL_EVIDENCE_ENFORCED", True):
            receipt = self.run_model_dispatch(dispatcher)
        self.assertTrue(receipt["dispatched"])
        self.assertFalse(receipt["blocked"])
        self.assertEqual(
            self.kinds(dispatcher)[:4], ["attempt", "dispatch", "running", "done"]
        )


# ----------------------------------------------------------------------
# 4. idempotency spec: state-based rule, --force, attempt/epoch, no run_seq
# ----------------------------------------------------------------------
class Step3IdempotencyTests(Step3TestCase):
    def seed(self, task_id: str, *events: dict) -> Ledger:
        ledger = Ledger(self.home / "seeds.jsonl")
        for event in events:
            ledger.append(**event)
        return ledger

    def test_state_matrix_of_is_already_dispatched(self) -> None:
        live = iso(MOMENT + timedelta(seconds=900))
        expired = iso(MOMENT - timedelta(seconds=1))
        cases = [
            ("unknown", [], False),
            ("blocked", [{"event": "blocked", "reason": "x", "missing": []}], False),
            ("stale", [{"event": "stale", "reason": "lease_expired"}], False),
            ("running-live", [{"event": "running", "lease_expires_at": live}], True),
            ("running-expired", [{"event": "running", "lease_expires_at": expired}], False),
            ("running-nolease", [{"event": "running"}], True),
            ("dispatched-live", [{"event": "dispatch", "lease_expires_at": live}], True),
            ("dispatched-expired", [{"event": "dispatch", "lease_expires_at": expired}], False),
            ("done", [{"event": "done", "verdict": "pass"}], True),
            ("cancelled", [{"event": "cancelled"}], True),
        ]
        for index, (name, events, expected) in enumerate(cases, start=1):
            with self.subTest(case=name):
                tid = f"T-20261218-{900 + index}"
                ledger = self.seed(tid, *[dict(e, task_id=tid) for e in events])
                self.assertEqual(ledger.is_already_dispatched(tid, MOMENT), expected)

    def test_duplicate_dispatch_writes_no_dispatch_event(self) -> None:
        dispatcher = self.dispatcher()
        dispatcher.ledger.append("done", TASK, verdict="pass", epoch=1)
        before = len(dispatcher.ledger.events())
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertEqual(receipt["reason"], "duplicate_task")
        self.assertTrue(receipt["blocked"])
        self.assertFalse(receipt["dispatched"])
        # R4-FIX: the refusal is recorded as a rejection of this request —
        # it never writes a dispatch/attempt event and it never folds the
        # winner (the finished task stays done).
        self.assertEqual(len(dispatcher.ledger.events()), before + 1)
        self.assertNotIn("dispatch", self.kinds(dispatcher))
        self.assertNotIn("attempt", self.kinds(dispatcher))
        self.assertIn("rejected", self.kinds(dispatcher))
        state = dispatcher.ledger.state_of(TASK)
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["rejections"], 1)

    def test_force_allocates_a_new_attempt_after_done(self) -> None:
        dispatcher = self.dispatcher()
        first = dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertEqual(first["epoch"], 1)
        self.assertEqual(first["attempt_id"], f"{TASK}-a01")
        second = dispatcher.dispatch(LEGACY_CARD, agent="stub", force=True)
        self.assertTrue(second["dispatched"])
        self.assertEqual(second["epoch"], 2)
        self.assertEqual(second["attempt_id"], f"{TASK}-a02")
        self.assertEqual(second["previous_attempt_id"], f"{TASK}-a01")
        events = dispatcher.ledger.events()
        attempts = [e for e in events if e["event"] == "attempt"]
        self.assertEqual([e["epoch"] for e in attempts], [1, 2])
        self.assertEqual(attempts[-1]["reason"], "dispatch")
        self.assertEqual(attempts[-1]["previous_attempt_id"], f"{TASK}-a01")
        forced_dispatches = [e for e in events if e["event"] == "dispatch" and e.get("force")]
        self.assertEqual(len(forced_dispatches), 1)
        self.assertEqual(forced_dispatches[0]["epoch"], 2)
        self.assertNotIn("blocked", self.kinds(dispatcher))

    def test_force_on_live_running_supersedes_the_old_epoch(self) -> None:
        dispatcher = self.dispatcher()
        dispatcher.ledger.append(
            "attempt", TASK, attempt_id=f"{TASK}-a01", epoch=1, reason="dispatch",
        )
        dispatcher.ledger.append(
            "running", TASK, attempt_id=f"{TASK}-a01", epoch=1,
            lease_expires_at=iso(MOMENT + timedelta(seconds=900)), lease_s=900,
        )
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub", force=True, now=MOMENT)
        self.assertTrue(receipt["dispatched"])
        self.assertEqual(receipt["epoch"], 2)
        self.assertEqual(dispatcher._superseded(TASK, 1), (True, "superseded_by_new_attempt"))
        self.assertFalse(dispatcher._superseded(TASK, 2)[0])
        self.assertNotIn("blocked", self.kinds(dispatcher))
        self.assertNotIn("stale", self.kinds(dispatcher))

    def test_expired_lease_redispatch_appends_stale_and_a_new_epoch(self) -> None:
        dispatcher = self.dispatcher()
        dispatcher.ledger.append(
            "attempt", TASK, attempt_id=f"{TASK}-a01", epoch=1, reason="dispatch",
        )
        dispatcher.ledger.append(
            "running", TASK, attempt_id=f"{TASK}-a01", epoch=1,
            lease_expires_at=iso(MOMENT - timedelta(seconds=1)), lease_s=900,
        )
        self.assertFalse(dispatcher.ledger.is_already_dispatched(TASK, MOMENT))
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub", now=MOMENT)
        self.assertTrue(receipt["dispatched"])
        self.assertEqual(receipt["epoch"], 2)
        self.assertTrue(receipt["recovered"])
        stale = [e for e in dispatcher.ledger.events() if e["event"] == "stale"]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]["reason"], "lease_expired")
        attempt = [e for e in dispatcher.ledger.events() if e["event"] == "attempt"][-1]
        self.assertEqual(attempt["reason"], "recovered")

    def test_epoch_is_monotonic_and_no_run_seq_exists(self) -> None:
        dispatcher = self.dispatcher()
        self.assertEqual(dispatcher.ledger.next_attempt_id(TASK), (f"{TASK}-a01", 1))
        dispatcher.dispatch(LEGACY_CARD, agent="stub")
        self.assertEqual(dispatcher.ledger.next_attempt_id(TASK), (f"{TASK}-a02", 2))
        receipt = dispatcher.dispatch(LEGACY_CARD, agent="stub", force=True)
        self.assertEqual(dispatcher.ledger.next_attempt_id(TASK), (f"{TASK}-a03", 3))
        for event in dispatcher.ledger.events():
            self.assertNotIn("run_seq", event)
            self.assertNotIn("run_seq", event.get("detail") or {})
        for state in dispatcher.ledger.states().values():
            self.assertNotIn("run_seq", state)
        self.assertNotIn("run_seq", receipt)
        self.assertEqual(receipt["attempt_id"], f"{TASK}-a02")
        self.assertEqual(receipt["epoch"], 2)
        self.assertEqual(dispatcher.ledger.attempt_count(TASK), 2)

    def test_idempotency_spec_is_written_down_in_docstrings(self) -> None:
        doc = Ledger.is_already_dispatched.__doc__ or ""
        for term in ("blocked", "stale", "duplicate_task", "--force", "epoch",
                     "attempt_id", "run_seq", "at-least-once", "exactly-once"):
            with self.subTest(term=term):
                self.assertIn(term, doc)
        dispatch_doc = Dispatcher.dispatch.__doc__ or ""
        for term in ("--force", "next_attempt_id", "epoch", "run_seq", "superseded",
                     "at-least-once"):
            with self.subTest(term=term):
                self.assertIn(term, dispatch_doc)
        import foreman_plane.ledger as ledger_module
        self.assertIn("run_seq", ledger_module.__doc__ or "")
        self.assertIn("run_seq", Ledger.next_attempt_id.__doc__ or "")

    def test_model_evidence_does_not_change_idempotency(self) -> None:
        self.write_artifact({"actual_model": "hy4std", "text": "结论"})
        dispatcher = self.dispatcher()
        first = self.run_model_dispatch(dispatcher)
        second = self.run_model_dispatch(dispatcher)
        self.assertEqual(second["reason"], "duplicate_task")
        self.assertFalse(second["dispatched"])
        # explicit force is required, model evidence never opens a bypass
        forced = dispatcher.dispatch(
            self.model_card(), agent="stub", workdir=str(self.home), force=True
        )
        self.assertTrue(forced["dispatched"])
        self.assertEqual(first["epoch"], 1)
        self.assertEqual(forced["epoch"], 2)
        self.assertTrue(forced["model_evidence"]["verified"])


# ----------------------------------------------------------------------
# 5. backward compatibility of the old path
# ----------------------------------------------------------------------
class Step3BackwardCompatTests(Step3TestCase):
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
        self.assertNotIn("model_evidence", receipt)
        self.assertNotIn("snapshot_dir", receipt)

    def test_blocked_gate_still_writes_only_blocked(self) -> None:
        dispatcher = self.dispatcher()
        card = f"【id】{TASK}\n【depends_on】T-20990101-99\n干活。"
        receipt = dispatcher.dispatch(card, agent="stub")
        self.assertEqual(receipt["reason"], "dependency_unknown")
        self.assertEqual(self.kinds(dispatcher), ["blocked"])

    def test_ledger_fold_still_ignores_unknown_kinds(self) -> None:
        dispatcher = self.dispatcher()
        dispatcher.dispatch(LEGACY_CARD, agent="stub")
        dispatcher.ledger.append("fail_alert", TASK, verdict="fail", dedup_key=f"{TASK}|")
        state = dispatcher.ledger.state_of(TASK)
        assert state is not None
        self.assertEqual(state["status"], "done")
        self.assertEqual(state["verdict"], "pass")
        self.assertEqual(state["last_event"], "fail_alert")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
