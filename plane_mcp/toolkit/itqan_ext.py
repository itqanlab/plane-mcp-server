"""Use our Plane server add-on (server_ext/itqan_ext, PMCP-26/27) when the deployment has it.

Plane Community's v1 list ignores filters and returns the whole board, so without help the MCP
downloads every work item and filters locally (pql_fallback). Our self-hosted Plane carries an
add-on under /api/v1/itqan/ that filters, counts and walks trees in SQL. This module:

- detects the add-on once per Plane base URL (GET /api/v1/itqan/ping/),
- turns the pql subset pql_fallback understands into the add-on's query parameters,
- calls the add-on with the MCP's own API key, session and timeout.

Anything it can't translate returns None, and the caller keeps today's path. A stock Plane
answers the ping with 404, so the fork still works everywhere else.
"""

from __future__ import annotations

import re
from typing import Any

from plane.errors.errors import HttpError

from .pql_fallback import Unevaluable, parse

_AVAILABLE: dict[str, bool] = {}

# pql field -> (equality param, inequality param). None means that direction is not offered.
_LIST_PARAMS: dict[str, tuple[str | None, str | None]] = {
    "state": ("state", "state_not"),
    "priority": ("priority", None),
    "parent": ("parent", None),
    "label": ("label", None),
    "labels": ("label", None),
    "type_id": ("type_id", None),
    "sequence_id": ("sequence_id", None),
    "state_group": ("state_group", "state_group_not"),
}
# Word clauses (`title ~ "x"`, `text ~ "x"`) -> the add-on's any-of-the-words filters.
_WORD_PARAMS = {"name": "title", "text": "text"}
_DATE_PARAMS = {
    ("updated_at", "<"): "updated_before",
    ("updated_at", ">"): "updated_after",
    ("created_at", "<"): "created_before",
    ("created_at", ">"): "created_after",
}
# The MCP's count group_by values -> the add-on's.
GROUP_BY = {
    "state_id": "state",
    "state__group": "state_group",
    "priority": "priority",
    "labels__id": "label",
    "assignees__id": "assignee",
    "": "state",
}
# The MCP's order_by values -> the add-on's.
ORDER_BY = {
    "": "-sequence_id",
    "sequence_id": "sequence_id",
    "-sequence_id": "-sequence_id",
    "updated_at": "updated_at",
    "-updated_at": "-updated_at",
    "created_at": "created_at",
    "-created_at": "-created_at",
    "priority": "priority",
}


def _base(client: Any) -> str:
    """The Plane origin. The SDK's config.base_path already ends in /api/v1; api_root is the bare origin."""
    config = client.work_items.config
    root = getattr(config, "api_root", None)
    if isinstance(root, str) and root:
        return root.rstrip("/")
    base = config.base_path.rstrip("/")
    return base.removesuffix("/api/v1")


def ext_get(client: Any, path: str, params: dict[str, Any] | None = None) -> Any:
    """GET /api/v1/itqan/<path>/ with the MCP's key, session and timeout. Raises HttpError."""
    resource = client.work_items
    url = f"{_base(client)}/api/v1/itqan/{path.strip('/')}/"
    response = resource.session.get(
        url, headers=resource._headers(), params=params or None, timeout=resource.config.timeout
    )
    return resource._handle_response(response)


def available(client: Any) -> bool:
    """True when this Plane serves the add-on. A definite answer is cached per base URL."""
    config = getattr(getattr(client, "work_items", None), "config", None)
    if not isinstance(getattr(config, "base_path", None), str):
        return False  # not a real SDK client (a test double): keep the stock paths
    base = _base(client)
    if base in _AVAILABLE:
        return _AVAILABLE[base]
    try:
        body = ext_get(client, "ping")
    except HttpError as exc:
        if exc.status_code == 404:  # noqa: PLR2004
            _AVAILABLE[base] = False
        return False
    except Exception:  # noqa: BLE001 - a network blip is not an answer; try again next call
        return False
    found = isinstance(body, dict) and body.get("itqan_ext") is True
    _AVAILABLE[base] = found
    return found


def pql_params(pql: str) -> dict[str, str] | None:
    """The add-on's query parameters for a pql, or None when any clause can't be sent exactly.

    Takes pql after rewrite_child_of, so childOf is already `parent = "<uuid>"`.
    """
    if not (pql or "").strip():
        return {}
    try:
        clauses = parse(pql)
    except Unevaluable:
        return None
    params: dict[str, list[str]] = {}
    for field, op, values in clauses:
        if op == "~":
            name = _WORD_PARAMS.get(field)
            if name is None or name in params or any("," in v or not v.strip() for v in values):
                return None  # the add-on splits words on commas
            params[name] = [v.strip() for v in values]
            continue
        if (field, op) in _DATE_PARAMS:
            name = _DATE_PARAMS[(field, op)]
            if name in params:
                return None
            params[name] = values
            continue
        pair = _LIST_PARAMS.get(field)
        if pair is None:
            return None
        name = pair[0] if op in ("=", "IN") else pair[1] if op in ("!=", "NOT IN") else None
        if name is None or name in params:
            return None
        params[name] = values
    return {name: ",".join(values) for name, values in params.items()}


def keep_fields(rows: list[dict[str, Any]], fields: str | None) -> list[dict[str, Any]]:
    """Trim rows to the asked fields; identifier and state_name stay, they are what agents read."""
    if not fields:
        return rows
    keep = {f.strip() for f in fields.split(",") if f.strip()} | {"identifier", "state_name"}
    return [{k: v for k, v in row.items() if k in keep} for row in rows]


def server_list(
    client: Any,
    workspace_slug: str,
    project_id: str,
    params: dict[str, str],
    *,
    per_page: int = 0,
    cursor: str = "",
    order_by: str = "",
    fields: str | None = None,
) -> dict[str, Any] | None:
    """One page from the add-on's query endpoint in the MCP's page shape, or None to fall back."""
    if order_by not in ORDER_BY:
        return None
    query = {**params, "order_by": ORDER_BY[order_by]}
    if per_page:
        query["per_page"] = str(per_page)
    if cursor:
        query["cursor"] = cursor
    body = ext_get(client, f"workspaces/{workspace_slug}/projects/{project_id}/work-items/query", query)
    return {
        "results": keep_fields(body["results"], fields),
        "count": body["count"],
        "total_count": body["total_count"],
        "next_cursor": body["next_cursor"],
        "pql_applied": "server",
    }


def server_count(
    client: Any, workspace_slug: str, project_id: str, params: dict[str, str], group_by: str
) -> dict[str, Any] | None:
    if group_by not in GROUP_BY:
        return None
    body = ext_get(
        client,
        f"workspaces/{workspace_slug}/projects/{project_id}/work-items/count",
        {**params, "group_by": GROUP_BY[group_by]},
    )
    return {**body, "counted": "server"}


def server_tree(client: Any, workspace_slug: str, project_id: str, ref: str, depth: int = 0) -> dict[str, Any]:
    params = {"depth": str(depth)} if depth else None
    return ext_get(client, f"workspaces/{workspace_slug}/projects/{project_id}/work-items/{ref}/tree", params)


def server_search(
    client: Any,
    workspace_slug: str,
    words: list[str],
    *,
    project: str = "",
    state_params: dict[str, str] | None = None,
    per_page: int = 0,
    cursor: str = "",
    order_by: str = "",
    fields: str | None = None,
) -> dict[str, Any] | None:
    """Every work item whose title has any of the words, across the caller's projects, paged."""
    if order_by not in ORDER_BY:
        return None
    query: dict[str, str] = {"q": ",".join(words), "order_by": ORDER_BY[order_by], **(state_params or {})}
    if project:
        query["project"] = project
    if per_page:
        query["per_page"] = str(per_page)
    if cursor:
        query["cursor"] = cursor
    body = ext_get(client, f"workspaces/{workspace_slug}/work-items/search", query)
    keep = f"{fields},project_identifier" if fields else None
    return {**body, "results": keep_fields(body["results"], keep), "searched": "server"}


OPEN_STATES = re.compile(r"\b(openStates|activeStates|closedStates)\(\s*\)", re.IGNORECASE)
_STATE_FUNCS = {
    "openstates": '("backlog", "unstarted", "started")',
    "activestates": '("unstarted", "started")',
    "closedstates": '("completed", "cancelled")',
}


def expand_state_functions(pql: str) -> str:
    """openStates(), activeStates() and closedStates() as their state group lists."""
    return OPEN_STATES.sub(lambda m: _STATE_FUNCS[m.group(1).lower()], pql or "")


def search_state_params(pql: str) -> dict[str, str] | str:
    """search's pql: stateGroup clauses only. Returns the add-on params, or an error text."""
    if not (pql or "").strip():
        return {}
    params = pql_params(expand_state_functions(pql))
    if params is None or set(params) - {"state_group", "state_group_not"}:
        return (
            "search takes stateGroup clauses only in pql, e.g. stateGroup IN openStates(). "
            "For other filters use list or count with project_id and pql."
        )
    return params


def search_words(query: str) -> list[str]:
    """'custody, عهدة' or 'custody OR عهدة' -> ['custody', 'عهدة']. A phrase stays one word."""
    parts = re.split(r",|\s+OR\s+", query or "", flags=re.IGNORECASE)
    return [p.strip().strip("\"'").strip() for p in parts if p.strip().strip("\"'").strip()]


def server_relations(client: Any, workspace_slug: str, project_id: str, ref: str) -> dict[str, Any]:
    return ext_get(client, f"workspaces/{workspace_slug}/projects/{project_id}/work-items/{ref}/relations")


DONE_GROUPS = ("completed", "cancelled")


def local_tree(
    rows: list[dict[str, Any]], states: dict[str, tuple[str, str]], root_id: str, prefix: str, depth: int = 0
) -> dict[str, Any]:
    """The tree endpoint's answer built from a full board download, for a Plane without the add-on.

    rows: every work item of the project (id, sequence_id, name, state, priority, parent).
    states: state id -> (name, group). blocked_by is not available on this path.
    """
    children: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("parent"):
            children.setdefault(str(row["parent"]), []).append(row)
    found: list[dict[str, Any]] = []
    seen = {root_id}
    level, frontier = 1, [root_id]
    while frontier and (not depth or level <= depth):
        nxt = []
        for parent_id in frontier:
            for row in children.get(parent_id, []):
                rid = str(row["id"])
                if rid in seen:
                    continue
                seen.add(rid)
                name, group = states.get(str(row.get("state")), ("(no state)", "(no group)"))
                found.append(
                    {
                        "id": rid,
                        "identifier": f"{prefix}-{row.get('sequence_id')}",
                        "sequence_id": row.get("sequence_id"),
                        "name": row.get("name"),
                        "state_name": name,
                        "state_group": group,
                        "priority": row.get("priority"),
                        "parent": str(row["parent"]),
                        "depth": level,
                    }
                )
                nxt.append(rid)
        frontier, level = nxt, level + 1
    by_state: dict[str, int] = {}
    by_group: dict[str, int] = {}
    for row in found:
        by_state[row["state_name"]] = by_state.get(row["state_name"], 0) + 1
        by_group[row["state_group"]] = by_group.get(row["state_group"], 0) + 1
    return {
        "root": {"id": root_id},
        "total": len(found),
        "by_state": dict(sorted(by_state.items(), key=lambda kv: -kv[1])),
        "by_state_group": dict(sorted(by_group.items(), key=lambda kv: -kv[1])),
        "not_done": [r["identifier"] for r in found if r["state_group"] not in DONE_GROUPS],
        "results": found,
        "source": "client (no server add-on; blocked_by not included)",
    }
