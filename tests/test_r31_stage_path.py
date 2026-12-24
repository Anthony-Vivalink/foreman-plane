"""R31-FIX: stage-path CLI, fd chain probe, and Path B stage fallback E2E.

Context: codebuddy CLI's Bash tool shell inherits FOREMAN_WRITE_RECEIPT_FD=3
in env but fd 3 is closed (wrapper and codebuddy main process both keep fd 3
open; the drop happens when codebuddy spawns its tool shell with stdio 0/1/2).
`foreman-plane write` preflight therefore (correctly) refuses with rc=1.

Path B fallback closes the gap without opening any receipt-free direct write:
agents write deliverables to `foreman-plane stage-path <final>` (or the card's
rewritten stage paths) and plane publishes via the normal stage commit.
"""

from __future__ import annotations

import io
import json
import os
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
sys.path.insert(0, str(ROOT / "tests"))

import test_r25_authorized_direct_directories as tree_case  # noqa: E402
from foreman_plane import cli  # noqa: E402
from foreman_plane.isolation import staged_path_for  # noqa: E402
from foreman_plane.runner import Dispatcher, Runner  # noqa: E402

PROBE = ROOT / "scripts" / "check_receipt_fd_chain.py"


class StagePathUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.attempt = self.dir / "attempt"
        self.attempt.mkdir()
        self.final = self.dir / "final" / "out.md"

    def _call(self, argv: list[str], env: dict[str, str] | None = None):
        out, err = io.StringIO(), io.StringIO()
        environ = {k: v for k, v in os.environ.items() if k != "FOREMAN_ATTEMPT_DIR"}
        environ.update(env or {})
        with mock.patch.dict(os.environ, environ, clear=True):
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(["stage-path", *argv])
        return rc, out.getvalue().strip(), err.getvalue()

    def test_absolute_matches_staged_path_for_and_never_touches_final(self):
        rc, out, err = self._call(
            [str(self.final), "--attempt-dir", str(self.attempt)],
            env={"FOREMAN_WRITE_RECEIPT_FD": "93"},
        )
        self.assertEqual(rc, 0, err)
        expected = staged_path_for(
            self.attempt, str(self.final), str(self.final), False,
        )
        self.assertEqual(out, str(Path(expected).resolve()))
        self.assertFalse(self.final.exists())

    def test_env_attempt_dir_and_json_and_mkdir_parents(self):
        rc, out, _ = self._call(
            [str(self.final), "--json", "--mkdir-parents"],
            env={"FOREMAN_ATTEMPT_DIR": str(self.attempt)},
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["final"], str(self.final))
        staged = Path(payload["staged"])
        self.assertTrue(staged.is_relative_to(self.attempt))
        self.assertTrue(staged.parent.is_dir())
        self.assertFalse(staged.exists())
        self.assertFalse(self.final.exists())

    def test_relative_and_traversal_stay_inside_stage(self):
        rc, out, _ = self._call(
            ["sub/report.md"], env={"FOREMAN_ATTEMPT_DIR": str(self.attempt)},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out, str(self.attempt / "sub" / "report.md"))

        rc, out, _ = self._call(
            ["../escape.md", "--mkdir-parents"],
            env={"FOREMAN_ATTEMPT_DIR": str(self.attempt)},
        )
        self.assertEqual(rc, 0)
        self.assertTrue(Path(out).resolve().is_relative_to(self.attempt.resolve()))
        self.assertFalse((self.dir / "escape.md").exists())

    def test_missing_attempt_dir_fails_closed(self):
        rc, _out, err = self._call([str(self.final)], env={})
        self.assertEqual(rc, cli.EXIT_ERROR)
        self.assertIn("stage_path_error", err)
        self.assertFalse(self.final.exists())


class FdChainProbeTests(unittest.TestCase):
    def _run_probe(self, code: str, pass_fd: int | None = None):
        fd_env = str(pass_fd) if pass_fd is not None else "93"
        env = dict(os.environ, FOREMAN_WRITE_RECEIPT_FD=fd_env)
        kwargs = {"capture_output": True, "text": True, "env": env, "check": True}
        if pass_fd is not None:
            kwargs["pass_fds"] = (pass_fd,)
        p = subprocess.run(
            [sys.executable, str(PROBE), "--json"], **kwargs,
        )
        return json.loads(p.stdout)

    def test_probe_open_with_pass_fds_and_closed_without(self):
        r, w = os.pipe()
        try:
            opened = self._run_probe("", pass_fd=w)
            self.assertTrue(opened["fd_open"])
            closed = self._run_probe("", pass_fd=None)
            self.assertFalse(closed["fd_open"])
            self.assertIn("stage-path", closed["hint"])
        finally:
            os.close(r)
            os.close(w)

    def test_two_hop_spawn_drops_fd_like_codebuddy_tool_shell(self):
        """Level 1 (wrapper/CLI) gets pass_fds; level 2 (tool shell) does not."""
        r, w = os.pipe()
        try:
            hop1 = (
                "import json,os,subprocess,sys; "
                f"env = dict(os.environ, FOREMAN_WRITE_RECEIPT_FD={str(w)!r}); "
                "inner = subprocess.run([sys.executable, "
                f"{str(PROBE)!r}" + ", '--json'], capture_output=True, text=True, env=env, check=True); "
                "print(inner.stdout)"
            )
            env = dict(os.environ, FOREMAN_WRITE_RECEIPT_FD=str(w))
            p1 = subprocess.run(
                [sys.executable, "-c", hop1], capture_output=True, text=True,
                env=env, pass_fds=(w,), check=True,
            )
            data = json.loads(p1.stdout)
            self.assertFalse(data["fd_open"])
            # Parent (hop1) still holds the fd open; the drop happened on spawn of level 2.
            self.assertTrue(data["ancestors"][0]["fd_open"])
        finally:
            os.close(r)
            os.close(w)


class PathBStageFallbackDispatchTests(tree_case._Case):
    """Simulate a CLI body whose grandchild tool shell lost the receipt fd."""

    def _run_body(self, body_python: str):
        script = self.home / "r31_body.py"
        script.write_text(
            "import sys\n"
            f"sys.path.insert(0, {SRC_ROOT!r})\n"
            "import json, os, shutil, subprocess\n"
            + body_python,
            encoding="utf-8",
        )
        (self.home / "agents.json").write_text(
            json.dumps({"agents": {"writer": {"command": f'"{sys.executable}" "{script}" {{task}}'}}}),
            encoding="utf-8",
        )
        from foreman_plane.config import load_config
        config = load_config({
            "FOREMAN_HOME": str(self.home),
            "FOREMAN_LEASE": "900",
            "FOREMAN_HEARTBEAT_S": "5",
        })
        dispatcher = Dispatcher(config, runner=Runner(config, agent="writer"))
        return dispatcher, dispatcher.dispatch(self.card(), agent="writer", workdir=str(self.home))

    def test_grandchild_without_fd_uses_stage_path_and_publishes(self):
        # Grandchild = simulated codebuddy tool shell: inherits env but pass_fds=().
        grandchild = (
            "import json, os, shutil, subprocess, sys\n"
            "from pathlib import Path\n"
            "cli = [sys.executable, '-m', 'foreman_plane.cli']\n"
            "env = dict(os.environ, PYTHONPATH=" + repr(SRC_ROOT) + ")\n"
            "def stage(final):\n"
            "    p = subprocess.run(cli + ['stage-path', final, '--json'], env=env, capture_output=True, text=True, check=True)\n"
            "    return json.loads(p.stdout)['staged']\n"
            # 1. emitter write must fail closed before touching final
            "src_report = Path(" + repr(str(self.report) + ".src") + ")\n"
            "src_report.write_bytes(b'GOOD\\n')\n"
            "rc_write = subprocess.run(cli + ['write', 'file', str(src_report), " + repr(str(self.report)) + "], env=env, capture_output=True, text=True).returncode\n"
            "assert rc_write == 1, rc_write\n"
            "assert Path(" + repr(str(self.report)) + ").read_bytes() == b'OLD\\n'\n"
            # 2. Path B via stage-path: write ONLY to staged addresses
            "rep_stage = Path(stage(" + repr(str(self.report)) + "))\n"
            "rep_stage.parent.mkdir(parents=True, exist_ok=True)\n"
            "rep_stage.write_bytes(b'GOOD\\n')\n"
            "src_stage = Path(stage(" + repr(str(self.source)) + "))\n"
            "(src_stage / 'old.py').write_text('NEW = True\\n')\n"
            "(src_stage / 'added.py').write_text('ADDED = True\\n')\n"
            "venv_stage = Path(stage(" + repr(str(self.venv)) + "))\n"
            "(venv_stage / 'synced.py').write_text('SYNCED = True\\n')\n"
        )
        body = (
            "code = " + repr(grandchild) + "\n"
            "p = subprocess.run([sys.executable, '-c', code], env=dict(os.environ), pass_fds=(), check=True)\n"
        )
        _dispatcher, receipt = self._run_body(body)
        self.assertEqual(receipt.get("verdict"), "pass", receipt.get("commit_reason"))
        self.assertEqual(receipt.get("commit"), "published", receipt)
        self.assertTrue(receipt.get("acceptance_ok"), receipt.get("acceptance_reason"))
        self.assertEqual(self.report.read_text(encoding="utf-8"), "GOOD\n")
        self.assertEqual((self.source / "old.py").read_text(encoding="utf-8"), "NEW = True\n")
        self.assertEqual((self.source / "added.py").read_text(encoding="utf-8"), "ADDED = True\n")
        self.assertEqual((self.venv / "synced.py").read_text(encoding="utf-8"), "SYNCED = True\n")
        classes = [c.get("class") for c in receipt.get("change_classification") or []]
        self.assertNotIn("unattributed", classes)
        self.assertNotIn("authorized_direct_write", classes)


if __name__ == "__main__":
    unittest.main()
