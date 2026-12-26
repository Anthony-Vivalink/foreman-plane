"""Command line interface (SPEC §8).

``python -m foreman_plane.cli`` or the ``foreman-plane`` console script.

Exit codes: 0 success, 2 blocked by the gate, 3 artefact acceptance failed,
1 any other error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from .acceptance import verify
from .isolation import (
    WRITER_RECEIPT_CHANNEL_MAX_BYTES,
    is_managed_rel,
    staged_path_for,
    write_direct_bytes,
    write_direct_tree,
)
from .config import describe, load_config, resolve_default_agent
from .errors import UnknownTaskError
from .ledger import Ledger, parse_timestamp
from .release_pin import (
    clear_invalidation,
    invalidate_release,
    invalidation_reason,
    load_release,
    quarantine_release,
    release_holders,
    verify_release,
)
from .runner import Dispatcher

__all__ = ["main", "build_parser"]

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2
EXIT_ACCEPTANCE = 3

#: R32-FIX (review R31 §7 item 4): pre-write receipt budget for ``write tree``.
#: Each per-file JSON receipt line (path + sha256 + 5-field stat) is ~250B.
WRITE_TREE_RECEIPT_EST_BYTES_PER_FILE = 250

_JSON_FLAG = argparse.SUPPRESS


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=_JSON_FLAG,
        help="machine readable output (JSON)",
    )


def _prog_name() -> str:
    """The name the user actually typed.

    ``foreman-plane`` is the canonical command and ``gongtou`` is the short
    alias; both should report their own name in ``--help``.  Module runs
    (``python -m foreman_plane.cli``) fall back to the canonical name instead
    of leaking ``cli.py`` into the usage line.
    """
    name = Path(sys.argv[0]).name if sys.argv and sys.argv[0] else ""
    if name in ("", "cli.py", "__main__.py", "-c"):
        return "foreman-plane"
    return name


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog=_prog_name(),
        description="foreman-plane — task governance outside your agent harness (personal-tool grade)",
    )
    _add_json(parser)
    sub = parser.add_subparsers(dest="command")

    dispatch = sub.add_parser("dispatch", help="dispatch a task card file")
    dispatch.add_argument("--file", required=True, help="path to the task card")
    dispatch.add_argument("--agent", help="execution body name")
    dispatch.add_argument("--workdir", help="working directory")
    dispatch.add_argument("--force", action="store_true", help="override the duplicate check")
    _add_json(dispatch)

    status = sub.add_parser("status", help="ledger status summary")
    status.add_argument("--task-id", help="restrict to one task")
    _add_json(status)

    heartbeat = sub.add_parser("heartbeat", help="refresh the lease of a running task")
    heartbeat.add_argument("task_id")
    _add_json(heartbeat)

    checkpoint = sub.add_parser("checkpoint", help="record a finished step of a task")
    checkpoint.add_argument("task_id")
    checkpoint.add_argument("--step", required=True, help="name of the finished step")
    checkpoint.add_argument("--artifact", default=None, help="artefact the step produced")
    _add_json(checkpoint)

    attempts = sub.add_parser("attempts", help="list the attempts of a task")
    attempts.add_argument("task_id")
    _add_json(attempts)

    retry = sub.add_parser("retry", help="run a task again — an explicit new attempt")
    retry.add_argument("task_id")
    retry.add_argument("--card", default=None, help="path to the task card")
    retry.add_argument("--agent", help="execution body name")
    retry.add_argument("--workdir", help="working directory")
    retry.add_argument("--reason", default="", help="why the task is retried")
    retry.add_argument(
        "--force",
        action="store_true",
        help="retry even while the current attempt still holds a lease",
    )
    retry.add_argument("--dry-run", action="store_true", help="report only, run nothing")
    _add_json(retry)

    reclaim = sub.add_parser("reclaim", help="mark tasks with an expired lease as stale")
    reclaim.add_argument("--task-id", default=None, help="restrict to one task")
    reclaim.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    reclaim.add_argument("--now", default=None, help="evaluate the leases at this ISO8601 time")
    _add_json(reclaim)

    ledger = sub.add_parser("ledger", help="ledger operations")
    ledger_sub = ledger.add_subparsers(dest="ledger_command")

    listing = ledger_sub.add_parser("list", help="list all tasks")
    listing.add_argument("--task-id", help="restrict to one task")
    _add_json(listing)

    show = ledger_sub.add_parser("show", help="show the events of one task")
    show.add_argument("task_id")
    _add_json(show)

    ready = ledger_sub.add_parser("ready", help="tasks whose dependencies are satisfied")
    _add_json(ready)

    blocked = ledger_sub.add_parser("blocked", help="tasks currently blocked")
    _add_json(blocked)

    cancel = ledger_sub.add_parser("cancel", help="cancel a task")
    cancel.add_argument("task_id")
    cancel.add_argument("--reason", default="")
    _add_json(cancel)

    replan = ledger_sub.add_parser("replan", help="re-plan a task")
    replan.add_argument("task_id")
    replan.add_argument("--reason", default="")
    replan.add_argument("--new-task-id", default=None)
    _add_json(replan)

    verify_cmd = sub.add_parser("verify", help="verify an acceptance string")
    verify_cmd.add_argument("--acceptance", required=True, help="acceptance string")
    verify_cmd.add_argument("--base-dir", default=None, help="base directory for relative paths")
    _add_json(verify_cmd)

    release_cmd = sub.add_parser(
        "release",
        help="release lifecycle: list, verify, invalidate, quarantine, clear",
    )
    release_sub = release_cmd.add_subparsers(dest="release_command")

    release_list = release_sub.add_parser("list", help="list the published releases")
    _add_json(release_list)

    release_verify = release_sub.add_parser(
        "verify", help="verify one release against the expected required set"
    )
    release_verify.add_argument("--release-id", required=True)
    _add_json(release_verify)

    release_invalidate = release_sub.add_parser(
        "invalidate", help="forbid new references to a release (keeps the files)"
    )
    release_invalidate.add_argument("--release-id", required=True)
    release_invalidate.add_argument("--reason", default="")
    _add_json(release_invalidate)

    release_quarantine = release_sub.add_parser(
        "quarantine",
        help="invalidate a release and move it away (refused while in flight)",
    )
    release_quarantine.add_argument("--release-id", required=True)
    release_quarantine.add_argument("--reason", default="")
    _add_json(release_quarantine)

    release_clear = release_sub.add_parser(
        "clear", help="remove the invalidation marker of a release"
    )
    release_clear.add_argument("--release-id", required=True)
    _add_json(release_clear)

    sub.add_parser("mcp", help="run the MCP stdio server")
    sub.add_parser("config", help="print the effective configuration")
    _add_json(sub.choices["mcp"])
    _add_json(sub.choices["config"])

    write = sub.add_parser(
        "write",
        help="write a file or copy a tree with writer receipts (cp replacement)",
    )
    write_sub = write.add_subparsers(dest="write_command")
    write_file = write_sub.add_parser(
        "file", help="copy SRC (or '-' stdin) bytes to DST emitting a writer receipt",
    )
    write_file.add_argument("src")
    write_file.add_argument("dst")
    _add_json(write_file)
    write_tree = write_sub.add_parser(
        "tree",
        help="copy managed files of SRC_DIR into DST_DIR emitting per-file receipts",
    )
    write_tree.add_argument("src_dir")
    write_tree.add_argument("dst_dir")
    _add_json(write_tree)

    stage_path = sub.add_parser(
        "stage-path",
        help="resolve the attempt staged path for a final path (Path B fallback)",
    )
    stage_path.add_argument(
        "path", help="final path (absolute, or relative to the attempt directory)",
    )
    stage_path.add_argument(
        "--attempt-dir",
        default=None,
        help="attempt isolation dir (defaults to FOREMAN_ATTEMPT_DIR)",
    )
    stage_path.add_argument(
        "--mkdir-parents",
        action="store_true",
        help="create the parent directory of the staged path (never touches final)",
    )
    _add_json(stage_path)

    return parser


def _receipt_fd_or_error() -> int | None:
    """Preflight the inherited receipt fd before touching any destination."""
    raw = os.environ.get("FOREMAN_WRITE_RECEIPT_FD")
    try:
        if raw is None or not str(raw).strip():
            raise ValueError("unset")
        fd = int(raw)
        os.fstat(fd)
        os.write(fd, b"")  # zero-byte write: checks writability, emits nothing
    except (ValueError, OSError) as exc:
        print(
            "writer_receipt_fd_unavailable: FOREMAN_WRITE_RECEIPT_FD "
            f"is not a writable inherited descriptor ({exc}); destination "
            "left untouched. Run inside a foreman-plane execution body, or "
            "write into the attempt stage instead.",
            file=sys.stderr,
        )
        return None
    return fd


def _cmd_write(args: argparse.Namespace) -> int:
    """``foreman-plane write file|tree`` — cp-like emitter CLI for shell bodies."""
    mode = getattr(args, "write_command", None)
    if mode not in ("file", "tree"):
        print("usage: write {file SRC DST | tree SRC_DIR DST_DIR}", file=sys.stderr)
        return EXIT_ERROR
    if _receipt_fd_or_error() is None:
        return EXIT_ERROR
    try:
        if mode == "file":
            data = (
                sys.stdin.buffer.read()
                if args.src == "-"
                else Path(args.src).read_bytes()
            )
            dst = Path(os.path.abspath(args.dst))
            dst.parent.mkdir(parents=True, exist_ok=True)
            write_direct_bytes(str(dst), data)
            payload = {"mode": "file", "path": str(dst), "bytes": len(data)}
        else:
            src_root = Path(args.src_dir).resolve()
            if not src_root.is_dir():
                raise OSError(f"source directory not found: {src_root}")
            dst_root = Path(os.path.abspath(args.dst_dir))
            # R32-FIX: two-phase pre-scan — collect paths first (no file bytes
            # read into memory yet) and estimate receipt channel bytes before
            # writing anything, so oversized trees fail before any file lands
            # or any receipt reaches the channel.
            entries: list[tuple[str, Path]] = []
            for root, dirs, names in os.walk(src_root):
                dirs[:] = sorted(d for d in dirs if not d.startswith("__pycache__"))
                for name in sorted(names):
                    full = Path(root) / name
                    rel = full.relative_to(src_root).as_posix()
                    if not is_managed_rel(rel) or full.is_symlink() or not full.is_file():
                        continue
                    entries.append((rel, full))
            est_receipt_bytes = len(entries) * WRITE_TREE_RECEIPT_EST_BYTES_PER_FILE
            if est_receipt_bytes > WRITER_RECEIPT_CHANNEL_MAX_BYTES:
                raise OSError(
                    "oversized: write tree pre-scan estimated receipt channel "
                    f"bytes ~{est_receipt_bytes} ({len(entries)} managed files x "
                    f"~{WRITE_TREE_RECEIPT_EST_BYTES_PER_FILE}B) exceed "
                    f"{WRITER_RECEIPT_CHANNEL_MAX_BYTES}B limit; destination "
                    "left untouched — split into smaller batches or use "
                    "foreman-plane stage-path (Path B) instead of write tree"
                )
            files: dict[str, bytes] = {
                rel: full.read_bytes() for rel, full in entries
            }
            write_direct_tree(str(dst_root), files)
            payload = {
                "mode": "tree", "path": str(dst_root), "files": len(files),
            }
    except (OSError, ValueError) as exc:
        print(f"write_direct_failed: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _emit(payload, bool(getattr(args, "json", False)), json.dumps(payload))
    return EXIT_OK


def _cmd_stage_path(args: argparse.Namespace) -> int:
    """``foreman-plane stage-path`` — pure Path B stage address lookup.

    Reads no ledger, opens no receipt fd and never writes to a final path:
    harnesses whose tool shells close non-stdio descriptors (e.g. codebuddy)
    use it to learn where to write so plane publishes via normal stage commit.
    """
    attempt_dir = args.attempt_dir or os.environ.get("FOREMAN_ATTEMPT_DIR") or ""
    attempt_dir = str(attempt_dir).strip()
    if not attempt_dir or not os.path.isabs(attempt_dir):
        print(
            "stage_path_error: attempt dir required via --attempt-dir or "
            "FOREMAN_ATTEMPT_DIR (absolute path); no file was written",
            file=sys.stderr,
        )
        return EXIT_ERROR
    raw = str(args.path or "")
    if not raw:
        print("stage_path_error: path must not be empty", file=sys.stderr)
        return EXIT_ERROR
    attempt = Path(attempt_dir).resolve()
    if os.path.isabs(raw):
        final = os.path.normpath(raw)
        staged = staged_path_for(str(attempt), raw, final, False)
    else:
        final = os.path.normpath(str(attempt / raw))
        staged = staged_path_for(str(attempt), raw, final, True)
    staged_path = Path(staged).resolve()
    try:
        staged_path.relative_to(attempt)
    except ValueError:
        print(
            f"stage_path_error: staged path escapes attempt dir: {staged_path}",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if args.mkdir_parents:
        staged_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "final": final,
        "staged": str(staged_path),
        "attempt_dir": str(attempt),
    }
    _emit(payload, bool(getattr(args, "json", False)), str(staged_path))
    return EXIT_OK


def _emit(payload: Any, as_json: bool, text: str = "") -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(text if text else json.dumps(payload, ensure_ascii=False, indent=2))


def _cmd_dispatch(args: argparse.Namespace, dispatcher: Dispatcher) -> int:
    try:
        text = Path(args.file).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read task card: {exc}", file=sys.stderr)
        return EXIT_ERROR
    payload = dispatcher.dispatch(
        text,
        agent=args.agent,
        workdir=args.workdir,
        force=bool(args.force),
        card_path=args.file,
    )
    if payload.get("blocked"):
        _emit(payload, args.json, _dispatch_text(payload))
        return EXIT_BLOCKED
    if payload.get("acceptance_ok") is False:
        _emit(payload, args.json, _dispatch_text(payload))
        return EXIT_ACCEPTANCE
    if not payload.get("ok"):
        _emit(payload, args.json, _dispatch_text(payload))
        return EXIT_ERROR
    _emit(payload, args.json, _dispatch_text(payload))
    return EXIT_OK


def _dispatch_text(payload: dict) -> str:
    lines = [
        f"task_id: {payload.get('task_id')}",
        f"ok: {payload.get('ok')}",
    ]
    if payload.get("blocked"):
        lines.append(f"blocked: {payload.get('reason')}")
        if payload.get("missing"):
            lines.append(f"missing: {', '.join(payload['missing'])}")
        return "\n".join(lines)
    lines.append(f"verdict: {payload.get('verdict')}")
    lines.append(f"acceptance_ok: {payload.get('acceptance_ok')}")
    lines.append(f"exit_code: {payload.get('exit_code')}")
    if payload.get("stderr"):
        lines.append(f"stderr: {payload.get('stderr')}")
    if payload.get("needs_api_pending"):
        lines.append("needs_api_pending: true")
    return "\n".join(lines)


def _cmd_status(args: argparse.Namespace, dispatcher: Dispatcher) -> int:
    payload = dispatcher.status(args.task_id)
    if args.json:
        _emit(payload, True)
    else:
        if args.task_id:
            state = payload.get("task")
            if not state:
                print(f"unknown task: {args.task_id}")
            else:
                for key in ("task_id", "status", "verdict", "acceptance_ok", "exit_code", "last_ts"):
                    print(f"{key}: {state.get(key)}")
                print(f"attempt_id: {state.get('attempt_id')}")
                print(f"attempt_state: {state.get('attempt_state')}")
                print(f"late_receipts: {state.get('late_receipts')}")
                print(f"lease_expires_at: {state.get('lease_expires_at')}")
                print(f"lease_remaining_s: {state.get('lease_remaining_s')}")
                print(f"age_s: {state.get('age_s')}")
                print(f"completed_steps_count: {state.get('completed_steps_count')}")
                print(f"recoveries: {state.get('recoveries')}")
                print(f"retries: {state.get('retries')}")
        else:
            for name, count in sorted((payload.get("counts") or {}).items()):
                print(f"{name}: {count}")
            open_tasks = [
                state
                for state in (payload.get("tasks") or {}).values()
                if state.get("status") not in ("done", "cancelled")
            ]
            if open_tasks:
                print("--- non-terminal ---")
                for state in sorted(open_tasks, key=lambda item: str(item.get("task_id"))):
                    print(
                        f"{state.get('task_id')}\t{state.get('status')}\t"
                        f"lease_left={state.get('lease_remaining_s')}s\t"
                        f"age={state.get('age_s')}s\t"
                        f"steps={state.get('completed_steps_count')}\t"
                        f"recoveries={state.get('recoveries')}"
                    )
    return EXIT_OK


def _cmd_heartbeat(args: argparse.Namespace, dispatcher: Dispatcher) -> int:
    try:
        payload = dispatcher.heartbeat(args.task_id)
    except UnknownTaskError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    _emit(
        payload,
        args.json,
        f"heartbeat: {args.task_id} lease_expires_at={payload.get('lease_expires_at')}",
    )
    return EXIT_OK if payload.get("ok") else EXIT_ERROR


def _cmd_checkpoint(args: argparse.Namespace, dispatcher: Dispatcher) -> int:
    try:
        payload = dispatcher.checkpoint(args.task_id, args.step, args.artifact)
    except UnknownTaskError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    _emit(payload, args.json, f"checkpoint: {args.task_id} {args.step}")
    return EXIT_OK if payload.get("ok") else EXIT_ERROR


def _cmd_attempts(args: argparse.Namespace, dispatcher: Dispatcher) -> int:
    try:
        payload = dispatcher.attempts(args.task_id)
    except UnknownTaskError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    if args.json:
        _emit(payload, True)
    else:
        print(f"task_id: {payload.get('task_id')}")
        print(f"attempt_state: {payload.get('attempt_state')}")
        print(f"current_attempt_id: {payload.get('current_attempt_id')}")
        print(f"late_receipts: {payload.get('late_receipts')}")
        for attempt in payload.get("attempts") or []:
            print(
                f"  {attempt.get('attempt_id') or '(legacy)'} "
                f"epoch={attempt.get('epoch')} status={attempt.get('status')} "
                f"verdict={attempt.get('verdict')} "
                f"artifact={attempt.get('acceptance_path')}"
            )
    return EXIT_OK


def _cmd_retry(args: argparse.Namespace, dispatcher: Dispatcher) -> int:
    try:
        payload = dispatcher.retry(
            args.task_id,
            card_path=getattr(args, "card", None),
            agent=getattr(args, "agent", None),
            workdir=getattr(args, "workdir", None),
            reason=getattr(args, "reason", "") or "",
            force=bool(getattr(args, "force", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
    except UnknownTaskError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    if payload.get("dry_run"):
        _emit(payload, args.json, f"retry {args.task_id}: {payload.get('attempt_id')} (dry run)")
        return EXIT_OK
    if payload.get("blocked"):
        _emit(payload, args.json, f"retry {args.task_id}: refused — {payload.get('reason')}")
        return EXIT_BLOCKED
    if payload.get("acceptance_ok") is False:
        _emit(payload, args.json, _dispatch_text(payload))
        return EXIT_ACCEPTANCE
    if not payload.get("ok"):
        _emit(payload, args.json, _dispatch_text(payload))
        return EXIT_ERROR
    _emit(payload, args.json, _dispatch_text(payload))
    return EXIT_OK


def _cmd_reclaim(args: argparse.Namespace, dispatcher: Dispatcher) -> int:
    moment = None
    if getattr(args, "now", None):
        moment = parse_timestamp(args.now)
        if moment is None:
            print(f"cannot parse --now: {args.now}", file=sys.stderr)
            return EXIT_ERROR
    try:
        payload = dispatcher.reclaim(
            task_id=getattr(args, "task_id", None),
            dry_run=bool(getattr(args, "dry_run", False)),
            now=moment,
        )
    except UnknownTaskError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_ERROR
    marked = payload.get("marked") or []
    text = "\n".join(f"{item['task_id']}\tstale" for item in marked)
    if not text:
        text = "nothing to reclaim"
    _emit(payload, args.json, text)
    return EXIT_OK


def _cmd_ledger(args: argparse.Namespace, dispatcher: Dispatcher) -> int:
    command = getattr(args, "ledger_command", None)
    if command is None:
        print("foreman-plane ledger: expected one of list|show|ready|blocked|cancel|replan", file=sys.stderr)
        return EXIT_ERROR
    if command == "list":
        payload = dispatcher.status(getattr(args, "task_id", None))
        tasks = payload.get("tasks") or {}
        if getattr(args, "task_id", None):
            tasks = {args.task_id: tasks.get(args.task_id)} if args.task_id in tasks else {}
        if args.json:
            _emit(tasks, True)
        else:
            for task_id, state in sorted(tasks.items()):
                print(f"{task_id}\t{state.get('status')}\t{state.get('verdict')}")
        return EXIT_OK
    if command == "show":
        events = dispatcher.ledger.events(args.task_id)
        if args.json:
            _emit(events, True)
        else:
            for event in events:
                print(json.dumps(event, ensure_ascii=False))
        return EXIT_OK
    if command == "ready":
        payload = dispatcher.ready_tasks()
        _emit(payload, args.json, "\n".join(item["task_id"] for item in payload))
        return EXIT_OK
    if command == "blocked":
        payload = dispatcher.blocked_tasks()
        _emit(payload, args.json, "\n".join(
            f"{item['task_id']}\t{item.get('reason')}" for item in payload
        ))
        return EXIT_OK
    if command == "cancel":
        try:
            payload = dispatcher.cancel(args.task_id, args.reason)
        except UnknownTaskError as exc:
            print(str(exc), file=sys.stderr)
            return EXIT_ERROR
        _emit(payload, args.json, f"cancelled: {args.task_id}")
        return EXIT_OK
    if command == "replan":
        try:
            payload = dispatcher.replan(args.task_id, args.reason, args.new_task_id)
        except UnknownTaskError as exc:
            print(str(exc), file=sys.stderr)
            return EXIT_ERROR
        _emit(payload, args.json, f"replanned: {args.task_id}")
        return EXIT_OK
    print(f"unknown ledger command: {command}", file=sys.stderr)
    return EXIT_ERROR


def _cmd_verify(args: argparse.Namespace) -> int:
    result = verify(args.acceptance, base_dir=args.base_dir)
    payload = result.to_dict()
    if args.json:
        _emit(payload, True)
    else:
        print(f"ok: {result.ok}")
        print(f"path: {result.path}")
        if result.reason:
            print(f"reason: {result.reason}")
        for check in result.checks:
            print(f"  {check['name']}: expected={check['expected']} actual={check['actual']} ok={check['ok']}")
    return EXIT_OK if result.ok else EXIT_ACCEPTANCE


def _cmd_config(args: argparse.Namespace) -> int:
    config = load_config()
    payload = describe(config)
    payload["default_agent"] = resolve_default_agent()
    if args.json:
        _emit(payload, True)
    else:
        print(f"FOREMAN_HOME: {payload['home']}")
        print(f"ledger: {payload['ledger_path']}")
        print(f"runs_dir: {payload['runs_dir']}")
        print(f"timeout_s: {payload['timeout_s']}")
        print(f"default_agent: {payload['default_agent']}")
        print(f"agents: {', '.join(payload['agents'])}")
    return EXIT_OK


def _release_root(config: Any) -> Path | None:
    """The configured release root (``None`` when the pinning is off)."""
    guards = getattr(config, "guards", None)
    root = getattr(guards, "release_root", None)
    return Path(str(root)) if root else None


def _release_required_labels(config: Any) -> list[str]:
    """The labels a usable release has to provide."""
    guards = getattr(config, "guards", None)
    labels = [str(item) for item in (getattr(guards, "release_required_labels", None) or [])]
    for source in getattr(guards, "release_dependencies", None) or []:
        labels.append(source.label)
    return labels


def _published_release_ids(root: Path) -> list[str]:
    """The ids of the published releases (the quarantine is not published)."""
    if not root.is_dir():
        return []
    return sorted(
        path.name
        for path in root.iterdir()
        if path.is_dir() and path.name.startswith("rel-")
    )


def _cmd_release(args: argparse.Namespace, config: Any) -> int:
    """The release lifecycle commands (R4-FIX)."""
    root = _release_root(config)
    if root is None:
        print("release_not_configured", file=sys.stderr)
        return EXIT_ERROR
    action = getattr(args, "release_command", None)
    if not action:
        print("release command missing (list|verify|invalidate|quarantine|clear)")
        return EXIT_ERROR
    required = _release_required_labels(config)
    if action == "list":
        events = Ledger(config.ledger_path).events()
        payload = []
        for release_id in _published_release_ids(root):
            reason = invalidation_reason(root, release_id)
            problems: list[str] = []
            try:
                problems = verify_release(
                    load_release(root, release_id), required_labels=required
                )
            except Exception as exc:  # noqa: BLE001 — reported, never fatal
                problems = [f"unreadable:{exc}"]
            payload.append(
                {
                    "release_id": release_id,
                    "invalidated": reason,
                    "problems": problems,
                    "in_flight": release_holders(events, release_id),
                }
            )
        _emit(payload, args.json, json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK
    release_id = str(args.release_id)
    if action == "verify":
        try:
            release = load_release(root, release_id)
        except Exception as exc:  # noqa: BLE001 — reported, never fatal
            print(f"release_unreadable:{exc}", file=sys.stderr)
            return EXIT_ERROR
        problems = verify_release(release, required_labels=required)
        payload = {"release_id": release_id, "problems": problems, "ok": not problems}
        _emit(payload, args.json, json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK if not problems else EXIT_ERROR
    if action == "invalidate":
        marker = invalidate_release(root, release_id, args.reason)
        payload = {"release_id": release_id, "marker": marker, "invalidated": True}
        _emit(payload, args.json, json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK
    if action == "quarantine":
        events = Ledger(config.ledger_path).events()
        holders = release_holders(events, release_id)
        report = quarantine_release(
            root, release_id, reason=args.reason, in_flight=bool(holders)
        )
        report["in_flight"] = holders
        _emit(report, args.json, json.dumps(report, ensure_ascii=False, indent=2))
        if report.get("kept"):
            print(
                "release_in_flight:" + release_id + ":" + ",".join(holders),
                file=sys.stderr,
            )
            return EXIT_BLOCKED
        return EXIT_OK
    if action == "clear":
        cleared = clear_invalidation(root, release_id)
        payload = {"release_id": release_id, "cleared": cleared}
        _emit(payload, args.json, json.dumps(payload, ensure_ascii=False, indent=2))
        return EXIT_OK if cleared else EXIT_ERROR
    return EXIT_ERROR


def _cmd_mcp() -> int:
    from .mcp_server import main as mcp_main

    return mcp_main()


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False
    as_json = bool(args.json)
    command = getattr(args, "command", None)
    if not command:
        parser.print_help()
        return EXIT_ERROR

    if command == "mcp":
        return _cmd_mcp()
    if command == "write":
        return _cmd_write(args)
    if command == "stage-path":
        return _cmd_stage_path(args)

    config = load_config()
    if command == "release":
        return _cmd_release(args, config)

    dispatcher = Dispatcher(config)
    if command == "dispatch":
        return _cmd_dispatch(args, dispatcher)
    if command == "status":
        return _cmd_status(args, dispatcher)
    if command == "heartbeat":
        return _cmd_heartbeat(args, dispatcher)
    if command == "checkpoint":
        return _cmd_checkpoint(args, dispatcher)
    if command == "attempts":
        return _cmd_attempts(args, dispatcher)
    if command == "retry":
        return _cmd_retry(args, dispatcher)
    if command == "reclaim":
        return _cmd_reclaim(args, dispatcher)
    if command == "ledger":
        return _cmd_ledger(args, dispatcher)
    if command == "verify":
        return _cmd_verify(args)
    if command == "config":
        return _cmd_config(args)
    parser.print_help()
    return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
