#!/usr/bin/env python3
"""Read-only receipt-fd chain probe (R31).

Reports where FOREMAN_WRITE_RECEIPT_FD is open in the current process and
in its /proc ancestor chain. Never writes to the receipt fd and never
touches the ledger; safe to run inside any tool shell.

Usage:
    python3 scripts/check_receipt_fd_chain.py [--json]
"""

from __future__ import annotations

import json
import os
import sys


def _fd_target(pid: int, fd: int) -> str | None:
    try:
        return os.readlink(f"/proc/{pid}/fd/{fd}")
    except OSError:
        return None


def _open_in_fd_dir(pid: int, fd: int) -> bool:
    """True only if fd is already open (does not let os.listdir claim fd)."""
    try:
        st_fd = os.stat(f"/proc/{pid}/fd/{fd}")
    except OSError:
        return False
    return st_fd is not None


def main(argv: list[str] | None = None) -> int:
    as_json = "--json" in (argv if argv is not None else sys.argv[1:])
    raw = os.environ.get("FOREMAN_WRITE_RECEIPT_FD")
    fd: int | None = None
    if raw is not None and str(raw).strip():
        try:
            fd = int(raw)
        except ValueError:
            fd = None

    self_open = False
    self_err = ""
    if fd is not None:
        try:
            os.fstat(fd)
            self_open = True
        except OSError as exc:
            self_err = f"{type(exc).__name__}: {exc}"

    ancestors: list[dict] = []
    pid = os.getppid()
    for _ in range(12):
        if pid <= 1:
            break
        try:
            stat_line = open(f"/proc/{pid}/stat", encoding="utf-8").read()
            comm_end = stat_line.rfind(")")
            fields = stat_line[comm_end + 2:].split()
            ppid = int(fields[1])
            cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode(
                "utf-8", "replace",
            ).strip()[:160]
        except (OSError, ValueError, IndexError):
            break
        entry = {
            "pid": pid,
            "fd_open": _open_in_fd_dir(pid, fd) if fd is not None else False,
            "fd_target": _fd_target(pid, fd) if fd is not None else None,
            "cmdline": cmd,
        }
        ancestors.append(entry)
        if ppid == pid:
            break
        pid = ppid

    first_lost_after = None
    for anc in ancestors:
        if not anc["fd_open"]:
            first_lost_after = anc
            break

    if fd is None:
        hint = "FOREMAN_WRITE_RECEIPT_FD unset: use Path B (stage) via foreman-plane stage-path"
    elif self_open:
        hint = "receipt fd is open here: foreman-plane write can emit receipts directly"
    else:
        hint = (
            "env fd is set but closed in this tool shell (harness closed non-stdio "
            "fds for its tool child): do NOT fall back to bare cp on final paths; "
            "use Path B via `foreman-plane stage-path <final>`"
        )
    report = {
        "env_fd_raw": raw,
        "fd": fd,
        "fd_open": self_open,
        "fstat_error": self_err,
        "fd_target": _fd_target(os.getpid(), fd) if (fd is not None and self_open) else None,
        "ancestors": ancestors,
        "hint": hint,
    }
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"FOREMAN_WRITE_RECEIPT_FD={raw} fd_open={self_open} err={self_err}")
        for anc in ancestors:
            print(
                f"  pid={anc['pid']} fd_open={anc['fd_open']} "
                f"target={anc['fd_target']} cmd={anc['cmdline'][:60]}"
            )
        print(f"hint: {hint}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
