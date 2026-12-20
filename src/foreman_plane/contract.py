"""Task card contract (SPEC §2).

Eight markers may appear anywhere in the task text:

============  ==================================  =====================
marker        meaning                              field
============  ==================================  =====================
``[id]``        task id ``T-YYYYMMDD-NN``           ``task_id``
``[depends_on]``  hard dependency (must be done+pass)  ``depends_on``
``[needs_api]``   soft dependency (artefact ready)      ``needs_api``
``[acceptance]``  acceptance artefact (+ criteria)    ``acceptance``
``[scope]``       workspace | system                  ``scope``
``[permission]``  workspace-write | danger-full-access ``permission``
``[snapshot]``    comma separated absolute paths      ``snapshot``
``[model]``       model id passed to the harness    ``model``
==============  ==================================  =====================

The half-width bracketed form above is canonical.  The full-width variants
``【id】`` / ``【depends_on】`` / ``【needs_api】`` / ``【验收】`` /
``【scope】`` / ``【permission】`` / ``【快照】`` / ``【model】`` and the
colon forms ``id:`` / ``depends_on:`` / ``needs_api:`` / ``验收:`` /
``scope:`` / ``permission:`` / ``snapshot:`` stay accepted, so cards
written for older systems keep working.  The last four markers (step 2a's
scope / permission / snapshot and step 3's model) are **additive**: a card
without them parses exactly as it did before.  ``[model]`` is deliberately
accepted only in the bracketed form — ``model:`` in English prose must not
become a marker, so it cannot truncate the value of a preceding marker.

Parsing never raises.  A marker that is present but yields no legal token
is reported through an explicit ``*_unparsed`` flag — never as "no
dependency", which would silently disable a hard gate.  The same style
applies to the new markers: ``scope_unparsed``, ``permission_unparsed``,
``snapshot_unparsed`` and ``model_unparsed``, plus ``scope_declared`` /
``permission_declared`` / ``snapshot_declared`` / ``model_declared`` so a
caller can tell "not declared" from "declared but unparseable".
Non-absolute snapshot paths are kept in ``snapshot_invalid`` — they are
recorded, never silently dropped.  ``model`` is the *requested* model id of
the card; whether the harness really used it is decided by the additive
``model_evidence`` of the dispatch (see ``foreman_plane.runner``), never by
the parser.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date

__all__ = [
    "TaskCard",
    "parse_task_card",
    "is_valid_task_id",
    "split_acceptance",
    "TASK_ID_RE",
    "PATH_TOKEN_RE",
    "is_writable_path",
    "SNAPSHOT_PATH_RE",
    "MODEL_TOKEN_RE",
    "SCOPES",
    "PERMISSIONS",
    "SNAPSHOT_NAMES",
]

#: Task id shape: ``T-`` + 8 digits (a real calendar date) + ``-`` + 2+ digits.
TASK_ID_RE = re.compile(r"T-\d{8}-\d{2,}")

#: Legal path token (SPEC §2.2).  No spaces, no CJK punctuation.
PATH_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-./~]{1,200}(?:#[A-Za-z0-9_\-./~]{1,200})?$")

#: Acceptance path: same character class, without the ``id#path`` prefix form.
ACCEPT_PATH_RE = re.compile(r"^[A-Za-z0-9_\-./~]{1,200}$")

#: A token of a 【可写路径】 section must look like a **path**, not like a
#: word of the prose that follows the section: a path either contains a
#: separator or carries an extension (``out.md``, ``/srv/data/x.json``).
#: Without this rule the prose of a card (``write the report``) would be
#: parsed as a list of production resources.
_WRITABLE_PATH_RE = re.compile(
    r"^(?=.*[A-Za-z0-9])(?:[A-Za-z0-9_\-./~]{1,200})$"
)
_WRITABLE_HAS_SEPARATOR = re.compile(r"[/~]")
_WRITABLE_HAS_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def is_writable_path(token: str) -> bool:
    """True when a token of a 【可写路径】 section really is a path."""
    text = str(token or "").strip()
    if not text or not _WRITABLE_PATH_RE.match(text):
        return False
    return bool(
        _WRITABLE_HAS_SEPARATOR.search(text) or _WRITABLE_HAS_EXTENSION.search(text)
    )

#: Step 2a — a snapshot path must be absolute (``/...``), with no
#: whitespace and no comma/CJK comma.  Anything else is *invalid*, not
#: ignored: it lands in ``TaskCard.snapshot_invalid``.
SNAPSHOT_PATH_RE = re.compile(r"^/[^\s,，]{1,400}$")

#: Step 3 — the shape of one ``[model]`` id (``hy4std``, ``glm-5.3-flash``,
#: ...).  Not a whitelist: the plane records the token, it never decides
#: whether a model exists.
MODEL_TOKEN_RE = re.compile(r"[A-Za-z0-9._-]{1,80}")

#: Legal values of the ``[scope]`` / ``[permission]`` markers (step 2a).
SCOPES = ("workspace", "system")
PERMISSIONS = ("workspace-write", "danger-full-access")

#: Marker names that carry the snapshot list.  ``snapshot`` is the ASCII
#: spelling of ``快照``; unlike ``acceptance`` it is also accepted in the
#: colon form so an English card can write ``snapshot: /a,/b``.
SNAPSHOT_NAMES = ("快照", "snapshot")

#: Marker names accepted in the bracketed form.  ``acceptance`` and ``model``
#: (step 3) exist *only* in this form, so English prose such as
#: "acceptance criteria: ..." or "model: ..." can never be read as a marker.
_BRACKETED_NAME = r"(?P<name>id|depends_on|needs_api|验收|acceptance|scope|permission|快照|snapshot|model|可写路径|writable_paths)"

#: Marker names accepted in the colon form.
_COLON_NAME = r"(?P<name>id|depends_on|needs_api|验收|scope|permission|快照|snapshot)"

#: ``[id]`` / ``【id】`` / ``[id]:`` / ``【id:】`` — bracketed form.
_BRACKETED_RE = re.compile(
    r"[【\[]\s*" + _BRACKETED_NAME + r"\s*[:：]?\s*[】\]]\s*[:：]?\s*",
    re.IGNORECASE,
)

#: ``depends_on: ...`` — colon form.  The look-behind keeps JSON-ish bodies
#: (``{"depends_on": []}``) from being mistaken for a marker while still
#: accepting a marker that follows CJK text or whitespace.
_COLON_RE = re.compile(
    r"(?<![A-Za-z0-9_\"'\[{])" + _COLON_NAME + r"\s*[:：]\s*",
    re.IGNORECASE,
)

#: Marker names that carry the acceptance artefact.
ACCEPTANCE_NAMES = ("验收", "acceptance")


@dataclass
class TaskCard:
    """Parsed task card (SPEC §2.3)."""

    raw: str
    task_id: str | None = None
    depends_on: list[str] = field(default_factory=list)
    needs_api: list[str] = field(default_factory=list)
    acceptance: str | None = None
    depends_on_unparsed: bool = False
    needs_api_unparsed: bool = False
    acceptance_unparsed: bool = False
    # --- step 2a: scope / permission / snapshot (additive) ---
    scope: str | None = None
    permission: str | None = None
    snapshot: list[str] = field(default_factory=list)
    snapshot_invalid: list[str] = field(default_factory=list)
    scope_declared: bool = False
    permission_declared: bool = False
    snapshot_declared: bool = False
    scope_unparsed: bool = False
    permission_unparsed: bool = False
    snapshot_unparsed: bool = False
    # --- step 3: [model] (additive, evidence only) ---
    model: str | None = None
    model_declared: bool = False
    model_unparsed: bool = False
    # --- R5-FIX: [可写路径] — the resources the task may write ---
    writable_paths: list[str] = field(default_factory=list)
    writable_paths_declared: bool = False
    writable_paths_unparsed: bool = False


def _valid_ymd(digits: str) -> bool:
    """Real calendar date in 2000-2099 (``20260230`` is not a date)."""
    try:
        year, month, day = int(digits[0:4]), int(digits[4:6]), int(digits[6:8])
    except (TypeError, ValueError):
        return False
    if not 2000 <= year <= 2099:
        return False
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def is_valid_task_id(candidate: str) -> bool:
    """True when ``candidate`` is a well formed task id with a real date."""
    if not candidate:
        return False
    match = TASK_ID_RE.fullmatch(candidate)
    if match is None:
        return False
    return _valid_ymd(candidate[2:10])


def _extract_task_ids(text: str) -> list[str]:
    """All *legal* task ids mentioned in ``text`` (annotations are ignored)."""
    found: list[str] = []
    for match in TASK_ID_RE.finditer(text or ""):
        token = match.group(0)
        if is_valid_task_id(token) and token not in found:
            found.append(token)
    return found


def split_acceptance(value: str | None) -> tuple[str | None, list[tuple[str, str]]]:
    """Split ``path::key=value::key=value`` into path and criteria pairs."""
    if value is None:
        return None, []
    raw = str(value).strip()
    if not raw:
        return None, []
    parts = raw.split("::")
    path = parts[0].strip()
    criteria: list[tuple[str, str]] = []
    for part in parts[1:]:
        chunk = part.strip()
        if not chunk:
            continue
        if "=" not in chunk:
            criteria.append((chunk, ""))
            continue
        key, val = chunk.split("=", 1)
        criteria.append((key.strip(), val))
    return (path or None), criteria


def _find_markers(text: str) -> list[tuple[int, int, str]]:
    """Locate every marker occurrence as ``(start, end, name)``."""
    raw: list[tuple[int, int, str]] = []
    for regex in (_BRACKETED_RE, _COLON_RE):
        for match in regex.finditer(text):
            raw.append((match.start(), match.end(), match.group("name").lower()))
    raw.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    markers: list[tuple[int, int, str]] = []
    consumed_to = -1
    for start, end, name in raw:
        if start < consumed_to:
            continue
        markers.append((start, end, name))
        consumed_to = end
    return markers


def _looks_like_value(kind: str, chunk: str) -> bool:
    """Heuristic used when a marker carries its value on the next lines."""
    if kind in ("id", "depends_on"):
        return bool(TASK_ID_RE.search(chunk))
    if kind == "needs_api":
        parts = [p for p in re.split(r"[\s,，]+", chunk) if p]
        return bool(parts) and all(PATH_TOKEN_RE.match(p) for p in parts)
    if kind == "scope":
        return _choice_value([chunk], SCOPES) is not None
    if kind == "permission":
        return _choice_value([chunk], PERMISSIONS) is not None
    if kind == "snapshot":
        parts = _snapshot_tokens(chunk)
        return bool(parts) and all(SNAPSHOT_PATH_RE.match(p) for p in parts)
    if kind == "model":
        return bool(MODEL_TOKEN_RE.fullmatch(chunk))
    # 验收: a path token optionally followed by ::criteria
    return bool(re.match(r"^[A-Za-z0-9_\-./~]{1,200}(::|$)", chunk))


def _choice_value(values: list[str], legal: tuple[str, ...]) -> str | None:
    """First legal choice found in the candidate values, case-insensitive.

    Annotations and CJK punctuation around the token are tolerated, the
    same way ``depends_on`` tolerates them around a task id.
    """
    for value in values:
        for token in re.findall(r"[A-Za-z0-9_-]+", value or ""):
            for option in legal:
                if token.lower() == option:
                    return option
    return None


def _snapshot_tokens(value: str) -> list[str]:
    """Split one candidate value on English commas / whitespace."""
    return [part.strip() for part in re.split(r"[,\s]+", value or "") if part.strip()]


def _model_value(values: list[str]) -> str | None:
    """First legal ``[model]`` token in the candidate values.

    The same tolerant style as :func:`_choice_value`: annotations around
    the token are ignored, so ``[model] hy4std (override)`` still yields
    ``hy4std``.  It is *not* a whitelist — legality is the shape only.
    """
    for value in values:
        for token in re.findall(r"[A-Za-z0-9._-]+", value or ""):
            if MODEL_TOKEN_RE.fullmatch(token):
                return token
    return None


def _candidate_values(text: str, markers: list[tuple[int, int, str]], index: int, kind: str) -> list[str]:
    """Raw value candidates belonging to one marker occurrence."""
    start = markers[index][1]
    end = markers[index + 1][0] if index + 1 < len(markers) else len(text)
    lines = (text[start:end]).split("\n")
    inline = lines[0].strip()
    if inline:
        return [inline]
    values: list[str] = []
    for line in lines[1:]:
        chunk = line.strip()
        if not chunk:
            break
        if not _looks_like_value(kind, chunk):
            break
        values.append(chunk)
    return values


def parse_task_card(text: str) -> TaskCard:
    """Parse a task card.  Never raises — see the ``*_unparsed`` flags."""
    raw = "" if text is None else (text if isinstance(text, str) else str(text))
    card = TaskCard(raw=raw)
    try:
        markers = _find_markers(raw)
        by_name: dict[str, list[int]] = {}
        for index, (_s, _e, name) in enumerate(markers):
            by_name.setdefault(name, []).append(index)

        if "id" in by_name:
            ids: list[str] = []
            for index in by_name["id"]:
                for value in _candidate_values(raw, markers, index, "id"):
                    ids.extend(_extract_task_ids(value))
            if ids:
                card.task_id = ids[0]

        if "depends_on" in by_name:
            deps: list[str] = []
            for index in by_name["depends_on"]:
                for value in _candidate_values(raw, markers, index, "depends_on"):
                    for token in _extract_task_ids(value):
                        if token not in deps:
                            deps.append(token)
            card.depends_on = deps
            card.depends_on_unparsed = not deps

        if "needs_api" in by_name:
            tokens: list[str] = []
            for index in by_name["needs_api"]:
                for value in _candidate_values(raw, markers, index, "needs_api"):
                    if PATH_TOKEN_RE.match(value) and value not in tokens:
                        tokens.append(value)
            card.needs_api = tokens
            card.needs_api_unparsed = not tokens

        accept_indices = [
            index
            for name in ACCEPTANCE_NAMES
            for index in by_name.get(name, [])
        ]
        if accept_indices:
            candidates: list[str] = []
            usable = False
            for index in accept_indices:
                for value in _candidate_values(raw, markers, index, "acceptance"):
                    candidates.append(value)
                    path, _criteria = split_acceptance(value)
                    if path and ACCEPT_PATH_RE.match(path):
                        usable = True
            card.acceptance = candidates[0] if candidates else None
            card.acceptance_unparsed = not usable

        # --- step 2a: scope / permission / snapshot (additive) ---
        if "scope" in by_name:
            card.scope_declared = True
            values = [
                value
                for index in by_name["scope"]
                for value in _candidate_values(raw, markers, index, "scope")
            ]
            card.scope = _choice_value(values, SCOPES)
            card.scope_unparsed = card.scope is None

        if "permission" in by_name:
            card.permission_declared = True
            values = [
                value
                for index in by_name["permission"]
                for value in _candidate_values(raw, markers, index, "permission")
            ]
            card.permission = _choice_value(values, PERMISSIONS)
            card.permission_unparsed = card.permission is None

        snapshot_indices = [
            index
            for name in SNAPSHOT_NAMES
            for index in by_name.get(name, [])
        ]
        if snapshot_indices:
            card.snapshot_declared = True
            paths: list[str] = []
            invalid: list[str] = []
            for index in snapshot_indices:
                for value in _candidate_values(raw, markers, index, "snapshot"):
                    for token in _snapshot_tokens(value):
                        if SNAPSHOT_PATH_RE.match(token):
                            if token not in paths:
                                paths.append(token)
                        elif token not in invalid:
                            invalid.append(token)
            card.snapshot = paths
            card.snapshot_invalid = invalid
            card.snapshot_unparsed = not paths

        # --- step 3: [model] (additive) ---
        if "model" in by_name:
            card.model_declared = True
            values = [
                value
                for index in by_name["model"]
                for value in _candidate_values(raw, markers, index, "model")
            ]
            card.model = _model_value(values)
            card.model_unparsed = card.model is None

        # --- R5-FIX: [可写路径] — the resources the task may write ---
        writable_indices = [
            index
            for name in ("可写路径", "writable_paths")
            for index in by_name.get(name, [])
        ]
        if writable_indices:
            card.writable_paths_declared = True
            paths: list[str] = []
            for index in writable_indices:
                start = markers[index][1]
                end = len(raw)
                for next_index in range(index + 1, len(markers)):
                    if markers[next_index][2] in ("可写路径", "writable_paths"):
                        # another declaration of the same kind: the section
                        # continues, it is not the end of the list
                        continue
                    end = markers[next_index][0]
                    break
                for line in raw[start:end].split("\n"):
                    chunk = line.strip()
                    if not chunk:
                        if paths:
                            break
                        continue
                    tokens = [t for t in re.split(r"[\s,，]+", chunk) if t]
                    if not tokens or not all(is_writable_path(t) for t in tokens):
                        break
                    for token in tokens:
                        if token not in paths:
                            paths.append(token)
            card.writable_paths = paths
            card.writable_paths_unparsed = not paths
    except Exception:  # pragma: no cover - defensive, parsing must not raise
        card.task_id = None
        card.depends_on = []
        card.needs_api = []
        card.acceptance = None
        card.depends_on_unparsed = "depends_on" in raw.lower()
        card.needs_api_unparsed = "needs_api" in raw.lower()
        card.acceptance_unparsed = any(name in raw.lower() for name in ACCEPTANCE_NAMES)
        # a defensive fallback must not invent a permission decision: the
        # declaration flags stay honest, the values stay empty/unparsed
        lowered = raw.lower()
        card.scope = None
        card.permission = None
        card.snapshot = []
        card.snapshot_invalid = []
        card.scope_declared = "scope" in lowered
        card.permission_declared = "permission" in lowered
        card.snapshot_declared = any(name in lowered for name in SNAPSHOT_NAMES)
        card.scope_unparsed = card.scope_declared
        card.permission_unparsed = card.permission_declared
        card.snapshot_unparsed = card.snapshot_declared
        # a defensive fallback must not invent a model decision either
        card.model = None
        card.model_declared = "model" in lowered
        card.model_unparsed = card.model_declared
        # the same holds for the writable path declaration
        card.writable_paths = []
        card.writable_paths_declared = "可写路径" in raw or "writable_paths" in lowered
        card.writable_paths_unparsed = card.writable_paths_declared
    return card
