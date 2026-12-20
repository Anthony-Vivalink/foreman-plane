"""Release pinning — R3-FIX · P0-1.

The incident this covers: the executor wrapper (and the decision scripts
around it) were read from their **live** location while a task could
rewrite them.  Two tasks then ran different halves of the same script.

The fix: every attempt runs against a **published, immutable release** —
the files are copied once, made read-only, digested in a manifest and
verified before use.  A missing file, a digest mismatch or a writable
release must refuse the run — never fall back to the live files.

The tests prove:

* the release is content addressed and reused when nothing changed;
* the published files are read-only and verify against the manifest;
* a tampered copy is detected (digest mismatch) instead of being run;
* a missing source refuses the release;
* the live package drifting away from the pinned one is detected;
* the copied wrapper calls the **pinned** helpers, not the live ones.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

sys.path.insert(0, str(SRC))

from foreman_plane.release_pin import (  # noqa: E402
    ReleaseError,
    ReleaseSource,
    build_release,
    load_release,
    package_drift,
    resolve_release,
    sha256_file,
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


class ReleasePinTests(unittest.TestCase):
    """The release is immutable, verifiable and refuses to be wrong."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="relpin-"))
        self.live = self.tmp / "live"
        self.live.mkdir()
        self.wrapper = self.live / "run_cli_agent.sh"
        self.helper = self.live / "helper.sh"
        self.wrapper.write_text(
            "#!/bin/bash\nHELPER=" + str(self.helper) + "\nsource \"$HELPER\"\necho run\n",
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
    def _build(self):
        return build_release(
            self.releases,
            self.sources,
            package=self.package_source,
            rewrite_paths=True,
        )

    # -- the tests ----------------------------------------------------
    def test_release_verifies_against_its_manifest(self) -> None:
        release = self._build()
        self.assertEqual(verify_release(release), [])
        self.assertTrue(release.release_id)

    def test_published_files_are_read_only(self) -> None:
        release = self._build()
        for entry in release.entries:
            mode = (release.root / entry.relpath).stat().st_mode & 0o777
            self.assertEqual(mode & 0o222, 0, f"{entry.relpath} must not be writable")
        self.assertEqual(release.root.stat().st_mode & 0o777 & 0o022, 0)

    def test_tampered_copy_is_detected(self) -> None:
        release = self._build()
        target = release.root / release.entries[0].relpath
        os.chmod(target, 0o644)
        target.write_text("#!/bin/bash\necho tampered\n", encoding="utf-8")
        problems = verify_release(release)
        self.assertTrue(
            any(problem.startswith("digest_mismatch") for problem in problems),
            problems,
        )

    def test_missing_source_refuses_the_release(self) -> None:
        broken = ReleaseSource(label="ghost", path=str(self.tmp / "does-not-exist.sh"))
        with self.assertRaises(ReleaseError) as caught:
            resolve_release(
                self.releases,
                self.sources + [broken],
                package=self.package_source,
            )
        self.assertIn("missing_source", str(caught.exception))

    def test_package_drift_is_detected(self) -> None:
        release = self._build()
        self.assertIsNone(package_drift(release, self.package))
        (self.package / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(package_drift(release, self.package), "run_package_drift")

    def test_unchanged_sources_reuse_the_release(self) -> None:
        first = resolve_release(
            self.releases, self.sources, package=self.package_source
        )
        second = resolve_release(
            self.releases, self.sources, package=self.package_source
        )
        self.assertEqual(first.release_id, second.release_id)
        self.assertEqual(verify_release(second), [])

    def test_copy_calls_the_pinned_helper_not_the_live_one(self) -> None:
        release = self._build()
        pinned_wrapper = release.path_for("wrapper")
        self.assertIsNotNone(pinned_wrapper)
        text = Path(pinned_wrapper).read_text(encoding="utf-8")
        self.assertNotIn(str(self.helper), text)
        self.assertIn(release.path_for("helper"), text)
        self.assertEqual(release.token_map()[str(self.wrapper)], pinned_wrapper)

    def test_manifest_digests_match_the_published_files(self) -> None:
        release = self._build()
        for entry in release.entries:
            digest = sha256_file(release.root / entry.relpath)
            self.assertEqual(digest, entry.sha256)

    # -- 2026-12-21 hotfix: the original file names must survive -------
    def test_snapshot_keeps_the_original_file_names(self) -> None:
        """The pinned copy keeps its **name** — the label is metadata.

        Incident (2026-12-21 00:14): the label was used as the file name,
        so ``skill_router.py`` was published as ``files/skill_router_py``
        and every dispatch died with ``ModuleNotFoundError``.
        """
        release = self._build()
        names = sorted(Path(entry.relpath).name for entry in release.entries)
        self.assertIn("run_cli_agent.sh", names)
        self.assertIn("helper.sh", names)
        self.assertNotIn("wrapper", names)
        self.assertNotIn("helper", names)
        # the label is still recorded — as metadata, not as a file name
        self.assertEqual(release.path_for("wrapper"), str(release.root / "files" / "run_cli_agent.sh"))

    def test_pinned_modules_are_importable_in_the_snapshot(self) -> None:
        """``python3 -c "import skill_router"`` must work in the snapshot.

        The probe runs **inside** the release directory: the pinned
        ``skill_router.py`` imports its sibling ``harness_rules`` — both
        have to be published under their real names, otherwise the import
        fails exactly like it did in the incident.
        """
        live = self.tmp / "py"
        live.mkdir()
        (live / "harness_rules.py").write_text("VALUE = 42\n", encoding="utf-8")
        (live / "skill_router.py").write_text(
            "import harness_rules\nVALUE = harness_rules.VALUE\n", encoding="utf-8"
        )
        release = build_release(
            self.releases,
            [
                ReleaseSource(label="skill_router_py", path=str(live / "skill_router.py")),
                ReleaseSource(label="harness_rules_py", path=str(live / "harness_rules.py")),
            ],
            rewrite_paths=True,
        )
        files_dir = release.root / "files"
        self.assertTrue((files_dir / "skill_router.py").is_file())
        self.assertTrue((files_dir / "harness_rules.py").is_file())
        done = subprocess.run(
            [sys.executable, "-c", "import skill_router; print(skill_router.VALUE)"],
            cwd=str(files_dir),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "42")

    def test_same_named_sources_do_not_overwrite_each_other(self) -> None:
        """Two sources with the same base name must not collide."""
        first = self.tmp / "a"
        second = self.tmp / "b"
        first.mkdir()
        second.mkdir()
        (first / "same.py").write_text("VALUE = 'a'\n", encoding="utf-8")
        (second / "same.py").write_text("VALUE = 'b'\n", encoding="utf-8")
        release = build_release(
            self.releases,
            [
                ReleaseSource(label="a_py", path=str(first / "same.py")),
                ReleaseSource(label="b_py", path=str(second / "same.py")),
            ],
            rewrite_paths=True,
        )
        relpaths = {entry.relpath for entry in release.entries}
        self.assertEqual(len(relpaths), 2)
        self.assertEqual(verify_release(release), [])


if __name__ == "__main__":
    unittest.main()
