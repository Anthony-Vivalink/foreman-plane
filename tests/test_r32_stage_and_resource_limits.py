"""R32-FIX regression tests for R31 review §7 items 1, 2, 4 (optional) and 5.

Item 1: end-to-end stage publish of an *untrusted* large repository containing a
        real ``.git`` directory, hundreds of managed files and multi-hundred-KiB
        blobs, driven through ``stage-path`` from a grandchild without receipt fd.
Item 2: ``retry_of_op_ids`` resource ceiling — ``receipt_state()`` stays UNKNOWN
        (fail-closed) while ``Ledger.resource_error_code`` reports
        ``"ledger_resource_limit"`` with a clear reason.
Item 4: ``write tree`` pre-write receipt budget scan rejects oversized trees
        before reading file payloads, touching destinations or writing receipts.
Item 5: explicit ``stage-path --mkdir-parents`` semantics and the additive-only
        publish + ``_validate_published_manifest`` set-equality gate (a stage
        tree missing managed files must never silently publish short).

Only temporary directories are used. Production ledger, repo and venv are never
read or written by this module.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = str(ROOT / "src")
sys.path.insert(0, SRC_ROOT)

from foreman_plane import cli  # noqa: E402
from foreman_plane.config import load_config  # noqa: E402
from foreman_plane.isolation import (  # noqa: E402
    WRITER_RECEIPT_CHANNEL_MAX_BYTES,
    Isolation,
    Target,
    WriteSet,
    is_managed_rel,
)
from foreman_plane.ledger import (  # noqa: E402
    LEDGER_RESOURCE_LIMIT_ERROR_CODE,
    RETRY_OF_OP_IDS_RESOURCE_LIMIT,
    Ledger,
    LedgerRepairError,
    ReceiptState,
    WriteOutcome,
    iso,
    utcnow,
)
from foreman_plane.runner import Dispatcher, RunResult, Runner  # noqa: E402

TASK = "T-20261226-9648"
TS = "2026-12-26T10:00:00+00:00"


def _modern(event: str, op_id: str, **extra) -> dict:
    row = {
        "event": event, "task_id": TASK, "epoch": 1, "attempt_id": TASK + "-a01",
        "op_id": op_id, "actor": "foreman",
        "detail": {"op_id": op_id, "epoch": 1},
    }
    row.update(extra)
    return row


def _row(event: str, op_id: str, **extra) -> dict:
    row = {
        "event": event, "task_id": TASK, "epoch": 1,
        "attempt_id": TASK + "-a01", "commit_id": None,
        "stage": "append", "outcome": WriteOutcome.PERSISTED, "ts": TS,
        "op_id": op_id,
    }
    row.update(extra)
    return row


def _write_anchored_fixture(
    ledger_path: Path, events: list[dict], rows: list[dict],
) -> Path:
    """Write a real anchored receipt table + matching JSONL ledger (test-only)."""
    tmp_ledger = Ledger(ledger_path)
    marker = Ledger._migration_marker(len(events), 0)
    raw = json.dumps([marker, *rows], ensure_ascii=False, sort_keys=True).encode("utf-8")
    receipt_path = tmp_ledger._receipt_path()
    receipt_path.write_bytes(raw)
    tmp_ledger._sync_anchor_path().write_text(
        json.dumps({"sha256": hashlib.sha256(raw).hexdigest()}), encoding="utf-8"
    )
    ledger_path.write_text(
        "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in events),
        encoding="utf-8",
    )
    return receipt_path


class RetryOfOpIdsResourceLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.path = self.home / "ledger.jsonl"
        self.ledger = Ledger(self.path)

    def _two_row_fixture(self, retry_len: int) -> None:
        events = [_modern("note", "op-0"), _modern("note", "op-1")]
        rows = [
            _row("note", "op-0", retry_of_op_ids=["a"] * retry_len),
            _row("note", "op-1"),
        ]
        _write_anchored_fixture(self.path, events, rows)

    def test_default_limit_real_overflow_stays_unknown_and_fail_closed(self):
        self.assertEqual(RETRY_OF_OP_IDS_RESOURCE_LIMIT, 10**6)
        over = RETRY_OF_OP_IDS_RESOURCE_LIMIT + 1
        self._two_row_fixture(over)

        ledger = Ledger(self.path)  # default threshold from central constant
        self.assertEqual(ledger.receipt_state(), ReceiptState.UNKNOWN)
        self.assertEqual(ledger.resource_error_code, "ledger_resource_limit")
        self.assertEqual(LEDGER_RESOURCE_LIMIT_ERROR_CODE, "ledger_resource_limit")
        self.assertIsNotNone(ledger.resource_error_reason)
        self.assertIn(str(over), ledger.resource_error_reason)
        self.assertIn(str(RETRY_OF_OP_IDS_RESOURCE_LIMIT), ledger.resource_error_reason)
        self.assertIn("op-0", ledger.resource_error_reason)

        snap = ledger.decision_snapshot()
        self.assertEqual(snap.receipt_state, ReceiptState.UNKNOWN)
        self.assertFalse(snap.source_proven)
        self.assertEqual(snap.resource_error_code, "ledger_resource_limit")
        self.assertIsNone(snap.unreadable)
        self.assertTrue(snap.has_unproven_operation(TASK))

        # Cross-instance agreement: no in-memory-only spoofing or caching escape.
        fresh = Ledger(self.path)
        self.assertEqual(fresh.receipt_state(), ReceiptState.UNKNOWN)
        self.assertEqual(fresh.resource_error_code, "ledger_resource_limit")

        # Write-intent barrier also fails closed before touching main JSONL.
        size_before = self.path.stat().st_size
        with self.assertRaises(LedgerRepairError):
            ledger.append("note", TASK, text="must not be written")
        self.assertEqual(ledger.last_write_outcome, WriteOutcome.NOT_WRITTEN)
        self.assertEqual(self.path.stat().st_size, size_before)

    def test_custom_limit_boundary_normal_path_and_recovery(self):
        ledger = Ledger(self.path, retry_of_op_ids_limit=100)
        # Exactly at limit (100) is allowed — rule is strictly greater-than.
        self._two_row_fixture(100)
        self.assertEqual(ledger.receipt_state(), ReceiptState.OK)
        self.assertIsNone(ledger.resource_error_code)
        self.assertIsNone(ledger.resource_error_reason)
        self.assertTrue(ledger.decision_snapshot().source_proven)
        ledger.append("note", TASK, text="normal write still works")
        self.assertEqual(Ledger(self.path, retry_of_op_ids_limit=100).receipt_state(), ReceiptState.OK)

        # One above configured limit fails closed with diagnostic fields.
        self._two_row_fixture(101)
        self.assertEqual(ledger.receipt_state(), ReceiptState.UNKNOWN)
        self.assertEqual(ledger.resource_error_code, "ledger_resource_limit")
        self.assertIn("101", ledger.resource_error_reason)
        self.assertIn("limit=100", ledger.resource_error_reason)

        # Recovering the table clears diagnostics (no sticky false positive).
        self._two_row_fixture(3)
        self.assertEqual(ledger.receipt_state(), ReceiptState.OK)
        self.assertIsNone(ledger.resource_error_code)
        self.assertIsNone(ledger.resource_error_reason)

    def test_runner_lease_authority_refuses_unknown_on_resource_overflow(self):
        config = load_config({
            "FOREMAN_HOME": str(self.home / "foreman_home"),
            "FOREMAN_LEASE": "900",
            "FOREMAN_HEARTBEAT_S": "5",
        })
        home = self.home / "foreman_home"
        home.mkdir(parents=True, exist_ok=True)
        (home / "agents.json").write_text(
            json.dumps({"agents": {"writer": {"command": f'"{sys.executable}" -c "pass" {{task}}'}}}),
            encoding="utf-8",
        )
        report = home / "lease_report.md"
        card = (
            f"【id】{TASK}\n【验收】{report}::min_bytes=1\n【可写路径】{report}\n干活\n"
        )
        seen: dict = {}
        holder: dict = {}

        def fn(task: str, **kwargs) -> RunResult:
            disp = holder["disp"]
            attempt_id = str(kwargs["attempt_id"])
            epoch = int(kwargs.get("epoch") or 1)
            g0, r0, _ = disp._lease_authority(
                TASK, attempt_id, epoch, utcnow(), action="renew",
            )
            seen["before"] = (g0, r0)

            # Inject over-default-limit retry_of_op_ids into a real receipt row.
            ledger = disp.ledger
            receipt_path = ledger._receipt_path()
            table = json.loads(receipt_path.read_bytes().decode("utf-8"))
            target_idx = next(i for i, row in enumerate(table) if row.get("op_id"))
            table[target_idx]["retry_of_op_ids"] = ["x"] * (RETRY_OF_OP_IDS_RESOURCE_LIMIT + 1)
            raw = json.dumps(table, ensure_ascii=False, sort_keys=True).encode("utf-8")
            receipt_path.write_bytes(raw)
            ledger._sync_anchor_path().write_text(
                json.dumps({"sha256": hashlib.sha256(raw).hexdigest()}), encoding="utf-8"
            )

            fresh_disp = Dispatcher(config)
            g1, r1, _ = fresh_disp._lease_authority(
                TASK, attempt_id, epoch, utcnow(), action="renew",
            )
            seen["after"] = (g1, r1)
            return RunResult(exit_code=0)

        dispatcher = Dispatcher(config, runner=_CallbackBody(fn))
        holder["disp"] = dispatcher
        refused_exc = None
        receipt = None
        try:
            receipt = dispatcher.dispatch(card, agent="writer", workdir=str(home))
        except LedgerRepairError as exc:
            refused_exc = exc

        self.assertEqual(seen.get("before", [None])[0], True, seen)
        self.assertEqual(seen.get("after"), (False, "unknown_state"), seen)
        fresh = Ledger(Path(config.ledger_path))
        self.assertEqual(fresh.receipt_state(), ReceiptState.UNKNOWN)
        self.assertEqual(fresh.resource_error_code, "ledger_resource_limit")
        # Runner post-body ledger/commit writes are also fail-closed on UNKNOWN.
        self.assertTrue(
            refused_exc is not None or (receipt or {}).get("commit") != "published",
            (refused_exc, receipt),
        )
        # No unproven terminal done event may be committed to the main ledger.
        done_events = [
            e for e in fresh.events(strict=True)
            if e.get("event") == "done" and e.get("task_id") == TASK
        ]
        self.assertEqual(done_events, [])


class WriteTreeBudgetPreScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.src = self.dir / "src"
        self.src.mkdir()
        for i in range(5):
            (self.src / f"f{i}.py").write_bytes(f"VALUE = {i}\n".encode("utf-8"))
        # Unmanaged files must not count toward the budget.
        for i in range(10):
            (self.src / f"ignored{i}.pyc").write_bytes(b"\x00" * 10)
        self.dst = self.dir / "dst"

    def _call_tree(self, channel) -> tuple[int, str]:
        err = io.StringIO()
        fd_env = {"FOREMAN_WRITE_RECEIPT_FD": str(channel.fileno())}
        with mock.patch.dict(os.environ, fd_env):
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                rc = cli.main(["write", "tree", str(self.src), str(self.dst)])
        return rc, err.getvalue()

    def test_pre_scan_oversized_fails_before_destination_or_receipt(self):
        with tempfile.TemporaryFile() as channel:
            # 5 managed files * 250B = 1250B > 1000B budget.
            with mock.patch.object(cli, "WRITER_RECEIPT_CHANNEL_MAX_BYTES", 1000):
                rc, err = self._call_tree(channel)
            self.assertEqual(rc, cli.EXIT_ERROR)
            self.assertIn("oversized", err)
            self.assertIn("stage-path", err)
            self.assertFalse(self.dst.exists(), "destination created on pre-scan failure")
            channel.seek(0, os.SEEK_END)
            self.assertEqual(channel.tell(), 0, "receipt bytes emitted on pre-scan failure")

    def test_pre_scan_under_budget_writes_all_files_with_valid_receipts(self):
        self.assertEqual(WRITER_RECEIPT_CHANNEL_MAX_BYTES, 4 * 1024 * 1024)
        self.assertEqual(cli.WRITE_TREE_RECEIPT_EST_BYTES_PER_FILE, 250)
        with tempfile.TemporaryFile() as channel:
            rc, err = self._call_tree(channel)
            self.assertEqual(rc, cli.EXIT_OK, err)
            channel.seek(0)
            lines = [json.loads(line) for line in channel.read().splitlines() if line.strip()]
        self.assertEqual(len(lines), 5)
        for i in range(5):
            target = self.dst / f"f{i}.py"
            self.assertEqual(target.read_bytes(), f"VALUE = {i}\n".encode("utf-8"))
            rec = next(r for r in lines if r["path"] == str(target))
            self.assertEqual(rec["sha256"], hashlib.sha256(target.read_bytes()).hexdigest())


class StagePathMkdirParentsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.attempt = self.dir / "attempt"
        self.attempt.mkdir()
        self.final = self.dir / "prod" / "deep" / "tree" / "out.md"

    def _call(self, argv: list[str], env: dict | None = None):
        out, err = io.StringIO(), io.StringIO()
        environ = {k: v for k, v in os.environ.items()
                   if k not in ("FOREMAN_ATTEMPT_DIR", "FOREMAN_WRITE_RECEIPT_FD")}
        environ.update(env or {})
        with mock.patch.dict(os.environ, environ, clear=True):
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(["stage-path", *argv])
        return rc, out.getvalue().strip(), err.getvalue()

    def test_without_flag_creates_nothing_and_with_flag_only_staged_parent(self):
        rc, out, err = self._call(
            [str(self.final)], env={"FOREMAN_ATTEMPT_DIR": str(self.attempt)},
        )
        self.assertEqual(rc, 0, err)
        staged_plain = Path(out)
        self.assertFalse(staged_plain.parent.exists())

        rc, out, err = self._call(
            [str(self.final), "--mkdir-parents", "--json"],
            env={"FOREMAN_ATTEMPT_DIR": str(self.attempt)},
        )
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        staged = Path(payload["staged"])
        self.assertEqual(staged, staged_plain)
        self.assertTrue(staged.is_relative_to(self.attempt.resolve()))
        self.assertTrue(staged.parent.is_dir())
        self.assertFalse(staged.exists(), "mkdir-parents must not create the target file")
        self.assertFalse(self.final.exists(), "final file touched")
        self.assertFalse((self.dir / "prod").exists(), "final directory tree touched")

    def test_directory_final_mkdir_parents_creates_parent_not_target_dir(self):
        final_dir = self.dir / "prod2" / "pkg_dir"
        rc, out, err = self._call(
            [str(final_dir), "--mkdir-parents"],
            env={"FOREMAN_ATTEMPT_DIR": str(self.attempt)},
        )
        self.assertEqual(rc, 0, err)
        staged = Path(out)
        self.assertTrue(staged.parent.is_dir())
        self.assertFalse(staged.exists())
        self.assertFalse(final_dir.parent.exists())

    def test_attempt_dir_flag_precedence_and_relative_escape_contained(self):
        attempt_b = self.dir / "attempt_b"
        attempt_b.mkdir()
        rc, out, err = self._call(
            [str(self.final), "--attempt-dir", str(attempt_b), "--mkdir-parents"],
            env={"FOREMAN_ATTEMPT_DIR": str(self.attempt)},
        )
        self.assertEqual(rc, 0, err)
        staged = Path(out)
        self.assertTrue(staged.is_relative_to(attempt_b.resolve()))
        self.assertTrue(staged.parent.is_dir())
        # Nothing staged was created inside the env attempt dir.
        self.assertFalse(any(self.attempt.iterdir()))

        rc, out, err = self._call(
            ["../../outside/sub/report.md", "--mkdir-parents"],
            env={"FOREMAN_ATTEMPT_DIR": str(attempt_b)},
        )
        self.assertEqual(rc, 0, err)
        staged_rel = Path(out)
        self.assertTrue(staged_rel.resolve().is_relative_to(attempt_b.resolve()))
        self.assertIn("_stage", staged_rel.parts)
        self.assertTrue(staged_rel.parent.is_dir())
        self.assertFalse((self.dir / "outside").exists())


class _CallbackBody:
    """Minimal in-process runner body for dispatch E2E tests."""

    def __init__(self, fn):
        self._fn = fn

    def run(self, task, **kwargs) -> RunResult:
        return self._fn(task, **kwargs)


class UntrustedStagePublishAndManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.production = self.home / "production"
        self.source = self.production / "repo"
        self.source.mkdir(parents=True)
        self.report = self.production / "outbox" / "report.md"
        self.report.parent.mkdir(parents=True)
        self.report.write_text("OLD\n", encoding="utf-8")
        self.config = load_config({
            "FOREMAN_HOME": str(self.home / "foreman_home"),
            "FOREMAN_LEASE": "900",
            "FOREMAN_HEARTBEAT_S": "5",
        })
        self.ledger = Ledger(self.config.ledger_path)
        (self.home / "foreman_home" / "agents.json").parent.mkdir(parents=True, exist_ok=True)
        (self.home / "foreman_home" / "agents.json").write_text(
            json.dumps({"agents": {"writer": {"command": f'"{sys.executable}" -c "pass" {{task}}'}}}),
            encoding="utf-8",
        )

    def _card(self, task_id: str = TASK) -> str:
        return "\n".join([
            "【scope】system",
            "【permission】danger-full-access",
            f"【id】{task_id}",
            f"【验收】{self.report}::contains=GOOD",
            f"【可写路径】{self.source}",
            f"【可写路径】{self.report}",
            "干活。",
        ]) + "\n"

    @staticmethod
    def _write_stage_report_from_task(task: str, content: str = "GOOD\n") -> None:
        for line in (task or "").splitlines():
            s = line.strip()
            if s.startswith("【验收】"):
                target = Path(s[len("【验收】"):].strip().split("::")[0].strip())
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                return
        raise AssertionError("acceptance path missing from task text")

    def _make_source_untrusted(self) -> dict:
        """Generation 1 dirties one child of self.source without receipts."""
        def fn1(task: str, **kwargs) -> RunResult:
            self._write_stage_report_from_task(task)
            (self.source / "keep.py").write_bytes(b"STOLEN_UNPROVEN\n")
            return RunResult(exit_code=0, stdout="", stderr="")

        dispatcher1 = Dispatcher(self.config, runner=_CallbackBody(fn1))
        r1 = dispatcher1.dispatch(self._card(), agent="writer", workdir=str(self.home))
        self.assertNotEqual(r1.get("commit"), "published", r1.get("commit_reason"))
        unproven = [e for e in self.ledger.events(TASK) if e.get("event") == "final_unproven"]
        self.assertTrue(unproven, "generation 1 must record an unproven baseline mark")
        return r1

    def _run_git(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-c", "gc.auto=0", "-c", "user.name=r32",
             "-c", "user.email=r32@example.test", *args],
            cwd=str(cwd), check=True, capture_output=True, text=True,
        )

    def test_untrusted_large_git_repo_full_stage_publish_via_stage_path(self):
        # 1. Build a large realistic repo: 240 source files, 3x600KiB blobs,
        #    real .git repo with hundreds of loose objects, plus __pycache__.
        for pkg in range(12):
            (self.source / f"pkg{pkg}").mkdir(parents=True)
            for idx in range(20):
                (self.source / f"pkg{pkg}" / f"mod{idx:02d}.py").write_text(
                    f"# module {pkg}.{idx}\nVALUE = {pkg * 100 + idx}\n" + "x = 1\n" * 20,
                    encoding="utf-8",
                )
        (self.source / "assets").mkdir()
        for b in range(3):
            (self.source / f"assets/blob{b}.bin").write_bytes(bytes([b]) * (600 * 1024))
        (self.source / "pkg0" / "__pycache__").mkdir()
        (self.source / "pkg0" / "__pycache__" / "mod0.cpython-310.pyc").write_bytes(b"\x00pyc")
        self._run_git(self.source, "init", "-q")
        self._run_git(self.source, "add", "-A")
        self._run_git(self.source, "commit", "-qm", "baseline-commit")
        git_files = [p for p in (self.source / ".git").rglob("*") if p.is_file()]
        self.assertGreater(len(git_files), 100, "expected real loose .git objects")

        ref_repo = self.home / "ref_repo"
        shutil.copytree(self.source, ref_repo)
        ref_managed = {
            str(p.relative_to(ref_repo)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in ref_repo.rglob("*")
            if p.is_file() and is_managed_rel(str(p.relative_to(ref_repo)))
        }
        self.assertGreater(len(ref_managed), 400)

        # 2. Generation 1 leaves keep.py unproven -> whole dir target untrusted.
        (self.source / "keep.py").write_bytes(b"KEEP_ORIGINAL\n")
        self._run_git(self.source, "add", "keep.py")
        self._run_git(self.source, "commit", "-qm", "add-keep")
        def _writable_copy(src: str, dst: str) -> str:
            # Loose git objects in ref_repo are 0444; make an existing copy
            # owner-writable before copy2 overwrites it (non-root runners).
            if os.path.exists(dst):
                os.chmod(dst, 0o600)
            return shutil.copy2(src, dst)

        shutil.copytree(
            self.source, ref_repo, dirs_exist_ok=True, copy_function=_writable_copy
        )
        self._make_source_untrusted()
        self.assertEqual((self.source / "keep.py").read_bytes(), b"STOLEN_UNPROVEN\n")

        # 3. Generation 2: body spawns grandchild with pass_fds=() (no receipt fd),
        #    which resolves addresses via CLI `stage-path` and self-produces the
        #    full tree in stage including .git, then commits with gc.auto=0.
        sentinel = self.production / "unrelated_sentinel.txt"
        sentinel.write_text("DO NOT TOUCH", encoding="utf-8")
        captured: dict = {}
        orig_publish = Isolation.publish

        def spy_publish(iso_self, *a, **kw):
            result = orig_publish(iso_self, *a, **kw)
            captured["manifest"] = dict(iso_self.published_manifest or {})
            captured["errors"] = list(iso_self.publish_errors or [])
            return result

        ref_str = str(ref_repo)
        src_final_str = str(self.source)
        rep_final_str = str(self.report)

        def fn2(task: str, **kwargs) -> RunResult:
            attempt_dir = str(kwargs.get("attempt_dir") or self.home)
            grandchild = (
                "import json, os, shutil, subprocess, sys\n"
                "from pathlib import Path\n"
                f"SRC = {SRC_ROOT!r}\n"
                f"ATTEMPT = {attempt_dir!r}\n"
                f"REF = Path({ref_str!r})\n"
                f"FINAL_SRC = {src_final_str!r}\n"
                f"FINAL_REP = {rep_final_str!r}\n"
                "env = dict(os.environ, PYTHONPATH=SRC, FOREMAN_ATTEMPT_DIR=ATTEMPT, FOREMAN_WRITE_RECEIPT_FD='93')\n"
                "cli = [sys.executable, '-m', 'foreman_plane.cli']\n"
                "def stage(final):\n"
                "    p = subprocess.run(cli + ['stage-path', final, '--attempt-dir', ATTEMPT, '--json'], env=env, capture_output=True, text=True, check=True)\n"
                "    return Path(json.loads(p.stdout)['staged'])\n"
                # Emitter direct write is still refused (fd 93 closed in grandchild).
                f"rc_direct = subprocess.run(cli + ['write', 'file', FINAL_REP, FINAL_REP], env=env, capture_output=True, text=True).returncode\n"
                "assert rc_direct == 1, rc_direct\n"
                "s_repo = stage(FINAL_SRC)\n"
                "s_rep = stage(FINAL_REP)\n"
                # Untrusted directory must NOT have been seeded by plane.
                "assert not (s_repo / 'keep.py').exists(), 'untrusted repo unexpectedly seeded'\n"
                "assert not (s_repo / '.git' / 'HEAD').exists(), 'untrusted .git unexpectedly seeded'\n"
                "shutil.copytree(str(REF), str(s_repo))\n"
                "(s_repo / 'keep.py').write_bytes(b'KEEP_R32_PRODUCED\\n')\n"
                "(s_repo / 'pkg0' / 'mod00.py').write_text('# r32 changed\\nVALUE = 999\\n')\n"
                "(s_repo / 'added_r32.py').write_text('ADDED_R32 = True\\n')\n"
                "(s_repo / 'assets' / 'blob0.bin').write_bytes(b'\\xab' * (600 * 1024 + 7))\n"
                # Real git commit inside stage .git with gc.auto=0 (no loose-object pack drift).
                "subprocess.run(['git', '-c', 'gc.auto=0', '-c', 'user.name=r32', '-c', 'user.email=r32@example.test', 'add', '-A'], cwd=str(s_repo), check=True)\n"
                "subprocess.run(['git', '-c', 'gc.auto=0', '-c', 'user.name=r32', '-c', 'user.email=r32@example.test', 'commit', '-qm', 'r32-e2e-sim-commit'], cwd=str(s_repo), check=True)\n"
                # Unmanaged cache created after commit: must not be published.
                "pcache = s_repo / 'pkg1' / '__pycache__'\n"
                "pcache.mkdir(parents=True, exist_ok=True)\n"
                "(pcache / 'only_in_stage.pyc').write_bytes(b'\\x00cache')\n"
                "s_rep.parent.mkdir(parents=True, exist_ok=True)\n"
                "s_rep.write_bytes(b'GOOD\\n')\n"
            )
            body_code = (
                "import os, subprocess, sys\n"
                f"p = subprocess.run([sys.executable, '-c', {grandchild!r}], "
                "env=dict(os.environ), pass_fds=(), capture_output=True, text=True)\n"
                "sys.stderr.write(p.stderr)\n"
                "raise SystemExit(p.returncode)\n"
            )
            p = subprocess.run(
                [sys.executable, "-c", body_code],
                capture_output=True, text=True,
            )
            captured["body_rc"] = p.returncode
            captured["body_stderr"] = p.stderr
            return RunResult(exit_code=p.returncode, stdout=p.stdout, stderr=p.stderr)

        dispatcher2 = Dispatcher(self.config, runner=_CallbackBody(fn2))
        with mock.patch.object(Isolation, "publish", spy_publish):
            receipt2 = dispatcher2.dispatch(self._card(), agent="writer", workdir=str(self.home))

        self.assertEqual(
            receipt2.get("verdict"), "pass",
            (receipt2.get("commit_reason"), receipt2.get("acceptance_reason"),
             captured.get("body_rc"), captured.get("body_stderr")),
        )
        self.assertEqual(receipt2.get("commit"), "published", receipt2.get("publish_errors"))
        self.assertTrue(receipt2.get("acceptance_ok"))
        self.assertIn(str(self.source), receipt2.get("untrusted_targets") or {})
        self.assertEqual(captured.get("errors"), [])

        # Final landed completely: every stage managed file matches, manifest valid.
        manifest = captured["manifest"]
        self.assertIn(str(self.source), manifest)
        runner = Dispatcher(self.config)
        problems = runner._validate_published_manifest(manifest)
        self.assertEqual(problems, [], f"published manifest mismatch: {problems[:10]}")
        self.assertEqual(
            Isolation._tree_manifest(Path(self.source)),
            manifest[str(self.source)]["files"],
        )
        self.assertEqual((self.source / "keep.py").read_bytes(), b"KEEP_R32_PRODUCED\n")
        self.assertEqual((self.source / "pkg0/mod00.py").read_text(), "# r32 changed\nVALUE = 999\n")
        self.assertTrue((self.source / "added_r32.py").is_file())
        self.assertEqual((self.source / "assets/blob0.bin").read_bytes(), b"\xab" * (600 * 1024 + 7))
        self.assertEqual((self.source / "assets/blob1.bin").read_bytes(), b"\x01" * (600 * 1024))
        # 200+ original pkg files and .git objects all survived.
        for pkg in range(12):
            for idx in range(20):
                rel = f"pkg{pkg}/mod{idx:02d}.py"
                if rel == "pkg0/mod00.py":
                    continue
                self.assertTrue((self.source / rel).is_file(), rel)
        # Published .git is a valid git repository at the stage commit.
        log = subprocess.run(
            ["git", "log", "-1", "--format=%s"], cwd=str(self.source),
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(log, "r32-e2e-sim-commit")
        self.assertEqual(self.report.read_bytes(), b"GOOD\n")
        # __pycache__ files were NOT published (unmanaged excluded).
        self.assertFalse((self.source / "pkg1" / "__pycache__" / "only_in_stage.pyc").exists())
        # No escape outside declared targets.
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "DO NOT TOUCH")
        classes = [c.get("class") for c in receipt2.get("change_classification") or []]
        self.assertNotIn("unattributed", classes)

    def test_validate_published_manifest_rejects_missing_and_extra_managed_files(self):
        cfg = load_config({
            "FOREMAN_HOME": str(self.home / "runner_home"),
            "FOREMAN_LEASE": "900",
            "FOREMAN_HEARTBEAT_S": "5",
        })
        runner = Dispatcher(cfg)
        d = self.production / "final_manifest_dir"
        d.mkdir(parents=True)
        (d / "present.py").write_bytes(b"A\n")
        (d / "missing.py").unlink(missing_ok=True)
        manifest = {
            str(d): {
                "kind": "dir", "exists": True,
                "files": {
                    "present.py": hashlib.sha256(b"A\n").hexdigest(),
                    "missing.py": hashlib.sha256(b"B\n").hexdigest(),
                },
                "excluded": [],
            }
        }
        problems = runner._validate_published_manifest(manifest)
        self.assertIn(str(d / "missing.py"), problems)

        # Extra managed file in live final not in manifest is rejected too.
        full_manifest = {
            str(d): {
                "kind": "dir", "exists": True,
                "files": {"present.py": hashlib.sha256(b"A\n").hexdigest()},
                "excluded": [],
            }
        }
        self.assertEqual(runner._validate_published_manifest(full_manifest), [])
        (d / "extra_managed.py").write_bytes(b"C\n")
        problems_extra = runner._validate_published_manifest(full_manifest)
        self.assertIn(str(d / "extra_managed.py"), problems_extra)

        # Unmanaged __pycache__ / .bak- files are excluded and never cause mismatch.
        (d / "extra_managed.py").unlink()
        (d / "old.py.bak-r31").write_bytes(b"BAK")
        (d / "__pycache__").mkdir()
        (d / "__pycache__" / "present.cpython-310.pyc").write_bytes(b"\x00")
        self.assertEqual(runner._validate_published_manifest(full_manifest), [])

    def test_publish_only_adds_and_manifest_gate_rejects_leftover_extra_file(self):
        final_dir = self.production / "final_add_only"
        final_dir.mkdir(parents=True)
        (final_dir / "keep.py").write_bytes(b"OLD\n")
        (final_dir / "stale.py").write_bytes(b"STALE_IN_FINAL\n")

        attempt = self.home / "direct_attempt"
        staged = attempt / "_stage" / "repo"
        staged.mkdir(parents=True)
        (staged / "keep.py").write_bytes(b"NEW\n")
        (staged / "new.py").write_bytes(b"ADDED\n")

        target = Target(
            literal=str(final_dir), relative=False, final=str(final_dir),
            key=str(final_dir), staged=str(staged), declared=True, scope=True,
        )
        write_set = WriteSet(targets=(target,))
        iso = Isolation(attempt)
        published = iso.publish(write_set, seeded={})
        self.assertEqual(iso.publish_errors, [])
        self.assertTrue(published)
        # publish is additive-only: stale.py in final was NOT deleted.
        self.assertTrue((final_dir / "stale.py").is_file())
        self.assertEqual((final_dir / "keep.py").read_bytes(), b"NEW\n")
        # ...and the manifest built from stage only lists stage files.
        self.assertNotIn("stale.py", iso.published_manifest[str(final_dir)]["files"])

        cfg = load_config({
            "FOREMAN_HOME": str(self.home / "runner_home2"),
            "FOREMAN_LEASE": "900",
            "FOREMAN_HEARTBEAT_S": "5",
        })
        problems = Dispatcher(cfg)._validate_published_manifest(iso.published_manifest)
        self.assertTrue(problems, "set inequality after additive publish must be refused")
        self.assertIn(str(final_dir / "stale.py"), problems)

    def test_full_dispatch_stage_missing_managed_file_is_not_silently_published(self):
        (self.source / "keep.py").write_bytes(b"KEEP_BASE\n")
        (self.source / "stale.py").write_bytes(b"STALE_BASE\n")
        self._make_source_untrusted()

        def fn2(task: str, **kwargs) -> RunResult:
            for line in task.splitlines():
                s = line.strip()
                if s.startswith("【可写路径】"):
                    p = Path(s[len("【可写路径】"):].strip())
                    if p.name == "repo":
                        p.mkdir(parents=True, exist_ok=True)
                        (p / "keep.py").write_bytes(b"KEEP_STAGE_ONLY\n")
                        # Note: stale.py deliberately omitted from stage tree.
            self._write_stage_report_from_task(task)
            return RunResult(exit_code=0, stdout="", stderr="")

        dispatcher2 = Dispatcher(self.config, runner=_CallbackBody(fn2))
        receipt2 = dispatcher2.dispatch(self._card(), agent="writer", workdir=str(self.home))
        self.assertEqual(receipt2.get("commit"), "failed", receipt2.get("commit_reason"))
        self.assertEqual(receipt2.get("commit_reason"), "observe_mismatch")
        self.assertNotEqual(receipt2.get("verdict"), "pass")
        self.assertFalse(receipt2.get("acceptance_ok"))
        mismatches = [
            item for item in (receipt2.get("observed") or [])
            if item.get("final") == str(self.source)
        ]
        self.assertTrue(mismatches and mismatches[0].get("mismatch") is True)


if __name__ == "__main__":
    unittest.main()
