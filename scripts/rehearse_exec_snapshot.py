#!/usr/bin/env python3
"""Rehearse the executor-snapshot isolation (R2-FIX · P0-2).

Two phases:

**A — production, read-only.**  Snapshot the *live* wrapper
``<HOME>/foreman-tasks/agents/run_cli_agent.sh`` into a temporary
directory, compare the fingerprints and let ``bash -n`` judge both
copies.  Nothing under ``<HOME>/foreman-tasks`` is written.

**B — the incident, in a sandbox.**  Copy the live wrapper to a
temporary "live" file, take the snapshot, then rewrite the temporary
live file into the broken shape of T-917 (a half-written ``if``).
Afterwards the live file is broken while the snapshot still passes
``bash -n``, still matches the bytes of snapshot time, and still runs.

Usage::

    python3 scripts/rehearse_exec_snapshot.py [--wrapper PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from foreman_plane.exec_snapshot import snapshot_executor  # noqa: E402

TASKS_ROOT = Path(os.environ.get("FOREMAN_TASKS_ROOT") or (Path.home() / "foreman-tasks"))
LIVE_WRAPPER = str(TASKS_ROOT / "agents" / "run_cli_agent.sh")

#: The shape T-917 left behind: the file was rewritten while T-916 was
#: reading it, so bash saw the old head and the new tail.
BROKEN = "#!/bin/bash\nif [ 1 ; then\n"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bash_n(path: Path) -> tuple[int, str]:
    done = subprocess.run(
        ["bash", "-n", str(path)], capture_output=True, text=True
    )
    return done.returncode, (done.stderr or "").strip()


def phase_a(wrapper: Path, tmp: Path) -> dict:
    print("== phase A · production wrapper (read-only) ==")
    attempt = tmp / "phase-a" / "T-rehearsal-a01"
    attempt.mkdir(parents=True, exist_ok=True)
    snap = snapshot_executor(
        f"/bin/bash {wrapper} dshagent {{task}}", attempt
    )
    live_sha = sha256(wrapper)
    snap_file = Path(snap.wrapper_snapshot or "")
    snap_sha = sha256(snap_file) if snap_file.is_file() else None
    live_rc, live_err = bash_n(wrapper)
    snap_rc, snap_err = bash_n(snap_file) if snap_file.is_file() else (1, "no snapshot")

    print(f"live     : {wrapper}")
    print(f"  sha256 : {live_sha}")
    print(f"  bash -n: rc={live_rc} {live_err}")
    print(f"snapshot : {snap_file}")
    print(f"  sha256 : {snap_sha}")
    print(f"  bash -n: rc={snap_rc} {snap_err}")
    print(f"applied  : {snap.applied} ({snap.reason})")

    ok = bool(snap.applied) and live_sha == snap_sha and live_rc == 0 and snap_rc == 0
    print(f"phase A  : {'OK' if ok else 'FAILED'}")
    return {
        "ok": ok,
        "live_sha256": live_sha,
        "snapshot_sha256": snap_sha,
        "snapshot_path": str(snap_file),
        "live_bash_n_rc": live_rc,
        "snapshot_bash_n_rc": snap_rc,
    }


def phase_b(wrapper: Path, tmp: Path) -> dict:
    print("== phase B · the 916/917 incident, replayed in a sandbox ==")
    live = tmp / "phase-b" / "run_cli_agent.sh"
    live.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(wrapper, live)

    attempt = tmp / "phase-b" / "attempts" / "T-rehearsal-b01"
    attempt.mkdir(parents=True, exist_ok=True)
    snap = snapshot_executor(f"/bin/bash {live} dshagent {{task}}", attempt)
    snap_file = Path(snap.wrapper_snapshot or "")
    snap_sha = sha256(snap_file)
    print(f"snapshot taken : {snap_file} sha256={snap_sha}")

    # --- T-917 rewrites the live file while the attempt is running -----
    live.write_text(BROKEN, encoding="utf-8")
    live_rc, live_err = bash_n(live)
    snap_rc, snap_err = bash_n(snap_file)
    snap_sha_after = sha256(snap_file)

    print(f"live after rewrite : sha256={sha256(live)} bash -n rc={live_rc} {live_err}")
    print(f"snapshot afterwards: sha256={snap_sha_after} bash -n rc={snap_rc} {snap_err}")

    # the snapshot still runs
    run_dir = tmp / "phase-b" / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    env = {"FOREMAN_ATTEMPT_DIR": str(run_dir)}
    done = subprocess.run(
        ["bash", str(snap_file), "probe"], capture_output=True, text=True, env=env
    )
    print(f"snapshot executed : rc={done.returncode}")

    unchanged = snap_sha_after == snap_sha
    ok = unchanged and snap_rc == 0 and live_rc != 0
    print(f"phase B  : {'OK' if ok else 'FAILED'}")
    return {
        "ok": ok,
        "snapshot_sha256_at_take": snap_sha,
        "snapshot_sha256_after_live_rewrite": snap_sha_after,
        "snapshot_bash_n_rc": snap_rc,
        "live_bash_n_rc": live_rc,
        "snapshot_exec_rc": done.returncode,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wrapper", default=LIVE_WRAPPER)
    args = parser.parse_args()
    wrapper = Path(args.wrapper)
    if not wrapper.is_file():
        print(f"wrapper not found: {wrapper}")
        return 2

    with tempfile.TemporaryDirectory(prefix="rehearse-exec-") as tmpdir:
        tmp = Path(tmpdir)
        a = phase_a(wrapper, tmp)
        b = phase_b(wrapper, tmp)

    print()
    print("RESULT:", "OK" if (a["ok"] and b["ok"]) else "FAILED")
    return 0 if (a["ok"] and b["ok"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
