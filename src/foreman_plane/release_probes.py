"""Release probes — a release is only usable when the pinned copies work.

R4-FIX · P0-1 (2026-12-21)
==========================

The problem
-----------
The release pinning verified the manifest against **itself**: the
manifest listed the files, the verifier walked the manifest and the
copies matched.  A release that was missing half of its content still
verified, and nothing ever proved that the *pinned* copies still run.

The fix
-------
Four probes run **against the published release** (the pinned files are
the only ones on ``PYTHONPATH``), each of them exercising one path a
dispatch depends on:

``import``    the pinned plane package really imports from the release,
``model``     a card with ``[model]`` is routed to that model and the
              pinned override planner finds the model slot,
``reject``    a harness that cannot carry the model is **refused**
              (fail closed — no silent fallback to the live files),
``finalize``  the pinned wrapper produces the verdict and the acceptance
              artefact (the green and the red case).

A release whose probes do not pass is **not** a usable release: it is
marked invalid (no new reference may use it) instead of being executed.

Standard library only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from .release_pin import Release, ReleaseError

__all__ = ["PROBE_NAMES", "probe_scripts", "run_release_probes"]


#: The probes every release has to pass.
PROBE_NAMES = ("import", "model", "reject", "finalize")


# ----------------------------------------------------------------------
# the probe scripts (they run inside the release)
# ----------------------------------------------------------------------
_IMPORT_PROBE = r'''
import importlib, json, os

pin = os.environ.get("PROBE_PIN", "")
result = {"ok": False, "error": "", "file": "", "inside_release": False}
try:
    module = importlib.import_module("foreman_plane")
    result["file"] = getattr(module, "__file__", "") or ""
    result["ok"] = True
except Exception as exc:
    result["error"] = "%s: %s" % (type(exc).__name__, exc)
if result["ok"]:
    inside = os.path.realpath(result["file"]).startswith(os.path.realpath(pin) + os.sep)
    result["inside_release"] = bool(inside)
    if not inside:
        result["error"] = "imported_outside_release:%s" % result["file"]
        result["ok"] = False
print(json.dumps(result))
'''


_MODEL_PROBE = r'''
import importlib, json, os, pathlib, sys, tempfile

pin = pathlib.Path(os.environ["PROBE_PIN"])
sys.path.insert(0, str(pin))
deps = json.loads(os.environ.get("PROBE_DEPS", "{}"))
result = {
    "ok": False,
    "error": "",
    "selected_model": None,
    "model_source": None,
    "dispatch_state": None,
    "plan_mode": None,
    "plan_reason": None,
    "candidates": [],
}
try:
    router = importlib.import_module("skill_router")
    override = importlib.import_module("model_override")
except Exception as exc:
    result["error"] = "import_failed:%s: %s" % (type(exc).__name__, exc)
    print(json.dumps(result))
    raise SystemExit(0)

# The router must read the **pinned** copies of its configuration.
def _point(dep, attr):
    path = deps.get(dep)
    if path:
        setattr(router, attr, pathlib.Path(path))

_point("agent_model_map", "AGENT_MODEL_MAP")
_point("agents_json", "AGENTS_REGISTRY")
_point("model_inventory", "MODEL_INVENTORY")
_point("model_selection_policy", "MODEL_SELECTION_POLICY")

inventory = None
if deps.get("model_inventory"):
    try:
        inventory = json.loads(pathlib.Path(deps["model_inventory"]).read_text(encoding="utf-8"))
    except Exception:
        inventory = None

candidates = []
if isinstance(inventory, dict):
    for entry in inventory.get("harnesses") or []:
        if not isinstance(entry, dict):
            continue
        for model in entry.get("models") or []:
            if model and model not in candidates:
                candidates.append(model)
        default = entry.get("default_model")
        if default and default not in candidates:
            candidates.append(default)
result["candidates"] = candidates[:5]

card_tpl = "任务编号: T-20261221-0001\n执行者: dshagent\n\n[model] %s\n"

# ── 1) the card decides the model ────────────────────────────────────────
for model in candidates:
    try:
        res = router.resolve_role_model(
            card_tpl % model,
            map_path=router.AGENT_MODEL_MAP,
            registry_path=router.AGENTS_REGISTRY,
            inventory=inventory,
            allow_refresh=False,
        )
    except Exception as exc:
        result["error"] = "resolve_failed:%s: %s" % (type(exc).__name__, exc)
        break
    result["selected_model"] = res.get("selected_model")
    result["model_source"] = res.get("model_source")
    result["dispatch_state"] = res.get("dispatch_state")
    if res.get("selected_model") == model and str(res.get("model_source") or "").startswith("card:"):
        result["ok"] = True
        break
else:
    if not result["error"]:
        result["error"] = "card_model_not_honoured:%s" % (result["model_source"] or "no_source")

# ── 2) the pinned planner finds the model slot of the harness ────────────
if result["ok"]:
    work = pathlib.Path(tempfile.mkdtemp(prefix="probe-model-"))
    registry = work / "agents.json"
    registry.write_text(json.dumps({
        "agents": {"dshagent": {"cli_command": "/usr/bin/dsh headless {model} {task}",
                                "cli_model_override": "argv"}}
    }), encoding="utf-8")
    try:
        plan = override.plan(
            "probe-model", str(registry), "dshagent",
            "/usr/bin/dsh headless {model} {task}",
            profile_root=str(work / "profiles"),
            runtime_dir=str(work / "runtime"),
        )
    except Exception as exc:
        result["ok"] = False
        result["error"] = "plan_failed:%s: %s" % (type(exc).__name__, exc)
    else:
        result["plan_mode"] = plan.get("mode")
        result["plan_reason"] = plan.get("reason")
        if plan.get("mode") in ("argv", "patch"):
            pass
        else:
            result["ok"] = False
            result["error"] = "model_slot_not_found:%s:%s" % (plan.get("mode"), plan.get("reason"))

print(json.dumps(result))
'''


_REJECT_PROBE = r'''
import importlib, json, os, pathlib, sys, tempfile

pin = pathlib.Path(os.environ["PROBE_PIN"])
sys.path.insert(0, str(pin))
result = {"ok": False, "error": "", "mode": None, "reason": None, "reject_script_rc": None}
try:
    override = importlib.import_module("model_override")
except Exception as exc:
    result["error"] = "import_failed:%s: %s" % (type(exc).__name__, exc)
    print(json.dumps(result))
    raise SystemExit(0)

work = pathlib.Path(tempfile.mkdtemp(prefix="probe-reject-"))
registry = work / "agents.json"
registry.write_text(json.dumps({
    "agents": {"dshagent": {"cli_command": "/usr/bin/dsh headless {task}",
                            "cli_model_override": "argv"}}
}), encoding="utf-8")
try:
    plan = override.plan(
        "probe-model", str(registry), "dshagent",
        "/usr/bin/dsh headless {task}",
        profile_root=str(work / "profiles"),
        runtime_dir=str(work / "runtime"),
    )
except Exception as exc:
    result["error"] = "plan_failed:%s: %s" % (type(exc).__name__, exc)
    print(json.dumps(result))
    raise SystemExit(0)

result["mode"] = plan.get("mode")
result["reason"] = plan.get("reason")
if plan.get("mode") == "reject":
    result["ok"] = True
else:
    result["error"] = "not_rejected:%s:%s" % (plan.get("mode"), plan.get("reason"))

# The reject path must not be able to write a green artefact: the reject
# script refuses to run without the mandatory arguments.
script = os.environ.get("PROBE_REJECT_SCRIPT", "")
if script and os.path.isfile(script):
    import subprocess
    proc = subprocess.run(["/bin/bash", script], capture_output=True, text=True)
    result["reject_script_rc"] = proc.returncode
    if proc.returncode != 64:
        result["ok"] = False
        result["error"] = "reject_script_rc:%s" % proc.returncode

print(json.dumps(result))
'''


_FINALIZE_PROBE = r'''
set -u
PIN="${PROBE_PIN:?}"
D="$(mktemp -d "${TMPDIR:-/tmp}/probe-finalize-XXXXXX")"
echo "cli_process_rc: 0" > "$D/run.log"
: > "$D/cmd.sh"
# shellcheck disable=SC1090
. "$PIN/run_task.sh"
rc_finalize=0
foreman_verdict "dshagent" "0"
foreman_write_artifact "$D/pass.json" "T-1" "dshagent" "$WRC" "0" "3" "$VERDICT" \
    '::exit_code=0::contains="verdict": "green"' "$D/run.log" "$D/cmd.sh" "/usr/bin/dsh headless" "$0" \
    "pipe-1" "dsh" "sess-1" "continue" || rc_finalize=1
foreman_verdict "dshagent" "1"
foreman_write_artifact "$D/fail.json" "T-2" "dshagent" "$WRC" "1" "3" "$VERDICT" \
    '::exit_code=0::contains="verdict": "green"' "$D/run.log" "$D/cmd.sh" "/usr/bin/dsh headless" "$0" \
    "pipe-1" "dsh" "sess-1" "continue" || rc_finalize=1
PROBE_DIR="$D" PROBE_RC="$rc_finalize" "${PROBE_PYTHON:-python3}" - <<'PY'
import json, os, pathlib
d = pathlib.Path(os.environ["PROBE_DIR"])
rc = int(os.environ.get("PROBE_RC") or 0)
result = {"ok": False, "error": "", "rc": rc}
try:
    green = json.loads((d / "pass.json").read_text(encoding="utf-8"))
    red = json.loads((d / "fail.json").read_text(encoding="utf-8"))
except Exception as exc:
    result["error"] = "artifact_unreadable:%s" % exc
    print(json.dumps(result))
    raise SystemExit(0)
if rc:
    result["error"] = "write_artifact_failed:%s" % rc
elif "green" not in json.dumps(green, ensure_ascii=False):
    result["error"] = "pass_artifact_not_green"
elif "red" not in json.dumps(red, ensure_ascii=False):
    result["error"] = "fail_artifact_not_red"
else:
    result["ok"] = True
print(json.dumps(result))
PY
'''


def probe_scripts() -> dict[str, str]:
    """The probe programs (by probe name).

    Returns:
        ``{probe name: program text}``.
    """
    return {
        "import": _IMPORT_PROBE,
        "model": _MODEL_PROBE,
        "reject": _REJECT_PROBE,
        "finalize": _FINALIZE_PROBE,
    }


# ----------------------------------------------------------------------
# the driver
# ----------------------------------------------------------------------
def _probe_env(release: Release, deps: Mapping[str, str]) -> dict[str, str]:
    """The environment of a probe process."""
    env = dict(os.environ)
    pin = str(release.root / "files")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = pin + (os.pathsep + existing if existing else "")
    env["PROBE_PIN"] = pin
    env["PROBE_RELEASE_ROOT"] = str(release.root)
    env["PROBE_DEPS"] = json.dumps(dict(deps), ensure_ascii=False)
    env["PROBE_PYTHON"] = sys.executable
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_probe(
    name: str,
    program: str,
    release: Release,
    deps: Mapping[str, str],
    workdir: Path,
    timeout: float,
) -> dict[str, Any]:
    """Run one probe and return its result (``{"ok": bool, ...}``)."""
    suffix = ".sh" if name == "finalize" else ".py"
    script = workdir / f"probe_{name}{suffix}"
    script.write_text(program, encoding="utf-8")
    env = _probe_env(release, deps)
    if name == "finalize":
        command = ["/bin/bash", str(script)]
    else:
        command = [sys.executable, str(script)]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(workdir),
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "probe_timeout:%s" % name}
    except OSError as exc:
        return {"ok": False, "error": "probe_not_runnable:%s:%s" % (name, exc)}
    payload: dict[str, Any] = {}
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        break
    if not payload:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else "no_output"
        return {
            "ok": False,
            "error": "probe_no_result:%s:rc=%s:%s" % (name, proc.returncode, tail[:200]),
        }
    payload["returncode"] = proc.returncode
    if not payload.get("ok") and not payload.get("error"):
        payload["error"] = "probe_failed:%s" % name
    return payload


def run_release_probes(
    release: Release,
    *,
    timeout: float = 180.0,
    workdir: str | os.PathLike[str] | None = None,
    probes: Sequence[str] | None = None,
) -> list[str]:
    """Run the probes against a published release.

    Args:
        release: The published release.
        timeout: Seconds per probe.
        workdir: Where the probe programs are written (a temporary
            directory by default).
        probes: The probes to run (all of them by default).

    Returns:
        A list of problems; empty means every probe passed.
    """
    names = tuple(probes) if probes else PROBE_NAMES
    scripts = probe_scripts()
    deps: dict[str, str] = {}
    for item in release.manifest.get("dependencies") or []:
        label = str(item.get("label") or "")
        relpath = str(item.get("relpath") or "")
        if label and relpath:
            deps[label] = str(release.root / relpath)
    reject_script = ""
    for entry in release.entries:
        if entry.label == "reject_artifact" or entry.relpath.endswith(
            "foreman_reject_artifact.sh"
        ):
            reject_script = str(release.root / entry.relpath)
            break

    problems: list[str] = []
    if workdir is None:
        with tempfile.TemporaryDirectory(prefix="foreman-probes-") as tmp:
            problems = _run_all(names, scripts, release, deps, reject_script, Path(tmp), timeout)
    else:
        base = Path(workdir)
        base.mkdir(parents=True, exist_ok=True)
        problems = _run_all(names, scripts, release, deps, reject_script, base, timeout)
    return problems


def _run_all(
    names: Sequence[str],
    scripts: Mapping[str, str],
    release: Release,
    deps: Mapping[str, str],
    reject_script: str,
    workdir: Path,
    timeout: float,
) -> list[str]:
    """Run every probe and collect the problems."""
    problems: list[str] = []
    for name in names:
        program = scripts.get(name)
        if program is None:
            problems.append("probe_unknown:%s" % name)
            continue
        env_extra = {"PROBE_REJECT_SCRIPT": reject_script}
        probe_work = workdir / name
        probe_work.mkdir(parents=True, exist_ok=True)
        # The reject probe needs the path of the pinned reject script.
        saved = os.environ.get("PROBE_REJECT_SCRIPT")
        os.environ["PROBE_REJECT_SCRIPT"] = reject_script
        try:
            result = _run_probe(name, program, release, deps, probe_work, timeout)
        finally:
            if saved is None:
                os.environ.pop("PROBE_REJECT_SCRIPT", None)
            else:
                os.environ["PROBE_REJECT_SCRIPT"] = saved
        if not result.get("ok"):
            reason = str(result.get("error") or "probe_failed")
            problems.append("probe_failed:%s:%s" % (name, reason))
    return problems
