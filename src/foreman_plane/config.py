"""Configuration resolution (SPEC §9).

Every path used by foreman-plane comes from configuration:

1. ``FOREMAN_HOME`` environment variable
2. ``$HOME/.foreman`` (skipped when ``HOME`` is not set — never crash)
3. ``<cwd>/.foreman``

No absolute path constant and no host module is referenced anywhere.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, MutableMapping

from .guards import GuardSettings

DEFAULT_TIMEOUT_S = 900
DEFAULT_AGENT = "generic"

#: v0.3.0 — how long a dispatched task holds the plane before its lease
#: expires and the task may be reclaimed.
DEFAULT_LEASE_S = 900

ENV_HOME = "FOREMAN_HOME"
ENV_TIMEOUT = "FOREMAN_TIMEOUT"
ENV_AGENT = "FOREMAN_AGENT"
ENV_ACTOR = "FOREMAN_ACTOR"
ENV_LEASE = "FOREMAN_LEASE"
#: R4-FIX — how often the lease of a running attempt is renewed.  When it
#: is not set the plane derives the interval from the lease itself
#: (``max(30, lease_s // 3)``).  The override exists for short leases and
#: for tests; it never makes the lease longer.
ENV_HEARTBEAT = "FOREMAN_HEARTBEAT_S"

AGENTS_FILE = "agents.json"
#: Step 2b — an optional, additive settings file.  Top-level keys of
#: ``settings.json`` are merged over the top level of ``agents.json`` (the
#: ``agents`` key always belongs to ``load_agents``).  A home with no such
#: file keeps the exact old behaviour.
SETTINGS_FILE = "settings.json"
LEDGER_FILE = "ledger.jsonl"
RUNS_DIR = "runs"

#: Step 2b — concurrency limits.  A missing, malformed or non-positive
#: ``max_global`` / ``max_per_agent`` falls back to 1, i.e. the single-slot
#: plane that existed before the concurrency gate was introduced.
DEFAULT_CONCURRENCY_LIMIT = 1
CONCURRENCY_KEYS = ("max_global", "max_per_agent")

#: The four grey switches of the plane (step 2a / 2b / 3).  They used to be
#: module constants of ``runner.py`` — switching one meant editing the
#: source and restarting the caller.  They are read from the home settings
#: instead:  ``{"enforced": {"permission": false, "concurrency": false,
#: "fail_alert": false, "model_evidence": false}}``.  A key that is absent
#: (or holds an illegal value) stays **not configured** (``None``) and the
#: plane falls back to its module default — which is ``False`` for every
#: one of them, i.e. the behaviour of a home without any configuration.
ENFORCED_KEYS = ("permission", "concurrency", "fail_alert", "model_evidence")

#: Built-in execution bodies.  Every one of them is a generic CLI agent
#: entry point — none of them depends on the host harness.
BUILTIN_AGENTS: dict[str, dict] = {
    "claude": {"command": "claude -p {task}", "description": "Claude Code CLI"},
    "codex": {"command": "codex exec {task}", "description": "Codex CLI"},
    "dsh": {"command": "dsh headless {task}", "description": "DeepSeek Harness, headless"},
    "generic": {"command": "", "description": "custom agent, define it in agents.json"},
}


@dataclass
class ForemanConfig:
    """Effective configuration of one foreman-plane instance."""

    home: Path
    ledger_path: Path
    runs_dir: Path
    agents: dict[str, dict] = field(default_factory=dict)
    timeout_s: int = DEFAULT_TIMEOUT_S
    #: v0.3.0 — lease length in seconds (a dispatched task holds the plane
    #: for this long unless a heartbeat refreshes it).
    lease_s: int = DEFAULT_LEASE_S
    #: R4-FIX — heartbeat interval in seconds (``None`` = derive it from
    #: the lease: ``max(30, lease_s // 3)``).
    heartbeat_s: float | None = None
    #: step 2b — effective ``max_global`` / ``max_per_agent`` limits.
    concurrency: dict[str, int] = field(
        default_factory=lambda: {key: DEFAULT_CONCURRENCY_LIMIT for key in CONCURRENCY_KEYS}
    )
    #: step 2a/2b/3 — the four grey switches.  ``None`` means "not
    #: configured" (the plane falls back to its module default, ``False``).
    enforced: dict[str, bool | None] = field(
        default_factory=lambda: {key: None for key in ENFORCED_KEYS}
    )
    #: R3-FIX — the dispatch guards (release pinning, task numbers,
    #: resource locks).  Without configuration every guard is inert.
    guards: GuardSettings = field(default_factory=GuardSettings)


def resolve_home(
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve ``FOREMAN_HOME`` following SPEC §3.1."""
    env = os.environ if env is None else env
    raw = (env.get(ENV_HOME) or "").strip()
    if raw:
        return Path(raw).expanduser()
    for var in ("HOME", "USERPROFILE"):
        home = (env.get(var) or "").strip()
        if home:
            return Path(home).expanduser() / ".foreman"
    base = Path(cwd) if cwd else Path.cwd()
    return base / ".foreman"


def _read_json_object(path: str | os.PathLike[str]) -> dict:
    """Raw JSON object of one settings file — never raises."""
    try:
        candidate = Path(path).expanduser()
        if not candidate.is_file():
            return {}
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_home_json(home: str | os.PathLike[str]) -> dict:
    """Raw JSON object of ``${FOREMAN_HOME}/agents.json`` — never raises."""
    return _read_json_object(Path(home).expanduser() / AGENTS_FILE)


def load_agents(home: str | os.PathLike[str]) -> dict[str, dict]:
    """Load ``${FOREMAN_HOME}/agents.json`` merged over the built-in agents.

    The file is optional.  A malformed file never raises: the built-in
    agents are returned instead.
    """
    agents: MutableMapping[str, dict] = {name: dict(spec) for name, spec in BUILTIN_AGENTS.items()}
    data = _read_home_json(home)
    extra = data.get("agents")
    if isinstance(extra, dict):
        for name, spec in extra.items():
            if not isinstance(spec, dict):
                continue
            merged = dict(agents.get(str(name), {}))
            merged.update(spec)
            agents[str(name)] = merged
    return dict(agents)


def load_settings(home: str | os.PathLike[str]) -> dict:
    """Top level settings of the home — never raises.

    The ``agents`` key is handled by :func:`load_agents`; everything else
    (for example ``lease_s`` or step 2b's ``concurrency``) is a plain
    setting of the plane.  ``agents.json`` is the historical home of those
    settings; an optional ``settings.json`` adds keys on top of it.  Neither
    file is required and neither can make this function raise.
    """
    settings = {key: value for key, value in _read_home_json(home).items() if key != "agents"}
    extra = _read_json_object(Path(home).expanduser() / SETTINGS_FILE)
    settings.update({key: value for key, value in extra.items() if key != "agents"})
    return settings


def _resolve_timeout(env: Mapping[str, str]) -> int:
    raw = (env.get(ENV_TIMEOUT) or "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = DEFAULT_TIMEOUT_S
        if value > 0:
            return value
    return DEFAULT_TIMEOUT_S


def _resolve_lease(env: Mapping[str, str], settings: Mapping[str, Any]) -> int:
    """Lease length: ``FOREMAN_LEASE`` > ``agents.json`` ``lease_s`` > default."""
    raw = (env.get(ENV_LEASE) or "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value > 0:
            return value
    value = settings.get("lease_s")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and int(value) > 0:
        return int(value)
    return DEFAULT_LEASE_S


def _resolve_heartbeat(env: Mapping[str, str]) -> float | None:
    """Heartbeat interval: ``FOREMAN_HEARTBEAT_S`` > derived from the lease.

    ``None`` means "not configured": the plane then renews the lease every
    ``max(30, lease_s // 3)`` seconds (see
    :meth:`foreman_plane.runner.Dispatcher._heartbeat_interval_s`).  An
    illegal value is ignored — the derived interval is used instead.

    Args:
        env: The environment of the plane.

    Returns:
        The interval in seconds, or ``None`` when it is not configured.
    """
    raw = (env.get(ENV_HEARTBEAT) or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if value > 0:
        return value
    return None


def _concurrency_limit(value: Any) -> int:
    """One concurrency limit: a positive integer, or the default 1.

    ``bool`` is not a number here, a non-integral float is illegal and a
    string is only accepted when it spells a positive decimal integer.
    Anything else — including ``None``, a dict or a negative value — is
    treated exactly as "not configured" (非法→1), never as "unlimited".
    """
    if isinstance(value, bool):
        return DEFAULT_CONCURRENCY_LIMIT
    if isinstance(value, int):
        number = value
    elif isinstance(value, float):
        if not value.is_integer():
            return DEFAULT_CONCURRENCY_LIMIT
        number = int(value)
    elif isinstance(value, str):
        try:
            number = int(value.strip())
        except ValueError:
            return DEFAULT_CONCURRENCY_LIMIT
    else:
        return DEFAULT_CONCURRENCY_LIMIT
    return number if number > 0 else DEFAULT_CONCURRENCY_LIMIT


def resolve_concurrency(settings: Mapping[str, Any] | None) -> dict[str, int]:
    """Effective concurrency limits from a settings mapping — never raises.

    ``settings["concurrency"]`` may hold ``max_global`` / ``max_per_agent``.
    A missing block, a block of the wrong type, or an illegal value each
    resolve to :data:`DEFAULT_CONCURRENCY_LIMIT` (1), so an old home with no
    concurrency configuration behaves exactly like the single-slot plane
    that preceded step 2b.
    """
    raw = (settings or {}).get("concurrency")
    block = raw if isinstance(raw, dict) else {}
    return {key: _concurrency_limit(block.get(key)) for key in CONCURRENCY_KEYS}


def _enforced_flag(value: Any) -> bool | None:
    """One grey switch: ``True`` / ``False``, or ``None`` (not configured).

    Only a real boolean is trusted.  The strings ``"true"`` / ``"false"``
    (and ``"1"`` / ``"0"``) are accepted because a settings file is written
    by hand; everything else — a number, a dict, a list, a random word — is
    treated as *not configured* and never as ``True``.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "on", "1"):
            return True
        if text in ("false", "no", "off", "0"):
            return False
        return None
    return None


def resolve_enforced(settings: Mapping[str, Any] | None) -> dict[str, bool | None]:
    """Effective grey switches from a settings mapping — never raises.

    ``settings["enforced"]`` may hold ``permission`` / ``concurrency`` /
    ``fail_alert`` / ``model_evidence``.  A missing block, a block of the
    wrong type, or an illegal value each resolve to ``None`` ("not
    configured"), so a home without an ``enforced`` block behaves exactly
    like the plane that only had module constants.
    """
    raw = (settings or {}).get("enforced")
    block = raw if isinstance(raw, dict) else {}
    return {key: _enforced_flag(block.get(key)) for key in ENFORCED_KEYS}


def load_config(
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> ForemanConfig:
    """Build the effective configuration."""
    env = os.environ if env is None else env
    home = resolve_home(env, cwd)
    settings = load_settings(home)
    return ForemanConfig(
        home=home,
        ledger_path=home / LEDGER_FILE,
        runs_dir=home / RUNS_DIR,
        agents=load_agents(home),
        timeout_s=_resolve_timeout(env),
        lease_s=_resolve_lease(env, settings),
        heartbeat_s=_resolve_heartbeat(env),
        concurrency=resolve_concurrency(settings),
        enforced=resolve_enforced(settings),
        guards=GuardSettings.from_settings(settings, home),
    )


def resolve_default_agent(env: Mapping[str, str] | None = None) -> str:
    """Name of the execution body used when the caller does not pick one."""
    env = os.environ if env is None else env
    return (env.get(ENV_AGENT) or "").strip() or DEFAULT_AGENT


def resolve_actor(env: Mapping[str, str] | None = None) -> str:
    """Name recorded in the ``actor`` field of every ledger event."""
    env = os.environ if env is None else env
    return (env.get(ENV_ACTOR) or "").strip() or "foreman"


def ensure_dirs(config: ForemanConfig) -> None:
    """Create the home / runs directories, ignoring filesystem failures."""
    for directory in (config.home, config.runs_dir):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def describe(config: ForemanConfig, env: Mapping[str, str] | None = None) -> dict:
    """Human/machine readable snapshot of the effective configuration."""
    env = os.environ if env is None else env
    return {
        "home": str(config.home),
        "ledger_path": str(config.ledger_path),
        "runs_dir": str(config.runs_dir),
        "timeout_s": config.timeout_s,
        "lease_s": config.lease_s,
        "heartbeat_s": config.heartbeat_s,
        "concurrency": dict(config.concurrency),
        "enforced": dict(config.enforced),
        "guards": {
            "release_enabled": config.guards.release_enabled,
            "task_ids_enabled": config.guards.task_ids_enabled,
            "release_root": config.guards.release_root,
            "idmap": config.guards.idmap_path,
            "final_dir": config.guards.final_number_dir,
            "lock_dir": config.guards.lock_dir,
        },
        "default_agent": resolve_default_agent(env),
        "agents": sorted(config.agents),
    }


__all__ = [
    "DEFAULT_TIMEOUT_S",
    "DEFAULT_AGENT",
    "DEFAULT_LEASE_S",
    "DEFAULT_CONCURRENCY_LIMIT",
    "CONCURRENCY_KEYS",
    "ENFORCED_KEYS",
    "SETTINGS_FILE",
    "ENV_HOME",
    "ENV_TIMEOUT",
    "ENV_AGENT",
    "ENV_ACTOR",
    "ENV_LEASE",
    "ENV_HEARTBEAT",
    "BUILTIN_AGENTS",
    "ForemanConfig",
    "resolve_home",
    "load_agents",
    "load_settings",
    "resolve_concurrency",
    "resolve_enforced",
    "load_config",
    "resolve_default_agent",
    "resolve_actor",
    "ensure_dirs",
    "describe",
]
