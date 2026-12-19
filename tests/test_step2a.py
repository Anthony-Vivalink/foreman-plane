"""Step 2a tests: scope / permission / snapshot markers and preflight layers.

Covers the additive contract markers (``[scope]`` / ``[permission]`` /
``[snapshot]`` plus their full-width and colon variants), the honest
``*_declared`` / ``*_unparsed`` / ``snapshot_invalid`` flags, and the two
grey-mode Dispatcher layers that sit between the gate and ``Runner.run``:

* ``Dispatcher._permission_admission`` — 只记不拦 by default;
* ``Dispatcher._snapshot_hook`` — writes manifest.json + rollback.sh,
  never executes the rollback script.

No network, no real agent, no change to the installed foreman_plane.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.contract import parse_task_card  # noqa: E402
from foreman_plane.runner import Dispatcher, RunResult  # noqa: E402

MOMENT = datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc)

LEGACY_CARD = """【id】T-20261109-20
【depends_on】T-20261109-01
【needs_api】/tmp/api/report.json
【验收】out/report.md::min_bytes=100
请实现并产出报告。
"""

#: A legacy card that passes the gate without pre-seeding the ledger.
DISPATCHABLE_LEGACY_CARD = "【id】T-20261109-20\n请实现并产出报告。\n"


# ----------------------------------------------------------------------
# 1. contract parsing
# ----------------------------------------------------------------------
class Step2aContractTests(unittest.TestCase):
    def test_canonical_bracketed_markers(self) -> None:
        card = parse_task_card(
            "[id] T-20261109-20\n"
            "[scope] system\n"
            "[permission] danger-full-access\n"
            "[snapshot] /etc/a.conf,/var/b.log\n"
        )
        self.assertEqual(card.task_id, "T-20261109-20")
        self.assertEqual(card.scope, "system")
        self.assertEqual(card.permission, "danger-full-access")
        self.assertEqual(card.snapshot, ["/etc/a.conf", "/var/b.log"])
        self.assertEqual(card.snapshot_invalid, [])
        self.assertTrue(card.scope_declared)
        self.assertTrue(card.permission_declared)
        self.assertTrue(card.snapshot_declared)
        self.assertFalse(card.scope_unparsed)
        self.assertFalse(card.permission_unparsed)
        self.assertFalse(card.snapshot_unparsed)

    def test_full_width_marker_variants(self) -> None:
        card = parse_task_card(
            "【scope】workspace\n【permission】workspace-write\n【快照】/tmp/a.txt\n"
        )
        self.assertEqual(card.scope, "workspace")
        self.assertEqual(card.permission, "workspace-write")
        self.assertEqual(card.snapshot, ["/tmp/a.txt"])
        self.assertEqual(card.snapshot_invalid, [])
        self.assertTrue(card.scope_declared)
        self.assertTrue(card.permission_declared)
        self.assertTrue(card.snapshot_declared)
        self.assertFalse(card.scope_unparsed)
        self.assertFalse(card.permission_unparsed)
        self.assertFalse(card.snapshot_unparsed)

    def test_colon_and_full_width_colon_variants(self) -> None:
        card = parse_task_card(
            "id: T-20261109-20\n"
            "scope: system\n"
            "permission: workspace-write\n"
            "snapshot: /a,/b\n"
        )
        self.assertEqual(card.task_id, "T-20261109-20")
        self.assertEqual(card.scope, "system")
        self.assertEqual(card.permission, "workspace-write")
        self.assertEqual(card.snapshot, ["/a", "/b"])

        full = parse_task_card(
            "scope：SYSTEM\npermission：DANGER-FULL-ACCESS\n快照：/x\n"
        )
        self.assertEqual(full.scope, "system")
        self.assertEqual(full.permission, "danger-full-access")
        self.assertEqual(full.snapshot, ["/x"])

        bracket_colon = parse_task_card(
            "[scope]: system\n[permission]: workspace-write\n[snapshot]: /a"
        )
        self.assertEqual(bracket_colon.scope, "system")
        self.assertEqual(bracket_colon.permission, "workspace-write")
        self.assertEqual(bracket_colon.snapshot, ["/a"])

    def test_full_width_bracket_with_full_width_colon(self) -> None:
        card = parse_task_card(
            "【scope：】SYSTEM\n【permission：】DANGER-FULL-ACCESS\n【快照:】/x\n"
        )
        self.assertEqual(card.scope, "system")
        self.assertEqual(card.permission, "danger-full-access")
        self.assertEqual(card.snapshot, ["/x"])
        self.assertTrue(card.scope_declared)
        self.assertTrue(card.permission_declared)
        self.assertTrue(card.snapshot_declared)

    def test_scope_permission_values_ignore_case_and_annotations(self) -> None:
        card = parse_task_card(
            "[scope] SYSTEM（系统级）\n[permission] Danger-Full-Access  # ok\n"
        )
        self.assertEqual(card.scope, "system")
        self.assertEqual(card.permission, "danger-full-access")
        self.assertFalse(card.scope_unparsed)
        self.assertFalse(card.permission_unparsed)

    def test_illegal_scope_and_permission_are_flagged_unparsed(self) -> None:
        card = parse_task_card("[scope] galaxy\n[permission] root\n")
        self.assertIsNone(card.scope)
        self.assertIsNone(card.permission)
        self.assertTrue(card.scope_declared)
        self.assertTrue(card.permission_declared)
        self.assertTrue(card.scope_unparsed)
        self.assertTrue(card.permission_unparsed)
        # an unparseable scope/permission must not silently become a decision
        self.assertFalse(card.snapshot_declared)

    def test_empty_markers_are_declared_but_unparsed(self) -> None:
        card = parse_task_card("[scope]\n[permission]\n[snapshot]\n")
        self.assertTrue(card.scope_declared)
        self.assertTrue(card.permission_declared)
        self.assertTrue(card.snapshot_declared)
        self.assertTrue(card.scope_unparsed)
        self.assertTrue(card.permission_unparsed)
        self.assertTrue(card.snapshot_unparsed)
        self.assertEqual(card.snapshot, [])
        self.assertEqual(card.snapshot_invalid, [])

    def test_snapshot_paths_are_split_and_deduplicated(self) -> None:
        card = parse_task_card("[snapshot] /a,/b /c\n[snapshot] /a,/d\n")
        self.assertEqual(card.snapshot, ["/a", "/b", "/c", "/d"])
        self.assertEqual(card.snapshot_invalid, [])
        self.assertFalse(card.snapshot_unparsed)

    def test_snapshot_non_absolute_paths_go_to_snapshot_invalid(self) -> None:
        card = parse_task_card("[snapshot] /good/a,relative/b,,/good/c,~/d\n")
        self.assertEqual(card.snapshot, ["/good/a", "/good/c"])
        self.assertEqual(card.snapshot_invalid, ["relative/b", "~/d"])
        self.assertTrue(card.snapshot_declared)
        self.assertFalse(card.snapshot_unparsed)

    def test_snapshot_all_invalid_sets_snapshot_unparsed(self) -> None:
        card = parse_task_card("[snapshot] relative/only.conf\n")
        self.assertEqual(card.snapshot, [])
        self.assertEqual(card.snapshot_invalid, ["relative/only.conf"])
        self.assertTrue(card.snapshot_unparsed)

    def test_cjk_comma_snapshot_token_is_recorded_invalid(self) -> None:
        card = parse_task_card("[snapshot] /a，/b\n")
        self.assertEqual(card.snapshot, [])
        self.assertEqual(card.snapshot_invalid, ["/a，/b"])
        self.assertTrue(card.snapshot_unparsed)

    def test_english_prose_is_not_a_snapshot_marker(self) -> None:
        card = parse_task_card("snapshot criteria: describe the paths you touched\n")
        self.assertFalse(card.snapshot_declared)
        self.assertEqual(card.snapshot, [])
        self.assertEqual(card.snapshot_invalid, [])

    def test_legacy_card_without_new_markers_is_unchanged(self) -> None:
        card = parse_task_card(LEGACY_CARD)
        # the four original markers still parse exactly as before
        self.assertEqual(card.task_id, "T-20261109-20")
        self.assertEqual(card.depends_on, ["T-20261109-01"])
        self.assertEqual(card.needs_api, ["/tmp/api/report.json"])
        self.assertEqual(card.acceptance, "out/report.md::min_bytes=100")
        self.assertFalse(card.depends_on_unparsed)
        self.assertFalse(card.needs_api_unparsed)
        self.assertFalse(card.acceptance_unparsed)
        # ... and the step 2a additions stay entirely absent
        self.assertFalse(card.scope_declared)
        self.assertFalse(card.permission_declared)
        self.assertFalse(card.snapshot_declared)
        self.assertFalse(card.scope_unparsed)
        self.assertFalse(card.permission_unparsed)
        self.assertFalse(card.snapshot_unparsed)
        self.assertIsNone(card.scope)
        self.assertIsNone(card.permission)
        self.assertEqual(card.snapshot, [])
        self.assertEqual(card.snapshot_invalid, [])

    def test_plain_text_card_has_no_declared_flags(self) -> None:
        card = parse_task_card("只是普通任务描述，没有任何标记。")
        self.assertFalse(card.scope_declared)
        self.assertFalse(card.permission_declared)
        self.assertFalse(card.snapshot_declared)
        self.assertEqual(card.snapshot, [])

    def test_parsing_new_markers_never_raises(self) -> None:
        for value in (None, "", "[scope]", "【permission】", "[snapshot] ,,,", "【快照】::"):
            card = parse_task_card(value)  # type: ignore[arg-type]
            self.assertIsNotNone(card)


# ----------------------------------------------------------------------
# 2. Dispatcher._permission_admission (grey: 只记不拦)
# ----------------------------------------------------------------------
class Step2aDispatcherTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"stub": {"command": ""}}}), encoding="utf-8"
        )
        self.config = load_config({"FOREMAN_HOME": str(self.home)})

    def dispatcher(self) -> Dispatcher:
        return Dispatcher(self.config, runner=StubRunner())


class StubRunner:
    """Fake execution body — no network, no real agent."""

    def __init__(self, exit_code: int = 0) -> None:
        self.agent = "stub"
        self.exit_code = exit_code
        self.calls: list[str] = []

    def run(self, task, workdir=None, timeout_s=None, agent=None, task_id=None):
        self.calls.append(task)
        return RunResult(exit_code=self.exit_code, stdout="ok", stderr="", duration_s=0.01)


class Step2aPermissionAdmissionTests(Step2aDispatcherTestCase):
    def test_high_risk_scope_without_permission_is_record_only(self) -> None:
        card = parse_task_card("[scope] system")
        fields, notes, blocked = self.dispatcher()._permission_admission(card)
        self.assertEqual(fields["scope"], "system")
        self.assertIsNone(fields["permission"])
        self.assertFalse(fields["permission_declared"])
        self.assertTrue(fields["scope_declared"])
        self.assertTrue(fields["permission_high_risk"])
        self.assertTrue(fields["permission_undeclared_high_risk"])
        self.assertEqual(fields["permission_admission"], "record_only")
        self.assertFalse(fields["permission_gate_enforced"])
        self.assertEqual(fields["permission_reason"], "high_risk_without_explicit_permission")
        self.assertTrue(notes)
        self.assertIn("recorded, not blocked", notes[0])
        self.assertFalse(blocked, "grey mode must never refuse a dispatch")

    def test_explicit_permission_is_recorded_normally(self) -> None:
        card = parse_task_card("[scope] system\n[permission] danger-full-access")
        fields, notes, blocked = self.dispatcher()._permission_admission(card)
        self.assertEqual(fields["permission"], "danger-full-access")
        self.assertTrue(fields["permission_declared"])
        self.assertTrue(fields["permission_high_risk"])
        self.assertFalse(fields["permission_undeclared_high_risk"])
        self.assertEqual(fields["permission_admission"], "record_only")
        self.assertIsNone(fields["permission_reason"])
        self.assertEqual(notes, [])
        self.assertFalse(blocked)

    def test_legacy_card_returns_no_fields_notes_or_block(self) -> None:
        fields, notes, blocked = self.dispatcher()._permission_admission(parse_task_card(LEGACY_CARD))
        self.assertEqual(fields, {})
        self.assertEqual(notes, [])
        self.assertFalse(blocked)

    def test_low_risk_scope_does_not_flag_high_risk(self) -> None:
        card = parse_task_card("[scope] workspace\n[permission] workspace-write")
        fields, notes, blocked = self.dispatcher()._permission_admission(card)
        self.assertFalse(fields["permission_high_risk"])
        self.assertFalse(fields["permission_undeclared_high_risk"])
        self.assertIsNone(fields["permission_reason"])
        self.assertEqual(notes, [])
        self.assertFalse(blocked)

    def test_unparsed_scope_is_reported_honestly(self) -> None:
        card = parse_task_card("[scope] galaxy")
        fields, _notes, blocked = self.dispatcher()._permission_admission(card)
        self.assertIsNone(fields["scope"])
        self.assertTrue(fields["scope_declared"])
        self.assertTrue(fields["scope_unparsed"])
        self.assertFalse(fields["permission_high_risk"])
        self.assertFalse(blocked)

    def test_enforced_switch_fails_closed_for_undeclared_high_risk(self) -> None:
        with patch("foreman_plane.runner.PERMISSION_GATE_ENFORCED", True):
            fields, _notes, blocked = self.dispatcher()._permission_admission(
                parse_task_card("[scope] system")
            )
        self.assertTrue(blocked)
        self.assertEqual(fields["permission_admission"], "enforced")
        self.assertTrue(fields["permission_gate_enforced"])

    def test_enforced_switch_does_not_block_declared_permission(self) -> None:
        with patch("foreman_plane.runner.PERMISSION_GATE_ENFORCED", True):
            fields, _notes, blocked = self.dispatcher()._permission_admission(
                parse_task_card("[permission] danger-full-access")
            )
        self.assertFalse(blocked)
        self.assertEqual(fields["permission_admission"], "enforced")
        self.assertTrue(fields["permission_declared"])


# ----------------------------------------------------------------------
# 3. Dispatcher._snapshot_hook (writes files, never auto-rollback)
# ----------------------------------------------------------------------
class Step2aSnapshotHookTests(Step2aDispatcherTestCase):
    def _temp_file(self, name: str = "payload.txt", body: str = "before\n") -> Path:
        path = self.home / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_hook_writes_manifest_and_rollback_script(self) -> None:
        source = self._temp_file()
        card = parse_task_card(f"[snapshot] {source}")
        fields = self.dispatcher()._snapshot_hook(card, "T-1-a01", MOMENT)

        directory = self.config.runs_dir / "snapshots" / "T-1-a01"
        self.assertEqual(fields["snapshot_dir"], str(directory))
        self.assertEqual(fields["rollback_script"], str(directory / "rollback.sh"))
        self.assertTrue((directory / "manifest.json").is_file())
        self.assertTrue((directory / "rollback.sh").is_file())
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["attempt_id"], "T-1-a01")
        self.assertEqual(manifest["paths"], [str(source)])
        self.assertEqual(manifest["rollback_script"], "rollback.sh")
        self.assertTrue(manifest["requires_manual_confirmation"])
        self.assertFalse(manifest["auto_rollback"])

    def test_rollback_script_is_0755_and_requires_manual_confirmation(self) -> None:
        source = self._temp_file()
        self.dispatcher()._snapshot_hook(
            parse_task_card(f"[snapshot] {source}"), "T-1-a01", MOMENT
        )
        script = self.config.runs_dir / "snapshots" / "T-1-a01" / "rollback.sh"
        self.assertEqual(stat.S_IMODE(script.stat().st_mode), 0o755)
        body = script.read_text(encoding="utf-8")
        self.assertTrue(body.startswith("#!/bin/sh"))
        self.assertIn("FOREMAN_SNAPSHOT_CONFIRM", body)
        self.assertIn("exit 2", body)
        self.assertIn("MANUAL CONFIRMATION ONLY", body)

    def test_hook_never_executes_the_rollback_script(self) -> None:
        source = self._temp_file()
        with patch("foreman_plane.runner.subprocess.run") as run, patch(
            "foreman_plane.runner.os.system"
        ) as system:
            fields = self.dispatcher()._snapshot_hook(
                parse_task_card(f"[snapshot] {source}"), "T-1-a01", MOMENT
            )
        run.assert_not_called()
        system.assert_not_called()
        self.assertFalse(fields["snapshot_auto_rollback"])
        self.assertFalse(
            json.loads(
                (Path(fields["snapshot_dir"]) / "manifest.json").read_text(encoding="utf-8")
            )["auto_rollback"]
        )

    def test_manifest_records_backup_of_small_file(self) -> None:
        source = self._temp_file(body="original content\n")
        fields = self.dispatcher()._snapshot_hook(
            parse_task_card(f"[snapshot] {source}"), "T-1-a01", MOMENT
        )
        manifest = json.loads(
            (Path(fields["snapshot_dir"]) / "manifest.json").read_text(encoding="utf-8")
        )
        entry = manifest["files"][0]
        self.assertEqual(entry["path"], str(source))
        self.assertTrue(entry["exists"])
        self.assertIsNotNone(entry["backup"])
        self.assertEqual(Path(entry["backup"]).read_text(encoding="utf-8"), "original content\n")
        self.assertIn("backup/000", entry["backup"])

    def test_missing_snapshot_path_is_recorded_without_a_backup(self) -> None:
        missing = self.home / "does-not-exist"
        fields = self.dispatcher()._snapshot_hook(
            parse_task_card(f"[snapshot] {missing}"), "T-1-a01", MOMENT
        )
        self.assertIsNone(fields["snapshot_reason"])
        manifest = json.loads(
            (Path(fields["snapshot_dir"]) / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertFalse(manifest["files"][0]["exists"])
        self.assertIsNone(manifest["files"][0]["backup"])

    def test_no_snapshot_declaration_returns_empty_dict(self) -> None:
        self.assertEqual(
            self.dispatcher()._snapshot_hook(parse_task_card(LEGACY_CARD), "T-1-a01", MOMENT), {}
        )
        self.assertFalse((self.config.runs_dir / "snapshots").exists())

    def test_invalid_paths_are_recorded_not_blocked(self) -> None:
        card = parse_task_card("[snapshot] relative/only.conf")
        fields = self.dispatcher()._snapshot_hook(card, "T-1-a01", MOMENT)
        self.assertIsNone(fields["snapshot_dir"])
        self.assertIsNone(fields["rollback_script"])
        self.assertEqual(fields["snapshot_paths"], [])
        self.assertEqual(fields["snapshot_invalid_paths"], ["relative/only.conf"])
        self.assertTrue(fields["snapshot_unparsed"])
        self.assertEqual(fields["snapshot_reason"], "snapshot_path_not_absolute")
        self.assertFalse(fields["snapshot_auto_rollback"])

    def test_mixed_snapshot_records_both_valid_and_invalid(self) -> None:
        source = self._temp_file()
        fields = self.dispatcher()._snapshot_hook(
            parse_task_card(f"[snapshot] {source},relative/b"), "T-1-a01", MOMENT
        )
        self.assertEqual(fields["snapshot_paths"], [str(source)])
        self.assertEqual(fields["snapshot_invalid_paths"], ["relative/b"])
        self.assertEqual(fields["snapshot_reason"], "snapshot_path_not_absolute")
        manifest = json.loads(
            (Path(fields["snapshot_dir"]) / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["invalid_paths"], ["relative/b"])

    def test_rollback_script_escapes_shell_metacharacters(self) -> None:
        body = Dispatcher._rollback_script(["/tmp/a'b;touch /tmp/pwned"])
        self.assertIn("target='/tmp/a'\\''b;touch /tmp/pwned'", body)
        self.assertIn('backup="$snapshot_dir/backup/000/', body)

    def test_unwritable_snapshot_dir_is_recorded_not_raised(self) -> None:
        source = self._temp_file()
        with patch("foreman_plane.runner.shutil.copy2", side_effect=OSError("read-only")):
            fields = self.dispatcher()._snapshot_hook(
                parse_task_card(f"[snapshot] {source}"), "T-1-a01", MOMENT
            )
        self.assertTrue(fields["snapshot_reason"].startswith("snapshot_dir_unwritable:"))
        self.assertEqual(fields["snapshot_paths"], [str(source)])
        self.assertFalse(fields["snapshot_auto_rollback"])


# ----------------------------------------------------------------------
# 4. end-to-end dispatch: additive event fields only
# ----------------------------------------------------------------------
class Step2aDispatchIntegrationTests(Step2aDispatcherTestCase):
    def _dispatch_event(self) -> dict:
        dispatcher = self.dispatcher()
        events = [e for e in dispatcher.ledger.events() if e["event"] == "dispatch"]
        self.assertEqual(len(events), 1)
        return events[0]

    def test_legacy_dispatch_event_gains_no_step2a_fields(self) -> None:
        receipt = self.dispatcher().dispatch(DISPATCHABLE_LEGACY_CARD, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        event = self._dispatch_event()
        step2a_keys = [
            key
            for key in event
            if key.startswith(("scope", "permission", "snapshot"))
        ]
        self.assertEqual(step2a_keys, [])
        self.assertNotIn("snapshot_dir", receipt)
        self.assertNotIn("rollback_script", receipt)

    def test_step2a_dispatch_event_records_permission_and_snapshot(self) -> None:
        source = self.home / "payload.txt"
        source.write_text("before\n", encoding="utf-8")
        card = (
            "[id] T-20261218-41\n"
            "[scope] system\n"
            "[permission] danger-full-access\n"
            f"[snapshot] {source}\n"
        )
        receipt = self.dispatcher().dispatch(card, agent="stub")
        self.assertTrue(receipt["ok"], receipt)
        event = self._dispatch_event()
        self.assertEqual(event["scope"], "system")
        self.assertEqual(event["permission"], "danger-full-access")
        self.assertTrue(event["permission_declared"])
        self.assertEqual(event["permission_admission"], "record_only")
        self.assertFalse(event["snapshot_auto_rollback"])
        self.assertTrue(Path(event["snapshot_dir"]).is_dir())
        self.assertEqual(
            receipt["rollback_script"], str(Path(event["snapshot_dir"]) / "rollback.sh")
        )
        done = [e for e in self.dispatcher().ledger.events() if e["event"] == "done"]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["snapshot_paths"], [str(source)])

    def test_enforced_dispatch_is_blocked_with_permission_not_declared(self) -> None:
        with patch("foreman_plane.runner.PERMISSION_GATE_ENFORCED", True):
            receipt = self.dispatcher().dispatch(
                "[id] T-20261218-42\n[scope] system\n干活。", agent="stub"
            )
        self.assertFalse(receipt["ok"])
        self.assertTrue(receipt["blocked"])
        self.assertEqual(receipt["reason"], "permission_not_declared")
        events = self.dispatcher().ledger.events()
        blocked = [e for e in events if e["event"] == "blocked"]
        self.assertEqual(len(blocked), 1)
        self.assertFalse(blocked[0]["permission_declared"])
        self.assertEqual(blocked[0]["permission_reason"], "high_risk_without_explicit_permission")
        self.assertFalse([e for e in events if e["event"] in ("attempt", "dispatch", "running")])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
