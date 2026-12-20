"""Release lifecycle and in-flight protection (R4-FIX, batch A).

Covers what the review
(``arch_review_gpt_astra_r3_20261220.md`` §三, §七 item 1) found in the
production plane:

* **the incident of T-20261221-9649** — the broken release was moved to
  ``releases/_invalid/`` while the order was still running; the running
  order lost its pinned ``files/run_task_sh`` and died in the finalize
  (``No such file or directory`` → ``foreman_verdict: command not
  found``).  A published release is therefore **never removed** by a
  rebuild any more, and the quarantine **refuses to move** a release
  that is still in flight;
* **"forbid new references" and "move/recycle" are two different
  things** — the invalidation marker lives *outside* the read-only
  release directory, so it can be written without touching the files an
  in-flight attempt is using;
* **a manifest that is consistent with itself is not complete** — the
  verification walks the *expected* set of the build plan, the files
  that are physically present and the labels the caller demands;
* **a release has to work** — the import, the model routing, the reject
  path and the finalize are probed against the published copies; a
  release that fails a probe is marked and never used.

Only temporary directories are used — the production releases, the
ledger and the final-number directory are never touched.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane import release_probes  # noqa: E402
from foreman_plane.release_pin import (  # noqa: E402
    ReleaseError,
    ReleaseSource,
    build_release,
    clear_invalidation,
    invalidate_release,
    invalidation_reason,
    load_release,
    quarantine_release,
    release_holders,
    resolve_release,
    verify_release,
)


def _force_rmtree(path: Path) -> None:
    """Remove a tree whose directories are read-only (the releases are)."""
    for child in sorted(path.rglob("*"), reverse=True):
        try:
            os.chmod(child, 0o755)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)


class ReleaseFlowTests(unittest.TestCase):
    """The release keeps the running order alive and refuses to be wrong."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="r4-release-"))
        self.live = self.tmp / "live"
        self.live.mkdir()
        self.wrapper = self.live / "run_cli_agent.sh"
        self.wrapper.write_text(
            "#!/bin/bash\nHELPER=" + str(self.live / "helper.sh") + "\n"
            'source "$HELPER"\necho run\n',
            encoding="utf-8",
        )
        os.chmod(self.wrapper, 0o755)
        self.helper = self.live / "helper.sh"
        self.helper.write_text("#!/bin/bash\necho helper\n", encoding="utf-8")
        os.chmod(self.helper, 0o755)
        self.package = self.tmp / "pkg"
        self.package.mkdir()
        (self.package / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.releases = self.tmp / "releases"
        self.sources = [
            ReleaseSource(label="wrapper", path=str(self.wrapper), executable=True),
            ReleaseSource(label="helper", path=str(self.helper), executable=True),
        ]
        self.package_source = ReleaseSource(
            label="run_package", path=str(self.package), kind="dir"
        )

    def tearDown(self) -> None:
        _force_rmtree(self.tmp)

    # -- helpers ------------------------------------------------------
    def _build(self, **kwargs):
        return build_release(
            self.releases,
            self.sources,
            package=self.package_source,
            rewrite_paths=True,
            **kwargs,
        )

    # -- the 9649 incident -------------------------------------------
    def test_a_broken_release_is_not_removed_by_a_rebuild(self) -> None:
        """The rebuild must not take the files of a running order away."""
        release = self._build()
        pinned = release.root / "files" / "run_task.sh"
        # make the published copy unverifiable (a broken digest)
        manifest_path = release.root / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][0]["sha256"] = "0" * 64
        os.chmod(manifest_path, 0o644)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        with self.assertRaises(ReleaseError) as ctx:
            self._build()
        self.assertIn("release_corrupt", str(ctx.exception))
        # the directory of the published release is still there
        self.assertTrue(release.root.is_dir())
        self.assertTrue((release.root / "files").is_dir())

    def test_an_in_flight_release_keeps_its_path(self) -> None:
        """The quarantine must not move a release an attempt is running on."""
        release = self._build()
        pinned_wrapper = Path(release.path_for("wrapper"))
        events = [
            {
                "event": "dispatch",
                "attempt_id": "a1",
                "exec_release": {"release_id": release.release_id},
            }
        ]
        holders = release_holders(events, release.release_id)
        self.assertEqual(holders, ["a1"])

        report = quarantine_release(
            self.releases, release.release_id, reason="broken", in_flight=True
        )
        self.assertTrue(report["kept"])
        self.assertFalse(report["moved"])
        # the old order can still read its pinned files
        self.assertTrue(pinned_wrapper.is_file())
        self.assertTrue(pinned_wrapper.read_text(encoding="utf-8").strip())
        # but the release may not be referenced again
        self.assertTrue(invalidation_reason(self.releases, release.release_id))

    def test_a_finished_release_is_quarantined(self) -> None:
        """Without a holder the quarantine moves the release away."""
        release = self._build()
        report = quarantine_release(self.releases, release.release_id, reason="broken")
        self.assertTrue(report["moved"])
        self.assertFalse(release.root.is_dir())
        self.assertTrue(
            (self.releases / "_invalid" / release.release_id).is_dir()
        )
        self.assertTrue(invalidation_reason(self.releases, release.release_id))

    def test_a_closed_attempt_is_no_holder(self) -> None:
        release = self._build()
        events = [
            {
                "event": "dispatch",
                "attempt_id": "a1",
                "exec_release": {"release_id": release.release_id},
            },
            {"event": "done", "attempt_id": "a1"},
        ]
        self.assertEqual(release_holders(events, release.release_id), [])

    # -- the invalidation ---------------------------------------------
    def test_an_invalidated_release_is_not_used_any_more(self) -> None:
        release = self._build()
        invalidate_release(self.releases, release.release_id, "manual")
        with self.assertRaises(ReleaseError) as ctx:
            resolve_release(
                self.releases,
                self.sources,
                package=self.package_source,
            )
        self.assertIn("release_invalidated", str(ctx.exception))

    def test_an_invalidated_release_is_not_rebuilt(self) -> None:
        release = self._build()
        invalidate_release(self.releases, release.release_id, "manual")
        with self.assertRaises(ReleaseError) as ctx:
            self._build()
        self.assertIn("release_invalidated", str(ctx.exception))

    def test_the_marker_can_be_cleared_by_the_operator(self) -> None:
        release = self._build()
        invalidate_release(self.releases, release.release_id, "manual")
        self.assertTrue(clear_invalidation(self.releases, release.release_id))
        self.assertIsNone(invalidation_reason(self.releases, release.release_id))

    def test_the_marker_lives_outside_the_read_only_release(self) -> None:
        release = self._build()
        invalidate_release(self.releases, release.release_id, "manual")
        # the release directory itself is untouched and still read-only
        self.assertTrue(release.root.is_dir())
        self.assertFalse((release.root / "INVALID.txt").exists())
        marker = self.releases / "_markers" / f"{release.release_id}.invalid.json"
        self.assertTrue(marker.is_file())

    # -- the expected set ---------------------------------------------
    def test_a_manifest_that_lost_a_file_is_refused(self) -> None:
        release = self._build()
        manifest_path = release.root / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"] = manifest["files"][:1]
        os.chmod(manifest_path, 0o644)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        # the verification has to look at the release as it is on disk
        release = load_release(self.releases, release.release_id)
        problems = verify_release(release)
        self.assertTrue(problems)
        self.assertTrue(
            any(item.startswith("missing_expected") for item in problems),
            problems,
        )

    def test_an_unlisted_file_is_refused(self) -> None:
        release = self._build()
        intruder = release.root / "files" / "intruder.py"
        os.chmod(release.root / "files", 0o755)
        intruder.write_text("x = 1\n", encoding="utf-8")
        problems = verify_release(release)
        self.assertTrue(any(item.startswith("unlisted_file") for item in problems))

    def test_a_missing_required_label_is_refused(self) -> None:
        release = self._build()
        problems = verify_release(release, required_labels=["verdict_terms"])
        self.assertIn("missing_required:verdict_terms", problems)

    def test_an_invalidation_is_reported_by_the_verification(self) -> None:
        release = self._build()
        invalidate_release(self.releases, release.release_id, "manual")
        problems = verify_release(release)
        self.assertTrue(
            any(item.startswith("release_invalidated") for item in problems), problems
        )

    # -- the probes ---------------------------------------------------
    def test_a_release_that_fails_a_probe_is_not_usable(self) -> None:
        with mock.patch.object(
            release_probes,
            "run_release_probes",
            return_value=["probe_failed:import:boom"],
        ):
            with self.assertRaises(ReleaseError) as ctx:
                self._build(probes=True)
        self.assertIn("release_probe_failed", str(ctx.exception))
        published = [
            path
            for path in self.releases.iterdir()
            if path.is_dir() and path.name.startswith("rel-")
        ]
        self.assertEqual(len(published), 1)
        self.assertTrue(
            invalidation_reason(self.releases, published[0].name),
            "a release that failed a probe must be marked",
        )

    def test_a_release_that_passes_the_probes_is_published(self) -> None:
        with mock.patch.object(
            release_probes, "run_release_probes", return_value=[]
        ) as probes:
            release = self._build(probes=True)
        self.assertTrue(release.release_id)
        self.assertTrue(probes.called)
        self.assertIsNone(invalidation_reason(self.releases, release.release_id))

    # -- the CLI ------------------------------------------------------
    def test_the_cli_lists_the_published_releases(self) -> None:
        from foreman_plane.cli import build_parser, main

        release = self._build()
        parser = build_parser()
        args = parser.parse_args(["release", "list"])
        self.assertEqual(args.release_command, "list")
        with mock.patch("foreman_plane.cli.load_config") as loader:
            loader.return_value = self._config(release.release_id)
            code = main(["release", "list", "--json"])
        self.assertEqual(code, 0)

    def _config(self, release_id: str):
        from foreman_plane.config import ForemanConfig

        config = ForemanConfig(
            home=str(self.tmp),
            ledger_path=str(self.tmp / "ledger.jsonl"),
            runs_dir=str(self.tmp / "runs"),
            agents={},
            timeout_s=60,
            lease_s=900,
        )
        config.guards.release_root = str(self.releases)
        config.guards.release_sources = list(self.sources)
        return config


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
