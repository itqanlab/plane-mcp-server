"""Query parameters for the itqan_ext endpoints, parsed without Django.

Kept free of Django imports so the parsing and the tree assembly can be unit tested in the
MCP repo's own test run, with no Plane checkout.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timezone
from typing import Any

# Query parameter -> how it filters. Every list value is a comma-separated string.
LIST_FIELDS = (
    "state",
    "state_not",
    "state_group",
    "state_group_not",
    "priority",
    "parent",
    "label",
    "type_id",
    "sequence_id",
    "assignee",
)
# Word filters: a row matches when it contains ANY of the words, case ignored.
# title looks at the name; text looks at the name and the description.
WORD_FIELDS = ("title", "text")
MAX_WORDS = 20
DATE_FIELDS = ("updated_before", "updated_after", "created_before", "created_after")

STATE_GROUPS = ("backlog", "unstarted", "started", "completed", "cancelled", "triage")
PRIORITIES = ("urgent", "high", "medium", "low", "none")
GROUP_BY = ("state", "state_group", "priority", "parent", "label", "assignee")
ORDER_BY = {
    "sequence_id": "sequence_id",
    "-sequence_id": "-sequence_id",
    "updated_at": "updated_at",
    "-updated_at": "-updated_at",
    "created_at": "created_at",
    "-created_at": "-created_at",
    "priority": "priority",
}
DONE_GROUPS = ("completed", "cancelled")

MAX_PER_PAGE = 500
DEFAULT_PER_PAGE = 100
MAX_DEPTH = 10

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
IDENT_RE = re.compile(r"^(?P<project>[A-Za-z][A-Za-z0-9]*)-(?P<seq>\d+)$")


class ParamError(ValueError):
    """A query parameter the endpoint refuses, with the name of the parameter."""

    def __init__(self, param: str, message: str):
        super().__init__(f"{param}: {message}")
        self.param = param
        self.message = message


def split_list(raw: str | None) -> list[str]:
    if raw is None:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def is_uuid(value: str) -> bool:
    return bool(UUID_RE.match(value))


def parse_identifier(value: str) -> tuple[str, int] | None:
    """'HLMNA-1630' -> ('HLMNA', 1630); anything else -> None."""
    match = IDENT_RE.match(value.strip())
    if not match:
        return None
    return match.group("project").upper(), int(match.group("seq"))


def parse_date(param: str, raw: str) -> datetime:
    """An ISO date or datetime. A bare date means midnight UTC."""
    text = raw.strip()
    try:
        if len(text) == 10:
            return datetime.combine(date.fromisoformat(text), time.min, tzinfo=timezone.utc)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ParamError(param, f"not an ISO date or datetime: {raw!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_filters(query: dict[str, Any]) -> dict[str, Any]:
    """Validate the filter parameters of query/ and count/.

    Returns {param: [values]} for list filters and {param: datetime} for dates. Unknown
    parameters other than paging and grouping are refused, so a typo never silently
    matches the whole board.
    """
    paging = {"per_page", "cursor", "order_by", "group_by", "fields"}
    allowed = set(LIST_FIELDS) | set(WORD_FIELDS) | set(DATE_FIELDS) | paging
    unknown = sorted(set(query) - allowed)
    if unknown:
        raise ParamError(unknown[0], f"unknown filter; allowed: {', '.join(sorted(allowed))}")

    filters: dict[str, Any] = {}
    for name in LIST_FIELDS:
        values = split_list(query.get(name))
        if not values:
            continue
        if name in ("state_group", "state_group_not"):
            bad = [v for v in values if v.lower() not in STATE_GROUPS]
            if bad:
                raise ParamError(name, f"{bad[0]!r} is not one of {', '.join(STATE_GROUPS)}")
            values = [v.lower() for v in values]
        elif name == "priority":
            bad = [v for v in values if v.lower() not in PRIORITIES]
            if bad:
                raise ParamError(name, f"{bad[0]!r} is not one of {', '.join(PRIORITIES)}")
            values = [v.lower() for v in values]
        elif name == "sequence_id":
            try:
                values = [int(v) for v in values]
            except ValueError as exc:
                raise ParamError(name, "takes whole numbers") from exc
        elif name == "type_id":
            bad = [v for v in values if not is_uuid(v)]
            if bad:
                raise ParamError(name, f"{bad[0]!r} is not a uuid")
        elif name == "parent":
            bad = [v for v in values if not is_uuid(v) and parse_identifier(v) is None]
            if bad:
                raise ParamError(name, f"{bad[0]!r} is neither a uuid nor PROJ-N")
        filters[name] = values

    for name in WORD_FIELDS:
        words = parse_words(name, query.get(name))
        if words:
            filters[name] = words

    for name in DATE_FIELDS:
        raw = query.get(name)
        if raw:
            filters[name] = parse_date(name, raw)
    return filters


def parse_words(param: str, raw: str | None) -> list[str]:
    """Comma-separated words for a word filter, trimmed, duplicates dropped, order kept."""
    words: list[str] = []
    for word in split_list(raw):
        if word.lower() not in (w.lower() for w in words):
            words.append(word)
    if len(words) > MAX_WORDS:
        raise ParamError(param, f"at most {MAX_WORDS} words")
    return words


SEARCH_PARAMS = ("q", "in", "project", "state_group", "state_group_not", "per_page", "cursor", "order_by")


def parse_search(query: dict[str, Any]) -> dict[str, Any]:
    """The workspace search: q (words, any of them), in (title or text), project, state groups.

    project takes project uuids or identifiers (HLMNA), comma separated.
    """
    unknown = sorted(set(query) - set(SEARCH_PARAMS))
    if unknown:
        raise ParamError(unknown[0], f"unknown parameter; allowed: {', '.join(SEARCH_PARAMS)}")
    words = parse_words("q", query.get("q"))
    if not words:
        raise ParamError("q", "give at least one word")
    where = (query.get("in") or "title").strip().lower()
    if where not in WORD_FIELDS:
        raise ParamError("in", f"one of {', '.join(WORD_FIELDS)}")
    out: dict[str, Any] = {where: words}
    projects = split_list(query.get("project"))
    if projects:
        out["project"] = projects
    for name in ("state_group", "state_group_not"):
        values = [v.lower() for v in split_list(query.get(name))]
        bad = [v for v in values if v not in STATE_GROUPS]
        if bad:
            raise ParamError(name, f"{bad[0]!r} is not one of {', '.join(STATE_GROUPS)}")
        if values:
            out[name] = values
    return out


def parse_paging(query: dict[str, Any]) -> tuple[int, int, str]:
    """(per_page, offset, order_by). The cursor is a plain offset."""
    raw_per_page = query.get("per_page") or DEFAULT_PER_PAGE
    try:
        per_page = int(raw_per_page)
    except (TypeError, ValueError) as exc:
        raise ParamError("per_page", "takes a whole number") from exc
    if per_page < 1:
        raise ParamError("per_page", "must be at least 1")
    per_page = min(per_page, MAX_PER_PAGE)

    raw_cursor = query.get("cursor") or "0"
    try:
        offset = int(raw_cursor)
    except (TypeError, ValueError) as exc:
        raise ParamError("cursor", "pass the next_cursor value of the previous page") from exc
    if offset < 0:
        raise ParamError("cursor", "must not be negative")

    order_by = query.get("order_by") or "-sequence_id"
    if order_by not in ORDER_BY:
        raise ParamError("order_by", f"one of {', '.join(ORDER_BY)}")
    return per_page, offset, ORDER_BY[order_by]


def parse_group_by(query: dict[str, Any]) -> str:
    group_by = query.get("group_by") or "state"
    if group_by not in GROUP_BY:
        raise ParamError("group_by", f"one of {', '.join(GROUP_BY)}")
    return group_by


def parse_depth(query: dict[str, Any]) -> int:
    raw = query.get("depth")
    if raw in (None, ""):
        return MAX_DEPTH
    try:
        depth = int(raw)
    except (TypeError, ValueError) as exc:
        raise ParamError("depth", "takes a whole number") from exc
    if depth < 1:
        raise ParamError("depth", "must be at least 1")
    return min(depth, MAX_DEPTH)


def assemble_tree(root_id: str, nodes: list[dict[str, Any]], blocked_by: dict[str, list[str]]) -> dict[str, Any]:
    """Totals and the not-done list for a subtree.

    nodes: one dict per descendant with at least id, depth, state_name, state_group.
    blocked_by: descendant id -> ids it is blocked by.
    """
    by_state: dict[str, int] = {}
    by_group: dict[str, int] = {}
    not_done: list[str] = []
    rows = []
    for node in sorted(nodes, key=lambda n: (n["depth"], n.get("sequence_id") or 0)):
        state = node.get("state_name") or "(no state)"
        group = node.get("state_group") or "(no group)"
        by_state[state] = by_state.get(state, 0) + 1
        by_group[group] = by_group.get(group, 0) + 1
        if group not in DONE_GROUPS:
            not_done.append(node.get("identifier") or node["id"])
        rows.append({**node, "blocked_by": blocked_by.get(node["id"], [])})
    return {
        "root": root_id,
        "total": len(rows),
        "by_state": dict(sorted(by_state.items(), key=lambda kv: -kv[1])),
        "by_state_group": dict(sorted(by_group.items(), key=lambda kv: -kv[1])),
        "not_done": not_done,
        "results": rows,
    }
