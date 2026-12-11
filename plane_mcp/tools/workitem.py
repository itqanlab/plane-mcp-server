"""Work items: the core issue/task/epic record.

`state__group` is a valid `group_by` value for the count action but is NOT a
filterable PQL field. The two vocabularies are documented separately below;
merging them teaches the model to filter on a field the API rejects.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal, get_args

from fastmcp import FastMCP
from fastmcp.utilities.logging import get_logger
from plane.errors.errors import HttpError
from plane.models.enums import PriorityEnum
from plane.models.query_params import (
    RetrieveQueryParams,
    WorkItemCountQueryParams,
    WorkItemQueryParams,
)
from plane.models.work_items import (
    CreateWorkItem,
    PaginatedWorkItemResponse,
    UpdateWorkItem,
    WorkItem,
    WorkItemDetail,
    WorkItemSearch,
)
from pydantic import Field

from plane_mcp.client import get_plane_client_context
from plane_mcp.pql_reference import PQL_FIELD_HINT
from plane_mcp.toolkit import (
    Action,
    build_annotations,
    build_description,
    coerce_list,
    envelope,
    ids_of,
    itqan_ext,
    missing,
    one_of,
    opt,
    page_params,
    pql_failure,
    rich_text,
)
from plane_mcp.toolkit.identifiers import resolve_workitem, split_identifier
from plane_mcp.toolkit.label_types import is_label_type, label_of, label_type_pql
from plane_mcp.toolkit.paging import dump_results
from plane_mcp.toolkit.pql_fallback import (
    Unevaluable,
    apply_fallback,
    clause_columns,
    count_board,
    edition_refuses_pql,
    filter_board,
    missing_fields,
    rewrite_child_of,
)
from plane_mcp.toolkit.text import DEFAULT_BODY_CHARS, ESCAPED_WARNING, looks_escaped, plain_text, truncate
from plane_mcp.toolkit.triage import (
    MAX_TICKETS,
    SCHEMA_KEYWORDS,
    cited_paths,
    comment_facts,
    decision_words,
    flat,
    keyword_hits,
    vague_scope,
)

logger = get_logger(__name__)

NAME = "workitem"
TITLE = "Work items"

PRIORITIES = get_args(PriorityEnum)

WRITE_FIELDS = (
    "name",
    "assignees",
    "labels",
    "type_id",
    "point",
    "description_html",
    "description_stripped",
    "priority",
    "start_date",
    "target_date",
    "sort_order",
    "is_draft",
    "parent",
    "state",
    "estimate_point",
    "external_source",
    "external_id",
)
QUERY_FIELDS = ("order_by", "per_page", "cursor", "expand", "fields", "external_id", "external_source")

ACTIONS = (
    Action(
        "list",
        optional=("project_id", "pql", *QUERY_FIELDS),
        note="omit project_id to search the whole workspace",
        read=True,
    ),
    Action("list_archived", ("project_id",), ("pql", *QUERY_FIELDS), read=True),
    Action(
        "retrieve",
        ("project_id", "workitem_id"),
        ("expand", "fields", "external_id", "external_source", "order_by"),
        read=True,
    ),
    Action(
        "retrieve_by_identifier",
        ("workitem_identifier",),
        ("expand", "fields", "external_id", "external_source", "order_by"),
        note="identifier is PROJECT-N, e.g. ENG-42",
        read=True,
    ),
    Action(
        "body",
        ("workitem_identifier",),
        ("chars",),
        note="the description as plain text with its state name, cut to chars (default 1500, 0 for all)",
        read=True,
    ),
    Action(
        "triage",
        ("workitem_identifiers",),
        ("comments", "keywords", "path_prefixes"),
        note="pre-pick facts for up to 25 PROJ-N tickets in one call; comments=true adds comment counts",
        read=True,
    ),
    Action(
        "search",
        ("query",),
        ("project_id", "pql", "per_page", "cursor", "fields", "order_by", "expand", "external_id", "external_source"),
        note="title words, any of them ('custody, عهدة'); every match, paged, with totals; optional project_id "
        "(uuid or HLMNA) and pql stateGroup only. Plane alone caps it at 10",
        read=True,
    ),
    Action(
        "count",
        optional=("project_id", "pql", "group_by", "sub_group_by"),
        note="counts the whole workspace unless project_id narrows it",
        read=True,
    ),
    Action(
        "tree",
        ("workitem_identifier",),
        ("depth",),
        note="subtree of PROJ-N: state totals, not-done ids, blocked_by",
        read=True,
    ),
    Action("create", ("project_id", "name"), WRITE_FIELDS[1:]),
    Action(
        "update",
        optional=("project_id", "workitem_id", "workitem_identifier", *WRITE_FIELDS),
        note="name the item by project_id + workitem_id or by workitem_identifier (PROJ-N), not both; "
        "only the fields you pass are changed",
    ),
    Action("delete", ("project_id", "workitem_id"), destructive=True),
    Action(
        "archive",
        ("project_id", "workitem_id"),
        ("archive",),
        note="archive defaults to true; pass archive=false to unarchive. Only completed or "
        "cancelled items can be archived",
    ),
    Action(
        "manage_assignee",
        ("project_id", "workitem_id"),
        ("add_user_id", "remove_user_id"),
        note="each takes one id or several; the list is merged, not replaced, and removals apply first",
    ),
    Action(
        "manage_label",
        ("project_id", "workitem_id"),
        ("add_label_id", "remove_label_id"),
        note="each takes one id or several; the list is merged, not replaced, and removals apply first",
    ),
)

GROUP_BY_VALUES = (
    "state_id",
    "state__group",
    "priority",
    "project_id",
    "type_id",
    "labels__id",
    "assignees__id",
    "issue_module__module_id",
    "release_work_items__release_id",
    "cycle_id",
    "milestone_id",
    "created_by",
    "target_date",
    "start_date",
)

# A full work item row is ~3.7 KB, almost all of it description_html. An agent listing a
# board to decide what to pick needs none of that: 20 rows were 75 KB measured on a live
# board. List rows are compact unless the caller asks, and writes confirm instead of echoing.
COMPACT_ROW = "id,sequence_id,name,state,priority,parent,labels,assignees,target_date,updated_at"


def external_lookup(get: Any, path: str, external_source: str, external_id: str, fields: str | None) -> dict[str, Any]:
    """One project's work item by external_source + external_id, as a one-row (or empty) list.

    With both params Plane answers the single item, or 404, instead of a page, so the SDK's
    `work_items.list()` fails PaginatedWorkItemResponse validation on every match (PMCP-24;
    the SDK always validates a page, a plane-python-sdk issue). Read it raw instead.
    """
    try:
        raw = get(path, params={"external_source": external_source, "external_id": external_id})
    except HttpError as exc:
        if exc.status_code == 404:  # noqa: PLR2004
            raw = None
        else:
            raise
    if isinstance(raw, dict) and isinstance(raw.get("results"), list):
        rows = raw["results"]
    elif isinstance(raw, dict) and raw.get("id"):
        rows = [raw]
    else:
        rows = []
    if fields:
        keep = {f.strip() for f in fields.split(",") if f.strip()}
        rows = [{k: v for k, v in row.items() if k in keep} for row in rows]
    return {
        "results": rows,
        "count": len(rows),
        "total_count": len(rows),
        "next_cursor": None,
        "next_page_results": False,
        "lookup": "external_id",
    }


WRITE_ECHO = ("id", "sequence_id", "name", "state", "priority", "parent", "updated_at")


# Never echoed: the description is reported by size and escaping instead.
NOT_ECHOED = {"description_html", "description_stripped"}


def _confirm(item: Any, state_names: dict[str, str] | None = None, written: Any = ()) -> dict[str, Any]:
    """What a write needs to confirm: the item and the fields that decide what it is now.

    Every field the call wrote comes back as Plane stored it, so the caller can check an
    assignee or a date without reading the item again. Names the state when the project's
    states are known, and flags a description that was stored as escaped markup -- the write
    succeeds either way, so only the read-back can tell.
    """
    data = item.model_dump() if hasattr(item, "model_dump") else dict(item or {})
    out = {field: data.get(field) for field in WRITE_ECHO}
    for field in written:
        if field in NOT_ECHOED or field in out or field not in data:
            continue
        out[field] = ids_of(data[field]) if field in ("assignees", "labels") else data[field]
    if state_names is not None:
        out["state_name"] = state_names.get(str(data.get("state")))
    out["description_chars"] = len(data.get("description_html") or "")
    out["description_escaped"] = looks_escaped(data.get("description_html"))
    if out["description_escaped"]:
        out["warning"] = ESCAPED_WARNING.format(field="description_html")
    return out


_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def _project_states(client: Any, workspace_slug: str, project_id: str) -> dict[str, str]:
    """State uuid -> name for one project."""
    states = client.states.list(workspace_slug=workspace_slug, project_id=project_id).results
    return {str(state.id): str(state.name) for state in states or []}


def _state_id(state: str, state_names: dict[str, str]) -> str:
    """A state given by uuid or by name (any case), as a uuid. Error string if unknown."""
    if _UUID.match(state):
        return state
    by_name = {name.lower(): state_id for state_id, name in state_names.items()}
    if state.strip().lower() in by_name:
        return by_name[state.strip().lower()]
    return f"Error: unknown state {state!r} on this project. Known states: {', '.join(sorted(state_names.values()))}."


def _assignee_ids(client: Any, workspace_slug: str, project_id: str, values: list[str]) -> list[str] | str:
    """Assignees given by uuid, email or display name (any case, a leading @ ignored), as uuids.

    Only a value that is not a uuid pays for the members call. An unknown or ambiguous value
    is an error string that lists the members, so the caller can retry without a lookup.
    """
    if all(_UUID.match(str(value)) for value in values):
        return values
    members = [
        member
        for member in client.projects.get_members(workspace_slug=workspace_slug, project_id=project_id)
        if member.is_active is not False
    ]
    ids: list[str] = []
    for value in values:
        if _UUID.match(str(value)):
            ids.append(str(value))
            continue
        wanted = str(value).strip().lstrip("@").lower()
        found = {
            str(member.id)
            for member in members
            if wanted in ((member.email or "").lower(), (member.display_name or "").lower())
        }
        if len(found) != 1:
            known = ", ".join(sorted(f"{member.display_name} <{member.email}>" for member in members))
            problem = "matches more than one member" if found else "is not a member of this project"
            return f"Error: assignee {value!r} {problem}. Nothing was written. Members: {known}."
        ids.extend(found)
    return ids


def _sparse(item: Any, fields: str, expand: str = "") -> Any:
    """A retrieve with `fields` returns those keys and no others.

    Plane honours the sparse fieldset, but the SDK model then fills every key it was not sent
    with null, so one requested field came back with ~30 empty ones. Dump only what was asked
    for (and what was expanded), keeping a requested key even when its value is null.
    """
    if not fields or fields == "all" or not hasattr(item, "model_dump"):
        return item
    requested = {name.strip() for name in f"{fields},{expand}".split(",")} - {""}
    return item.model_dump(include=requested)


FOOTER = (
    "list returns compact rows (" + COMPACT_ROW + ") unless fields is given; fields=all returns "
    "every field. create, update, manage_assignee and manage_label return a short confirmation; retrieve "
    "for the full item. "
    "retrieve with fields returns only the requested keys.\n"
    f"priority: {', '.join(PRIORITIES)}.\n"
    "state takes a uuid or a state name (any case) on create and update. assignees (and "
    "manage_assignee's add_user_id / remove_user_id) take a uuid, an email or a display name; an "
    "unknown name is refused with the project's members listed. The other UUID fields (labels, "
    "parent, type_id) need UUIDs -- list the relevant resource first if you only have a name. "
    "update also takes workitem_identifier (PROJ-N) in place of project_id + "
    "workitem_id. A write echoes every field it set as Plane stored it (assignees, labels, dates and "
    "the rest), so there is no need to read the item back; one that sets state also confirms with "
    "state_name. Every write "
    "flags description_escaped=true plus a warning when the description was stored as escaped "
    "markup.\n"
    "description_stripped is plain text and is wrapped into HTML on save; description_html wins "
    "if both are given.\n"
    "To clear a field on update: assignees=[] or labels=[], and start_date=null or "
    "target_date=null. A field you leave out is not changed.\n"
    "fields is a sparse fieldset: use `project`, not project_id, and `description_html`, not "
    "description.\n"
    "Where this Plane edition refuses pql (Community), list with a project_id filters client-side: "
    'field = "v", !=, IN, NOT IN joined by AND, and updated_at/created_at with <, <=, >, >= an ISO '
    "date. Rows then sort by priority (urgent first, newest first within it) and per_page caps them; "
    "order_by may be priority, -updated_at, updated_at, sequence_id or -sequence_id. Stale tickets: "
    'pql=\'state NOT IN ("Done","Cancelled") AND updated_at < "<today minus 14 days>"\'.\n'
    'Words: title ~ "a" OR title ~ "b" matches titles holding either; text ~ also reads '
    "descriptions. stateGroup takes a group or openStates() / closedStates().\n"
    f"count group_by and sub_group_by accept: {', '.join(GROUP_BY_VALUES)}. These are grouping "
    "keys only -- they are not PQL filter fields; filter with stateGroup instead."
)

LEGACY = {
    "list_work_items": "list",
    "list_archived_work_items": "list_archived",
    "retrieve_work_item": "retrieve",
    "retrieve_work_item_by_identifier": "retrieve_by_identifier",
    "search_work_items": "search",
    "count_work_items": "count",
    "create_work_item": "create",
    "update_work_item": "update",
    "delete_work_item": "delete",
    "manage_work_item_archive": "archive",
    "manage_work_item_assignee": "manage_assignee",
    "manage_work_item_label": "manage_label",
}


BODY_FIELDS = "name,state,priority,updated_at,description_html"


def _body(client: Any, workspace_slug: str, identifier: str, head: str, sequence: int, chars: int | None) -> Any:
    """One ticket's description as plain text, with what decides whether to read further."""
    try:
        item = client.work_items.retrieve_by_identifier(
            workspace_slug=workspace_slug,
            project_identifier=head,
            issue_identifier=sequence,
            params=RetrieveQueryParams(fields=BODY_FIELDS, expand="state"),
        )
    except HttpError as exc:
        if exc.status_code == 404:  # noqa: PLR2004
            return f"Error: work item {identifier} not found."
        raise
    data = item.model_dump(include={"name", "state", "priority", "updated_at", "description_html"})
    state = data.get("state")
    text = plain_text(data.get("description_html"))
    shown, truncated = truncate(text, DEFAULT_BODY_CHARS if chars is None else chars)
    return {
        "identifier": identifier.strip().upper(),
        "name": data.get("name"),
        "state": state.get("name") if isinstance(state, dict) else state,
        "priority": data.get("priority"),
        "updated_at": data.get("updated_at"),
        "text_chars": len(text),
        "truncated": truncated,
        "text": shown,
    }


COMMENT_PAGES = 5


def _all_comments(client: Any, workspace_slug: str, project_id: str, workitem_id: str) -> list[Any]:
    comments: list[Any] = []
    cursor = ""
    for _ in range(COMMENT_PAGES):
        page = client.work_items.comments.list(
            workspace_slug=workspace_slug,
            project_id=project_id,
            work_item_id=workitem_id,
            params=page_params(cursor, 100),
        )
        comments.extend(page.results or [])
        if not getattr(page, "next_page_results", False) or not getattr(page, "next_cursor", None):
            break
        cursor = page.next_cursor
    return comments


def _triage_row(
    client: Any,
    workspace_slug: str,
    identifier: str,
    with_comments: bool,
    keywords: list[str],
    prefixes: list[str],
) -> dict[str, Any]:
    """One ticket's Plane-side pre-pick facts. A ticket that fails to load says so; it never drops out."""
    row: dict[str, Any] = {"identifier": str(identifier).strip().upper()}
    parsed = split_identifier(str(identifier))
    if isinstance(parsed, str):
        return row | {"error": parsed.removeprefix("Error: ")}
    head, sequence = parsed
    try:
        item = client.work_items.retrieve_by_identifier(
            workspace_slug=workspace_slug,
            project_identifier=head,
            issue_identifier=sequence,
            params=RetrieveQueryParams(fields=f"id,project,{BODY_FIELDS}", expand="state"),
        )
    except HttpError as exc:
        return row | {"error": "not found" if exc.status_code == 404 else f"HTTP {exc.status_code}"}  # noqa: PLR2004
    data = item.model_dump(include={"id", "project", "name", "state", "priority", "updated_at", "description_html"})
    state = data.get("state")
    text = plain_text(data.get("description_html"))
    words = flat(text)
    name = data.get("name") or ""
    row |= {
        "name": name,
        "state": state.get("name") if isinstance(state, dict) else state,
        "priority": data.get("priority"),
        "updated_at": data.get("updated_at"),
        "text_chars": len(text),
        "keywords": keyword_hits(words, keywords),
        "paths": cited_paths(words, prefixes),
        "decision_words": decision_words(words),
        "vague_scope": vague_scope(words, name),
    }
    if with_comments:
        try:
            found = _all_comments(client, workspace_slug, str(data.get("project")), str(data.get("id")))
        except HttpError as exc:
            return row | {"error": f"comments: HTTP {exc.status_code}"}
        row |= comment_facts(found, data.get("updated_at"))
    return row


def _scoped_pql(pql: str, project_id: str) -> str:
    """Narrow a PQL filter to one project, since the count endpoint is workspace-wide."""
    if not project_id:
        return pql
    scope = f'project = "{project_id}"'
    return f"({pql}) AND {scope}" if pql else scope


def register(mcp: FastMCP) -> None:
    @mcp.tool(
        name=NAME,
        description=build_description("Work items -- issues, tasks and epics.", ACTIONS, FOOTER),
        annotations=build_annotations(TITLE, ACTIONS),
    )
    def workitem(  # noqa: PLR0911, PLR0912 - one branch per action is the point
        action: Literal[
            "list",
            "list_archived",
            "retrieve",
            "retrieve_by_identifier",
            "body",
            "triage",
            "search",
            "count",
            "tree",
            "create",
            "update",
            "delete",
            "archive",
            "manage_assignee",
            "manage_label",
        ],
        project_id: str = "",
        workitem_id: str = "",
        workitem_identifier: str = "",
        query: str = "",
        pql: Annotated[str, Field(description=PQL_FIELD_HINT)] = "",
        group_by: str = "",
        sub_group_by: str = "",
        name: str = "",
        assignees: list[str] | None = None,
        labels: list[str] | None = None,
        type_id: str = "",
        point: int = 0,
        description_html: str = "",
        description_stripped: str = "",
        priority: str = "",
        start_date: str | None = "",
        target_date: str | None = "",
        sort_order: float = 0,
        parent: str = "",
        state: str = "",
        estimate_point: str = "",
        add_user_id: str = "",
        remove_user_id: str = "",
        add_label_id: str = "",
        remove_label_id: str = "",
        external_source: str = "",
        external_id: str = "",
        order_by: str = "",
        expand: str = "",
        fields: str = "",
        cursor: str = "",
        per_page: int = 0,
        # None means the default length; 0 is a real value meaning "no cap".
        chars: int | None = None,
        workitem_identifiers: list[str] | None = None,
        comments: bool = False,
        keywords: list[str] | None = None,
        path_prefixes: list[str] | None = None,
        # Tri-state: False publishes a draft, unset leaves the flag alone.
        is_draft: bool | None = None,
        archive: bool | None = None,
        depth: int = 0,
    ) -> WorkItem | WorkItemDetail | WorkItemSearch | dict[str, Any] | list[Any] | str | None:
        client, workspace_slug = get_plane_client_context()

        if error := one_of("priority", priority, PRIORITIES):
            return error
        if error := one_of("group_by", group_by, GROUP_BY_VALUES):
            return error
        if error := one_of("sub_group_by", sub_group_by, GROUP_BY_VALUES):
            return error

        def retrieve_params() -> RetrieveQueryParams:
            return RetrieveQueryParams(
                expand=opt(expand),
                fields=opt(fields),
                external_id=opt(external_id),
                external_source=opt(external_source),
                order_by=opt(order_by),
            )

        def write_payload() -> dict[str, Any]:
            """The fields the caller supplied, and no others."""
            payload = {
                "name": opt(name),
                "assignees": coerce_list(assignees),
                "labels": coerce_list(labels),
                "type_id": opt(type_id),
                "point": opt(point),
                "description_html": rich_text(description_html, description_stripped),
                "priority": opt(priority),
                "start_date": opt(start_date),
                "target_date": opt(target_date),
                "sort_order": opt(sort_order),
                "is_draft": is_draft,
                "external_source": opt(external_source),
                "external_id": opt(external_id),
                "parent": opt(parent),
                "state": opt(state),
                "estimate_point": opt(estimate_point),
            }
            supplied = {field: value for field, value in payload.items() if value is not None}
            dates = {"start_date": start_date, "target_date": target_date}
            return supplied | {field: None for field, value in dates.items() if value is None}

        # An epic on an edition with no types is a label (see label_types): its type reads as one.
        pql = label_type_pql(pql)
        # openStates() and friends as plain state group lists, which every path can answer.
        pql = itqan_ext.expand_state_functions(pql)

        def client_pql(text: str) -> str | dict[str, Any]:
            """The pql the client-side filter evaluates: childOf("PROJ-N") as parent = "<uuid>"."""

            def parent_id(identifier: str) -> str:
                found = resolve_workitem(client, workspace_slug, identifier)
                return found if isinstance(found, str) else found[1]

            try:
                return rewrite_child_of(text, parent_id)
            except Unevaluable as exc:
                return {"error": f"childOf cannot be evaluated: {exc}."}

        if action in ("list", "list_archived"):
            if action == "list_archived" and not project_id:
                return missing(action, "project_id")
            fields = "" if fields == "all" else (fields or COMPACT_ROW)
            if action == "list" and (external_id or external_source):
                if not (external_id and external_source):
                    return missing(action, "both external_source and external_id (a lookup needs the pair)")
                if not project_id:
                    return missing(action, "project_id (an external id is looked up within one project)")
                if pql:
                    return {"error": "pass either pql or external_source + external_id, not both"}
                return external_lookup(
                    client.work_items._get,
                    f"{workspace_slug}/projects/{project_id}/work-items",
                    external_source,
                    external_id,
                    opt(fields),
                )
            # Our Plane filters in SQL (server_ext). Use it when the whole pql translates exactly.
            if action == "list" and project_id and pql and itqan_ext.available(client):
                local = client_pql(pql)
                if isinstance(local, dict):
                    return local
                ext_params = itqan_ext.pql_params(local)
                if ext_params is not None:
                    page = itqan_ext.server_list(
                        client,
                        workspace_slug,
                        project_id,
                        ext_params,
                        per_page=per_page,
                        cursor=cursor,
                        order_by=order_by,
                        fields=opt(fields),
                    )
                    if page is not None:
                        return page
            # The pql check below reads the clause columns off every row, so ask the server for
            # them too, then hand back only the columns the caller asked for.
            asked = fields
            if pql and fields:
                fields = ",".join(sorted({*fields.split(","), *clause_columns(pql)}))
            params = WorkItemQueryParams(
                pql=opt(pql),
                order_by=opt(order_by),
                per_page=opt(per_page),
                cursor=opt(cursor),
                expand=opt(expand),
                fields=opt(fields),
                external_id=opt(external_id),
                external_source=opt(external_source),
            )
            try:
                if action == "list_archived":
                    response = client.work_items.list_archived(
                        workspace_slug=workspace_slug, project_id=project_id, params=params
                    )
                elif project_id:
                    response: PaginatedWorkItemResponse = client.work_items.list(
                        workspace_slug=workspace_slug, project_id=project_id, params=params
                    )
                else:
                    response = client.work_items.list_workspace(workspace_slug=workspace_slug, params=params)
            except HttpError as exc:
                failure = pql_failure("workitem", action, pql, exc)
                if failure and action == "list" and project_id and edition_refuses_pql(failure["error"]):
                    # Community 1.4+ refuses pql outright. Plane's own advice is to filter
                    # client-side, so do it here rather than make every caller re-implement it.
                    local = client_pql(pql)
                    if isinstance(local, dict):
                        return local
                    return filter_board(
                        lambda page_cursor: client.work_items.list(
                            workspace_slug=workspace_slug,
                            project_id=project_id,
                            params=WorkItemQueryParams(per_page=100, cursor=page_cursor, expand=opt(expand)),
                        ),
                        lambda: client.states.list(workspace_slug=workspace_slug, project_id=project_id).results,
                        local,
                        opt(fields),
                        dump_results,
                        order_by=opt(order_by),
                        limit=per_page,
                    )
                if failure:
                    return failure
                raise
            page = envelope(response, opt(fields))
            if pql:
                absent = missing_fields(response.results, clause_columns(pql))
                if absent:
                    return {
                        "error": f"the server did not send {', '.join(absent)} for some work items, so "
                        "the pql cannot be checked client-side. Refusing to read them as non-matches."
                    }
                # Some deployments (Plane Community) do not reject an unsupported `pql` —
                # they return HTTP 200 with the whole board. Left alone, a dropped filter is
                # indistinguishable from one that matched everything. Check, and say so.
                local = client_pql(pql)
                if isinstance(local, dict):
                    return local
                outcome = apply_fallback(local, page["results"])
                page["results"] = outcome["rows"]
                page["pql_applied"] = outcome["applied"]
                if outcome.get("warning"):
                    page["pql_warning"] = outcome["warning"]
                if outcome["applied"] == "client":
                    page["count"] = len(outcome["rows"])
                if asked and asked != fields:
                    keep = {f.strip() for f in asked.split(",")}
                    page["results"] = [{k: v for k, v in r.items() if k in keep} for r in page["results"]]
            return page

        if action == "count":
            if project_id and not sub_group_by and itqan_ext.available(client):
                local = client_pql(pql) if pql else ""
                if isinstance(local, dict):
                    return local
                ext_params = itqan_ext.pql_params(local)
                if ext_params is not None:
                    counted = itqan_ext.server_count(client, workspace_slug, project_id, ext_params, group_by)
                    if counted is not None:
                        return counted
            scoped = _scoped_pql(pql, project_id)
            try:
                response = client.work_items.count_workspace(
                    workspace_slug=workspace_slug,
                    params=WorkItemCountQueryParams(
                        pql=opt(scoped), group_by=opt(group_by), sub_group_by=opt(sub_group_by)
                    ),
                )
            except HttpError as exc:
                failure = pql_failure("workitem", action, scoped, exc)
                refused = failure is not None and edition_refuses_pql(failure["error"])
                if project_id and (exc.status_code == 404 or refused):  # noqa: PLR2004
                    # Community has no count endpoint (404) and refuses pql: count here.
                    local = client_pql(pql)
                    if isinstance(local, dict):
                        return local
                    return count_board(
                        lambda page_cursor, page_fields: client.work_items.list(
                            workspace_slug=workspace_slug,
                            project_id=project_id,
                            params=WorkItemQueryParams(per_page=100, cursor=page_cursor, fields=page_fields),
                        ),
                        lambda: client.states.list(workspace_slug=workspace_slug, project_id=project_id).results,
                        local,
                        group_by,
                        dump_results,
                    )
                if failure:
                    return failure
                raise
            return response.model_dump()

        if action == "tree":
            if not workitem_identifier:
                return missing(action, "workitem_identifier")
            if depth < 0:
                return "Error: depth must be 1 or more (0 means every level)."
            found = resolve_workitem(client, workspace_slug, workitem_identifier)
            if isinstance(found, str):
                return found
            tree_project, tree_root = found
            if itqan_ext.available(client):
                return itqan_ext.server_tree(
                    client, workspace_slug, tree_project, workitem_identifier.strip().upper(), depth
                )
            # A stock Plane: one full board download, tree built here.
            board = filter_board(
                lambda page_cursor: client.work_items.list(
                    workspace_slug=workspace_slug,
                    project_id=tree_project,
                    params=WorkItemQueryParams(per_page=100, cursor=page_cursor),
                ),
                lambda: [],
                "",
                "id,sequence_id,name,state,priority,parent",
                dump_results,
                order_by="sequence_id",
            )
            if "error" in board:
                return board
            states = {
                str(st.id): (str(st.name), str(st.group))
                for st in client.states.list(workspace_slug=workspace_slug, project_id=tree_project).results
            }
            prefix = workitem_identifier.strip().upper().rpartition("-")[0]
            return itqan_ext.local_tree(board["results"], states, tree_root, prefix, depth)

        if action == "search":
            if not query:
                return missing(action, "query")
            words = itqan_ext.search_words(query)
            if itqan_ext.available(client) and words:
                state_params = itqan_ext.search_state_params(pql)
                if isinstance(state_params, str):
                    return {"error": state_params}
                found = itqan_ext.server_search(
                    client,
                    workspace_slug,
                    words,
                    project=project_id,
                    state_params=state_params,
                    per_page=per_page,
                    cursor=cursor,
                    order_by=order_by,
                    fields=opt(fields),
                )
                if found is not None:
                    return found
            if pql or project_id:
                return {
                    "error": "this Plane has no server add-on, so search takes no project_id or pql. Use "
                    "list with project_id and pql 'title ~ \"word\"' instead."
                }
            result = client.work_items.search(workspace_slug=workspace_slug, query=query, params=retrieve_params())
            data = result.model_dump() if hasattr(result, "model_dump") else result
            if isinstance(data, dict):
                data["note"] = "Plane caps this search at 10 hits. For every match use list with pql 'title ~'."
            return data

        if action == "triage":
            identifiers = coerce_list(workitem_identifiers) or []
            if not identifiers:
                return missing(action, "workitem_identifiers")
            if len(identifiers) > MAX_TICKETS:
                return f"Error: triage takes at most {MAX_TICKETS} work items per call; got {len(identifiers)}."
            chosen = coerce_list(keywords) or list(SCHEMA_KEYWORDS)
            rows = [
                _triage_row(client, workspace_slug, ident, comments, chosen, coerce_list(path_prefixes) or [])
                for ident in identifiers
            ]
            failed = sum(1 for row in rows if "error" in row)
            return {"results": rows, "requested": len(rows), "failed": failed}

        if action in ("retrieve_by_identifier", "body"):
            if not workitem_identifier:
                return missing(action, "workitem_identifier")
            parsed = split_identifier(workitem_identifier)
            if isinstance(parsed, str):
                return parsed
            head, sequence = parsed
            if action == "body":
                return _body(client, workspace_slug, workitem_identifier, head, sequence, chars)
            return _sparse(
                client.work_items.retrieve_by_identifier(
                    workspace_slug=workspace_slug,
                    project_identifier=head,
                    issue_identifier=sequence,
                    params=retrieve_params(),
                ),
                fields,
                expand,
            )

        if action == "update" and workitem_identifier:
            if project_id or workitem_id:
                return "Error: name the work item by workitem_identifier or by project_id + workitem_id, not both."
            resolved = resolve_workitem(client, workspace_slug, workitem_identifier)
            if isinstance(resolved, str):
                return resolved
            project_id, workitem_id = resolved

        if not project_id:
            return missing(action, "project_id")

        state_names: dict[str, str] | None = None
        if action in ("create", "update"):
            if action == "create" and not name:
                return missing(action, "name")
            if action == "update" and not workitem_id:
                return missing(action, "workitem_id")
            if state:  # only a state write pays for the lookup
                state_names = _project_states(client, workspace_slug, project_id)
                state = _state_id(state, state_names)
                if state.startswith("Error:"):
                    return state
            if is_label_type(type_id):
                # A label-backed epic (no types on this edition): the type is the Epic label.
                epic_label = label_of(type_id)
                type_id = ""
                current = coerce_list(labels)
                if current is None and action == "update":
                    current = ids_of(
                        client.work_items.retrieve(
                            workspace_slug=workspace_slug, project_id=project_id, work_item_id=workitem_id
                        ).labels
                    )
                labels = [*(current or []), *([] if epic_label in (current or []) else [epic_label])]
            if assignees:
                resolved_assignees = _assignee_ids(client, workspace_slug, project_id, coerce_list(assignees) or [])
                if isinstance(resolved_assignees, str):
                    return resolved_assignees
                assignees = resolved_assignees

        if action == "create":
            payload = write_payload()
            return _confirm(
                client.work_items.create(
                    workspace_slug=workspace_slug,
                    project_id=project_id,
                    data=CreateWorkItem(**payload),
                ),
                state_names,
                payload,
            )

        if not workitem_id:
            return missing(action, "workitem_id")

        if action == "retrieve":
            return _sparse(
                client.work_items.retrieve(
                    workspace_slug=workspace_slug,
                    project_id=project_id,
                    work_item_id=workitem_id,
                    params=retrieve_params(),
                ),
                fields,
                expand,
            )

        if action == "update":
            payload = write_payload()
            return _confirm(
                client.work_items.update(
                    workspace_slug=workspace_slug,
                    project_id=project_id,
                    work_item_id=workitem_id,
                    data=UpdateWorkItem(**payload),
                ),
                state_names,
                payload,
            )

        if action == "delete":
            client.work_items.delete(workspace_slug=workspace_slug, project_id=project_id, work_item_id=workitem_id)
            return None

        if action == "archive":
            archiving = archive is not False
            operation = client.work_items.archive if archiving else client.work_items.unarchive
            operation(workspace_slug=workspace_slug, project_id=project_id, work_item_id=workitem_id)
            return {"workitem_id": workitem_id, "archived": archiving}

        # manage_assignee / manage_label: read the current set, mutate it, write it back.
        add, remove, field = (
            (add_user_id, remove_user_id, "assignees")
            if action == "manage_assignee"
            else (add_label_id, remove_label_id, "labels")
        )
        if not add and not remove:
            return missing(action, f"add_{field[:-1]}_id or remove_{field[:-1]}_id")
        # Either side takes one id or several, so adding three assignees is one call.
        adding, removing = coerce_list(add) or [], coerce_list(remove) or []
        if field == "assignees":
            for side in (adding, removing):
                if not side:
                    continue
                resolved_side = _assignee_ids(client, workspace_slug, project_id, side)
                if isinstance(resolved_side, str):
                    return resolved_side
                side[:] = resolved_side
        current = client.work_items.retrieve(
            workspace_slug=workspace_slug, project_id=project_id, work_item_id=workitem_id
        )
        ids = [value for value in ids_of(getattr(current, field)) if value not in removing]
        ids += [value for value in adding if value not in ids]
        return _confirm(
            client.work_items.update(
                workspace_slug=workspace_slug,
                project_id=project_id,
                work_item_id=workitem_id,
                data=UpdateWorkItem(**{field: ids}),
            ),
            written=(field,),
        )
