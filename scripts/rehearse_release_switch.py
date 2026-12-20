#!/usr/bin/env python3
"""Rehearse the version switch — R3-FIX · P0-1.

The rule that has to hold: **a task that started with version A runs
version A from beginning to end**, even when the live files are switched
to version B while it is running.  And a switch must never produce a
*mixed* version (a release built from half-old, half-new files).

Four scenarios, printed as a table; the script exits non-zero when one of
them fails.

1. **switch during the copy** — the live file changes while the release
   is built → the build is refused (``source_changed_during_copy``),
   nothing is published, no mixed release.
2. **switch during the run** — the live file changes after the release
   was published → the pinned copy still runs the old version end to end
   and the release still verifies.
3. **switch before the finalise** — the live run package changes after
   the release was published → the drift is detected
   (``run_package_drift``) and the dispatch is refused instead of running
   a mixed version.
4. **the next attempt** — after the switch the next attempt gets its own
   release (new id) with the new version.

Usage::

    python3 scripts/rehearse_release_switch.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from foreman_plane import release_pin  # noqa: E402
from foreman_plane.release_pin import (  # noqa: E402
    ReleaseError,
    ReleaseSource,
    build_release,
    load_release,
    package_drift,
    resolve_release,
    verify_release,
)

WRAPPER_V1 = "#!/bin/bash\necho v1\n"
WRAPPER_V2 = "#!/bin/bash\necho v2\n"


def _report(name: str, ok: bool, detail: str) -> bool:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    return ok


def _run(path: Path) -> str:
    """Run a pinned wrapper and return its output."""
    done = subprocess.run(
        ["bash", str(path)], capture_output=True, text=True, timeout=30
    )
    return done.stdout.strip()


class _Sandbox:
    """A throw-away live tree (wrapper + run package)."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.live = base / "live"
        self.live.mkdir(parents=True, exist_ok=True)
        self.wrapper = self.live / "run_cli_agent.sh"
        self.wrapper.write_text(WRAPPER_V1, encoding="utf-8")
        os.chmod(self.wrapper, 0o755)
        self.package = base / "pkg"
        self.package.mkdir(parents=True, exist_ok=True)
        (self.package / "mod.py").write_text("VERSION = 'v1'\n", encoding="utf-8")
        self.releases = base / "releases"

    def sources(self) -> list[ReleaseSource]:
        return [ReleaseSource(label="wrapper", path=str(self.wrapper), executable=True)]

    def package_source(self) -> ReleaseSource:
        return ReleaseSource(label="run_package", path=str(self.package), kind="dir")

    def switch(self, version: str) -> None:
        """Switch the live files to another version."""
        self.wrapper.write_text(
            WRAPPER_V1 if version == "v1" else WRAPPER_V2, encoding="utf-8"
        )
        os.chmod(self.wrapper, 0o755)
        (self.package / "mod.py").write_text(f"VERSION = '{version}'\n", encoding="utf-8")


def scenario_switch_during_copy(sandbox: _Sandbox) -> bool:
    """The live file changes while the release is copied → refuse."""
    original = release_pin.shutil.copy2

    def racing_copy(src, dst, *args, **kwargs):
        result = original(src, dst, *args, **kwargs)
        # the operator switches the version right in the copy window
        sandbox.wrapper.write_text(WRAPPER_V2, encoding="utf-8")
        return result

    release_pin.shutil.copy2 = racing_copy
    try:
        build_release(sandbox.releases, sandbox.sources(), package=sandbox.package_source())
    except ReleaseError as exc:
        return _report(
            "拷贝中途切版本",
            "source_changed_during_copy" in str(exc),
            f"拒绝发布：{exc}",
        )
    finally:
        release_pin.shutil.copy2 = original
    return _report("拷贝中途切版本", False, "竟然发布了混合版本")


def scenario_switch_during_run(sandbox: _Sandbox) -> bool:
    """The live file changes after the release → the pinned copy runs v1."""
    release = build_release(
        sandbox.releases, sandbox.sources(), package=sandbox.package_source()
    )
    pinned = release.path_for("wrapper")
    sandbox.switch("v2")
    output = _run(Path(pinned))
    problems = verify_release(release)
    return _report(
        "运行中切版本",
        output == "v1" and not problems,
        f"钉住的副本输出={output}（线上已是 v2），release 校验={problems or '通过'}",
    )


def scenario_switch_before_finalise(sandbox: _Sandbox) -> bool:
    """The run package changes after the release → the drift is detected."""
    release = build_release(
        sandbox.releases, sandbox.sources(), package=sandbox.package_source()
    )
    sandbox.switch("v2")
    drift = package_drift(release, sandbox.package)
    return _report(
        "收尾前切版本",
        drift == "run_package_drift",
        f"漂移检测={drift}",
    )


def scenario_next_attempt(sandbox: _Sandbox) -> bool:
    """After the switch the next attempt gets its own release."""
    first = build_release(
        sandbox.releases, sandbox.sources(), package=sandbox.package_source()
    )
    sandbox.switch("v2")
    second = resolve_release(
        sandbox.releases, sandbox.sources(), package=sandbox.package_source()
    )
    output = _run(Path(second.path_for("wrapper")))
    return _report(
        "下一个单跑新版本",
        second.release_id != first.release_id and output == "v2",
        f"release {first.release_id[:12]} → {second.release_id[:12]}，输出={output}",
    )


def main() -> int:
    base = Path(tempfile.mkdtemp(prefix="rehearse-switch-"))
    try:
        results = []
        for index, scenario in enumerate(
            (
                scenario_switch_during_copy,
                scenario_switch_during_run,
                scenario_switch_before_finalise,
                scenario_next_attempt,
            ),
            start=1,
        ):
            # every scenario gets its own live tree and its own release root
            # (otherwise the content-addressed release of the previous
            # scenario would be reused and hide the switch)
            sandbox = _Sandbox(base / f"s{index}")
            results.append(scenario(sandbox))
    finally:
        for child in sorted(base.rglob("*"), reverse=True):
            try:
                os.chmod(child, 0o755)
            except OSError:
                pass
        shutil.rmtree(base, ignore_errors=True)
    ok = all(results)
    print(f"# {'全部通过' if ok else '存在失败项'}（{sum(results)}/{len(results)}）")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
