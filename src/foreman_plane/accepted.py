"""R15-FIX (R14-EVAL §6-1) — the accepted-version registry.

A **final target** is a resource of the workspace, not the private property
of one task or one generation.  The registry therefore keeps, for every
*normalised* resource (and for every *child item* of a directory resource):

* the **immutable version** that was last accepted — its existence and its
  digest (an immutable snapshot of the bytes, never "whatever is there
  now");
* the **provenance** of that version — which task / attempt / epoch /
  commit accepted it.

Three properties matter:

* the registry is **global** (it is folded from the whole ledger, not from
  one task) so that a resource handed over from another task is still
  known;
* a version is only ever written by a commit that was **observed** and
  **persisted** — the caller (the runner) writes the events at the very
  end of a closed commit, never before;
* a version can be **revoked** (a commit that was rolled back after the
  fact), and the revocation removes exactly that commit's entries.

Nothing here decides anything by itself: the registry only answers
"what did we accept for this resource, and where did it come from".
"""

from __future__ import annotations

import os
from typing import Any, Iterable

__all__ = [
    "normalise_resource",
    "is_under",
    "AcceptedRegistry",
]


def normalise_resource(path: Any) -> str:
    """The canonical key of a resource.

    Two declarations of the same file (relative / absolute, with a
    trailing separator, with a different case on a case-insensitive
    filesystem) must fold into **one** entry, otherwise the registry
    would keep two histories for one resource.
    """
    text = str(path or "")
    if not text:
        return ""
    text = os.path.expanduser(text)
    text = os.path.abspath(text)
    text = os.path.normpath(text)
    return os.path.normcase(text)


def is_under(child: Any, parent: Any) -> bool:
    """True when the normalised ``child`` lies inside the normalised ``parent``.

    The unit of the isolation is the **resource** *and* its child items:
    a file inside a directory resource is part of that resource, and a
    directory resource is part of every file below it.  A mark on one of
    them has to be seen from the others, otherwise a change of the
    declaration granularity (the file one generation, the directory the
    next) would walk around the isolation.
    """
    child_key = normalise_resource(child)
    parent_key = normalise_resource(parent)
    if not child_key or not parent_key:
        return False
    if child_key == parent_key:
        return True
    return child_key.startswith(parent_key.rstrip("/") + "/")


class AcceptedRegistry:
    """The folded state of the ``accepted_version`` ledger events."""

    def __init__(self) -> None:
        # final (normalised) -> {"kind": "file"|"dir", "items": {rel: entry}}
        self.entries: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # folding
    # ------------------------------------------------------------------
    @classmethod
    def from_events(cls, events: Iterable[dict] | None) -> "AcceptedRegistry":
        """Fold the ledger events (oldest first) into the registry.

        ``accepted_version`` writes one immutable version of one resource
        (or of one child item of a directory resource); ``accepted_revoked``
        removes every entry that was written by the revoked commit.
        """
        registry = cls()
        for record in events or []:
            if not isinstance(record, dict):
                continue
            kind = str(record.get("event") or "")
            if kind == "accepted_version":
                registry._apply_version(record)
            elif kind == "accepted_revoked":
                registry._revoke(record)
        return registry

    def _apply_version(self, record: dict) -> None:
        final = normalise_resource(record.get("final"))
        if not final:
            return
        rel = str(record.get("rel") or "")
        commit_id = record.get("commit_id")
        entry = {
            "final": final,
            "rel": rel,
            "kind": record.get("kind") or ("dir_item" if rel else "file"),
            "sha256": record.get("sha256"),
            "exists": bool(record.get("exists", True)),
            "commit_id": commit_id,
            "source": record.get("source") or "published_commit",
            "task_id": record.get("task_id"),
            "attempt_id": record.get("attempt_id"),
            "epoch": record.get("epoch"),
        }
        slot = self.entries.setdefault(final, {"kind": "file", "items": {}})
        if entry["kind"] == "dir_item" or slot["items"]:
            slot["kind"] = "dir"
        slot["items"][rel] = entry

    def _revoke(self, record: dict) -> None:
        commit_id = record.get("commit_id")
        if not commit_id:
            return
        for final in list(self.entries):
            slot = self.entries[final]
            for rel in list(slot["items"]):
                if slot["items"][rel].get("commit_id") == commit_id:
                    slot["items"].pop(rel, None)
            if not slot["items"]:
                self.entries.pop(final, None)

    # ------------------------------------------------------------------
    # queries
    # ------------------------------------------------------------------
    def has_history(self, final: Any) -> bool:
        """Is there an accepted version of this resource at all?"""
        slot = self.entries.get(normalise_resource(final))
        return bool(slot and slot["items"])

    def items(self, final: Any) -> dict[str, dict]:
        """The accepted items of a resource (``rel`` -> entry).

        For a plain file the only key is ``""`` (the file itself); for a
        directory it is one key per child item.
        """
        slot = self.entries.get(normalise_resource(final))
        if not slot:
            return {}
        return dict(slot["items"])

    def commit_id(self, final: Any) -> str | None:
        """The commit that accepted the current version of a resource."""
        items = self.items(final)
        if not items:
            return None
        for entry in items.values():
            if entry.get("commit_id"):
                return str(entry["commit_id"])
        return None

    def compare(self, final: Any, live: dict[str, dict]) -> list[dict]:
        """Compare the live state of a resource with its accepted version.

        ``live`` maps ``rel`` -> ``{"sha256": ..., "exists": ...}`` and
        describes the state that was *verified* by the commit endpoint
        (the snapshot), not whatever is on the disk right now.

        Returns the list of differences.  An empty list means: the live
        state **is** the last accepted version — it is a verified copy and
        may be used as a baseline.
        """
        key = normalise_resource(final)
        slot = self.entries.get(key)
        if not slot or not slot["items"]:
            return []
        accepted = slot["items"]
        diffs: list[dict] = []
        for rel, entry in sorted(accepted.items()):
            if not entry.get("exists", True):
                continue
            current = live.get(rel)
            if current is None:
                diffs.append(
                    {
                        "final": key,
                        "rel": rel,
                        "kind": "missing",
                        "accepted_sha256": entry.get("sha256"),
                        "live_sha256": None,
                    }
                )
                continue
            if current.get("sha256") != entry.get("sha256"):
                diffs.append(
                    {
                        "final": key,
                        "rel": rel,
                        "kind": "changed",
                        "accepted_sha256": entry.get("sha256"),
                        "live_sha256": current.get("sha256"),
                    }
                )
        for rel, current in sorted(live.items()):
            if rel in accepted:
                continue
            diffs.append(
                {
                    "final": key,
                    "rel": rel,
                    "kind": "added",
                    "accepted_sha256": None,
                    "live_sha256": current.get("sha256"),
                }
            )
        return diffs
