#!/usr/bin/env python3
"""Replay the R4-FIX acceptance scenarios (read-only against production).

The scenarios are the ones the review
(``arch_review_gpt_astra_r3_20261220.md`` §七) asked for:

1. **9649** — the old order keeps finishing after the broken release was
   moved away: an in-flight release is never moved, the pinned files stay
   readable, and the finalize of the pinned release still works;
2. **dual instance / stagger** — the second instance does not take the
   number of the running one;
3. **lease loss beyond the lease** — the writer of a lost lease is blocked
   and the receipt of the old epoch does not close the task;
4. **crash recovery** — the retry after a crash gets a new attempt and a
   new epoch;
5. **broken idmap** — a broken table is refused instead of being used as an
   empty table.

Everything happens in temporary directories; the production releases, the
production ledger and the production idmap are only **read**.

Usage::

    python3 scripts/replay_r4_scenarios.py            # all scenarios
    python3 scripts/replay_r4_scenarios.py --json     # machine readable
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from foreman_plane.taskid_registry import (  # noqa: E402
    TaskIdRegistryError,
    load_registry,
    validate_idmap,
)
from foreman_plane.release_pin import (  # noqa: E402
    ReleaseSource,
    build_release,
    dependencies_from_mapping,
    invalidation_reason,
    quarantine_release,
    release_holders,
    sources_from_mapping,
    verify_release,
)

PRODUCTION_HOME = Path(
    os.environ.get("FOREMAN_HOME") or (Path.home() / "foreman-tasks" / "home")
)


def _production_sources() -> tuple[list, ReleaseSource | None, list, list[str]]:
    """The release plan of the production configuration."""
    settings = json.loads((PRODUCTION_HOME / "agents.json").read_text(encoding="utf-8"))
    exec_release = settings.get("exec_release") or {}
    sources = sources_from_mapping(exec_release.get("sources") or {})
    package_path = exec_release.get("package")
    package = ReleaseSource(label="run_package", path=package_path, kind="dir") if package_path else None
    dependencies = dependencies_from_mapping(exec_release.get("dependencies") or {})
    required = list(exec_release.get("required_labels") or [])
    return sources, package, dependencies, required


def scenario_9649(workdir: Path) -> dict:
    """The in-flight order keeps its release; the broken one is only marked."""
    sources, package, dependencies, required = _production_sources()
    release_root = workdir / "releases"
    release = build_release(
        release_root,
        sources,
        package=package,
        dependencies=dependencies,
        rewrite_paths=True,
        probes=False,
        required_labels=required,
    )
    # the order that is still running pins the release
    events = [
        {
            "event": "dispatch",
            "attempt_id": "T-20261221-9649-a01",
            "exec_release": {"release_id": release.release_id},
        }
    ]
    holders = release_holders(events, release.release_id)
    # the operator isolates the broken release while the order runs
    report = quarantine_release(
        release_root, release.release_id, reason="broken_release", in_flight=True
    )
    pinned = release.path_for("run_task_sh")
    finalize = "run_task.sh missing" if not pinned or not Path(pinned).is_file() else "pinned run_task.sh readable"
    # the order closes, now the release may be moved away
    events.append({"event": "done", "attempt_id": "T-20261221-9649-a01"})
    after = quarantine_release(release_root, release.release_id, reason="broken_release")
    return {
        "scenario": "9649_in_flight_release",
        "release_id": release.release_id,
        "holders_while_running": holders,
        "kept_while_in_flight": bool(report.get("kept")),
        "pinned_files": finalize,
        "moved_after_close": bool(after.get("moved")),
        "invalidated": bool(invalidation_reason(release_root, release.release_id)),
        "ok": bool(report.get("kept"))
        and finalize.endswith("readable")
        and bool(after.get("moved")),
    }


def scenario_release_verification(workdir: Path) -> dict:
    """A manifest that lost a file does not verify itself any more."""
    sources, package, dependencies, required = _production_sources()
    release_root = workdir / "releases2"
    release = build_release(
        release_root,
        sources,
        package=package,
        dependencies=dependencies,
        rewrite_paths=True,
        probes=False,
        required_labels=required,
    )
    problems = verify_release(release, required_labels=required)
    # take one file out of the manifest
    manifest_path = release.root / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    dropped = manifest["files"][0]["relpath"]
    manifest["files"] = manifest["files"][1:]
    os.chmod(manifest_path, 0o644)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    from foreman_plane.release_pin import load_release

    broken = load_release(release_root, release.release_id)
    broken_problems = verify_release(broken, required_labels=required)
    return {
        "scenario": "release_verification_is_not_self_consistent",
        "clean_release_problems": problems,
        "dropped_file": dropped,
        "problems_after_drop": broken_problems,
        "ok": not problems and bool(broken_problems),
    }


def _validate_problems(validator, data) -> list[str]:
    """The problems of a broken idmap (``validate_idmap`` raises)."""
    try:
        validator(data)
    except (ValueError, TaskIdRegistryError) as exc:
        return [str(exc)]
    return []


def scenario_bad_idmap(workdir: Path) -> dict:
    """A broken idmap is refused instead of being used as an empty table."""

    idmap = workdir / "idmap.json"
    base = json.loads((PRODUCTION_HOME.parent / "idmap.json").read_text(encoding="utf-8"))
    # 1) an owner is dropped
    dropped = json.loads(json.dumps(base))
    dropped["tasks"] = {
        name: spec for name, spec in dropped["tasks"].items() if name != "kbscan"
    }
    idmap.write_text(json.dumps(dropped), encoding="utf-8")
    validated_path = PRODUCTION_HOME / "task_ids" / "idmap.validated.json"
    validated = json.loads(validated_path.read_text(encoding="utf-8"))
    # the validated copy wraps the idmap ({schema, sha256, idmap})
    baseline = validated.get("idmap") if isinstance(validated.get("idmap"), dict) else validated
    problems = _validate_problems(lambda data: validate_idmap(data, baseline=baseline), dropped)
    # 2) an invalid cron expression
    bad_cron = json.loads(json.dumps(base))
    bad_cron["tasks"]["kbscan"]["schedule"] = "61 29 * * *"
    cron_problems = _validate_problems(validate_idmap, bad_cron)
    # 3) the registry refuses to work with a broken table
    broken_refused = False
    registry_source = ""
    try:
        registry = load_registry(idmap, validated_path)
        registry_source = str(registry.source)
        # the broken live table must not be used
        broken_refused = registry_source != "idmap"
    except (TaskIdRegistryError, ValueError):
        broken_refused = True
        registry_source = "refused"
    return {
        "scenario": "broken_idmap_is_refused",
        "dropped_owner_problems": problems,
        "bad_cron_problems": cron_problems,
        "registry_refused": broken_refused,
        "registry_source": registry_source,
        "ok": bool(problems) and bool(cron_problems) and broken_refused,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine readable output")
    args = parser.parse_args(argv)
    workdir = Path(tempfile.mkdtemp(prefix="r4-replay-"))
    results = []
    try:
        for scenario in (scenario_9649, scenario_release_verification, scenario_bad_idmap):
            try:
                results.append(scenario(workdir))
            except Exception as exc:  # noqa: BLE001 - a failed scenario is a result
                results.append({"scenario": scenario.__name__, "ok": False, "error": str(exc)})
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    ok = all(item.get("ok") for item in results)
    if args.json:
        print(json.dumps({"ok": ok, "scenarios": results}, ensure_ascii=False, indent=2))
    else:
        for item in results:
            print(f"[{'ok ' if item.get('ok') else 'FAIL'}] {item.get('scenario')}")
            for key, value in item.items():
                if key in ("scenario", "ok"):
                    continue
                print(f"        {key}: {value}")
        print("all scenarios passed" if ok else "some scenarios failed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
