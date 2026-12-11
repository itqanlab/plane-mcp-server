"""Client-side fallback for Plane deployments that silently ignore ``pql``.

WHY THIS EXISTS
---------------
Plane Community's public v1 issues endpoint has no server-side filtering. It does not
reject an unsupported ``pql`` — it returns **HTTP 200 with the whole board**. Measured on a
live Community v1.3.1 instance with 153 work items: ``?state=<uuid>``, ``?pql=...`` and no
filter at all returned byte-identical full boards.

That is worse than an error. A silently dropped filter is indistinguishable from a filter
that matched everything, so a caller asking for "the open tickets" gets every ticket
including ``Done`` ones, with a plausible ``total_count``, and no way to tell.

WHAT THIS DOES
--------------
1. Evaluates the requested ``pql`` against the rows the server returned.
2. If every row matches, the server honoured the filter — pass through untouched.
3. If any row does **not** match, the server ignored the filter. Say so, and filter locally.
4. If the ``pql`` uses syntax this module cannot evaluate, **do not guess**: return the rows
   with ``pql_verified: false`` so the caller knows the filter is unconfirmed.

The guiding rule: never silently return unfiltered rows for a filtered request.

SUPPORTED SUBSET
----------------
Deliberately small, covering the filters that matter for scheduling work:

    field = "value"        field != "value"
    field IN ("a", "b")    field NOT IN ("a", "b")
    date < "2026-09-18"    date <= / > / >= "2026-09-18T12:00:00Z"
    ... AND ...

Fields: ``state``, ``priority``, ``type_id``, ``parent``, ``project``, ``sequence_id``,
``is_draft``, ``label`` (true when the row carries the label), and the dates ``updated_at``
and ``created_at``. ``childOf("PROJ-N")`` is turned into ``parent = "<uuid>"`` by the
caller before it gets here (see ``rewrite_child_of``). Anything else, and any ``OR``/other
function call, is treated as unevaluable — which downgrades to the honest "unverified"
path rather than a wrong answer.
"""

from __future__ import annotations

import operator
import re
from datetime import date, datetime, timezone
from typing import Any

# Fields the client-side filter can evaluate. The equality operators (=, !=, IN, NOT IN)
# apply to every field except the dates. The dates take <, <=, > and >= against an ISO date
# or datetime string; a date with no time means midnight UTC. That is what makes "open
# tickets untouched for 14 days" one call:
#     state NOT IN ("Done", "Cancelled") AND updated_at < "<today minus 14 days>"
DATE_FIELDS = {"updated_at", "created_at"}
# A row carries a list of labels; `label = "x"` asks whether x is among them. PQL names
# the field `label`, the row names it `labels`, and clauses use the row's name.
LIST_FIELDS = {"labels"}
# Word search: `title ~ "custody"` is true when the name contains the word, case ignored.
# Several words, as `title ~ ("a", "b")` or `title ~ "a" OR title ~ "b"`, match any of them.
# `text ~` also looks in the description, which board rows do not carry: server add-on only.
WORD_FIELDS = {"name", "text"}
# Fields only the server add-on answers exactly; the client side reads them as unevaluable,
# except filter_board, which turns state_group into the project's state ids.
SERVER_ONLY_FIELDS = {"text", "state_group"}
FIELD_ALIASES = {"label": "labels", "title": "name", "stateGroup": "state_group", "stategroup": "state_group"}
EVALUABLE_FIELDS = {
    "state",
    "priority",
    "type_id",
    "parent",
    "project",
    "sequence_id",
    "is_draft",
    "external_source",
    "external_id",
    "state_group",
    *WORD_FIELDS,
    *LIST_FIELDS,
    *DATE_FIELDS,
}
_COMPARE = {"<=": operator.le, ">=": operator.ge, "<": operator.lt, ">": operator.gt}
COMPARISONS = tuple(_COMPARE)

_CLAUSE = re.compile(
    r"""^\s*
    (?P<field>[A-Za-z_][A-Za-z0-9_]*)\s*
    (?P<op><=|>=|<|>|!=|=|~|\bNOT\s+IN\b|\bIN\b)\s*
    (?P<value>\(.*?\)|"[^"]*"|'[^']*'|[^\s()]+)
    \s*$""",
    re.IGNORECASE | re.VERBOSE | re.DOTALL,
)


class Unevaluable(Exception):
    """The pql uses syntax this module will not guess at."""


def _unquote(tok: str) -> str:
    tok = tok.strip()
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
        return tok[1:-1]
    return tok


def _values(raw: str) -> list[str]:
    raw = raw.strip()
    if raw.startswith("(") and raw.endswith(")"):
        inner = raw[1:-1]
        return [_unquote(p) for p in re.split(r",", inner) if p.strip()]
    return [_unquote(raw)]


def as_datetime(value: Any) -> datetime | None:
    """An ISO date or datetime (string or object) as an aware UTC datetime, else None."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        text = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def split_outside(text: str, keyword: str) -> list[str]:
    """Split on a keyword (AND, OR) that sits outside quotes and parentheses."""
    parts: list[str] = []
    depth, quote, start, i = 0, "", 0, 0
    pattern = re.compile(rf"\b{keyword}\b", re.IGNORECASE)
    while i < len(text):
        ch = text[i]
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            match = pattern.match(text, i)
            if match and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
                parts.append(text[start:i])
                i = start = match.end()
                continue
        i += 1
    parts.append(text[start:])
    return parts


_WORD_CLAUSE = re.compile(r"""^\s*(?P<field>[A-Za-z_]+)\s*~\s*(?P<value>"[^"]*"|'[^']*'|\(.*\))\s*$""", re.DOTALL)


def _collapse_word_or(group: str) -> str | None:
    """`title ~ "a" OR title ~ "b"` as `title ~ ("a", "b")`; None when it is any other OR."""
    field, words = None, []
    for part in split_outside(group, "OR"):
        m = _WORD_CLAUSE.match(part)
        if not m:
            return None
        name = FIELD_ALIASES.get(m.group("field"), m.group("field"))
        if name not in WORD_FIELDS or field not in (None, name):
            return None
        field = name
        words.extend(_values(m.group("value")))
    quoted = ", ".join('"' + w.replace('"', "") + '"' for w in words)
    return f"{field} ~ ({quoted})"


def _fold_or(pql: str) -> str:
    """Fold every OR of word clauses on one field into one clause; leave any other OR alone."""
    clauses = []
    for part in split_outside(pql, "AND"):
        text = part.strip()
        inner = text[1:-1] if text.startswith("(") and text.endswith(")") else text
        if len(split_outside(inner, "OR")) > 1:
            folded = _collapse_word_or(inner)
            clauses.append(folded if folded is not None else part)
        else:
            clauses.append(part)
    return " AND ".join(c.strip() for c in clauses)


def parse(pql: str) -> list[tuple[str, str, list[str]]]:
    """Parse a supported pql into (field, op, values). Raise Unevaluable otherwise."""
    if not pql or not pql.strip():
        raise Unevaluable("empty")
    pql = _fold_or(pql)
    if any(len(split_outside(p, "OR")) > 1 for p in split_outside(pql, "AND")):
        raise Unevaluable('OR is only evaluated between word clauses on one field (title ~ "a" OR title ~ "b")')
    if re.search(r"[A-Za-z_]+\s*\([^)]*\)\s*(AND|$)", pql, re.IGNORECASE) and not re.search(
        r"\b(IN|NOT\s+IN)\b|~", pql, re.IGNORECASE
    ):
        raise Unevaluable("function calls are not evaluated client-side")

    clauses = []
    for part in split_outside(pql, "AND"):
        m = _CLAUSE.match(part)
        if not m:
            raise Unevaluable(f"unparsed clause: {part.strip()!r}")
        field = FIELD_ALIASES.get(m.group("field"), m.group("field"))
        if field not in EVALUABLE_FIELDS:
            raise Unevaluable(f"field not evaluable client-side: {field}")
        op = re.sub(r"\s+", " ", m.group("op").strip().upper())
        values = _values(m.group("value"))
        if (op == "~") != (field in WORD_FIELDS):
            raise Unevaluable(f"{field} {op}: ~ is for title and text only, and they take only ~")
        if (op in COMPARISONS) != (field in DATE_FIELDS):
            raise Unevaluable(f"{field} {op} is not evaluated client-side; <, <=, >, >= are for dates only")
        if op in COMPARISONS and (len(values) != 1 or as_datetime(values[0]) is None):
            raise Unevaluable(f'{field} {op} needs one ISO date such as "2026-09-18", got {m.group("value")}')
        clauses.append((field, op, values))
    if not clauses:
        raise Unevaluable("no clauses")
    return clauses


def _row_value(row: dict[str, Any], field: str) -> str | None:
    v = row.get(field)
    if v is None:
        return None
    return str(v)


def _row_ids(row: dict[str, Any], field: str) -> set[str]:
    """The ids in a list column, which holds bare ids or expanded objects."""
    ids = set()
    for entry in row.get(field) or []:
        value = entry.get("id") if isinstance(entry, dict) else getattr(entry, "id", entry)
        if value:
            ids.add(str(value))
    return ids


def matches(row: dict[str, Any], clauses: list[tuple[str, str, list[str]]]) -> bool:
    for field, op, values in clauses:
        got = _row_value(row, field)
        vals = [str(v) for v in values]
        if op == "~":
            if field != "name":
                return False  # text ~ is server-only; filter_board refuses it before here
            name = (got or "").lower()
            if not any(v.lower() in name for v in vals):
                return False
        elif field in LIST_FIELDS:
            carried = not _row_ids(row, field).isdisjoint(vals)
            if carried != (op in ("=", "IN")):
                return False
        elif op in COMPARISONS:
            moment, bound = as_datetime(row.get(field)), as_datetime(values[0])
            if moment is None or bound is None or not _COMPARE[op](moment, bound):
                return False
        elif op in ("=", "IN"):
            if got is None or got not in vals:
                return False
        elif op in ("!=", "NOT IN"):
            if got is not None and got in vals:
                return False
        else:  # pragma: no cover - parse() restricts the op set
            return False
    return True


def server_honoured_filter(rows: list[dict[str, Any]], clauses) -> bool:
    """True if every returned row satisfies the filter.

    A single non-matching row proves the server ignored it. All rows matching is not
    absolute proof it filtered — the board may simply contain only matches — but in that
    case the result is identical either way, so passing it through is safe.
    """
    return all(matches(r, clauses) for r in rows)


def apply_fallback(pql: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Decide what to do with `rows` for a `pql` request.

    Returns a dict describing the outcome:
      applied="server"    — server filtered; use rows unchanged
      applied="client"    — server ignored it; `rows` are the filtered subset
      applied="unverified"— pql not evaluable here; rows unchanged, caller warned
    """
    try:
        clauses = parse(pql)
        server_only = sorted({f for f, _, _ in clauses} & SERVER_ONLY_FIELDS)
        if server_only:
            raise Unevaluable(f"{', '.join(server_only)} needs the server add-on")
    except Unevaluable as exc:
        return {
            "applied": "unverified",
            "rows": rows,
            "warning": (
                f"This deployment may ignore `pql` and return the whole board with HTTP 200. "
                f"This filter could not be checked client-side ({exc}), so the rows below are "
                f"NOT confirmed to match. Verify before relying on them, or filter locally."
            ),
        }

    if server_honoured_filter(rows, clauses):
        return {"applied": "server", "rows": rows}

    kept = [r for r in rows if matches(r, clauses)]
    return {
        "applied": "client",
        "rows": kept,
        "warning": (
            "This deployment ignored `pql` and returned unfiltered rows with HTTP 200 "
            "(Plane Community has no server-side filtering). The filter was applied "
            "client-side instead. Counts below describe the filtered set; paging reflects "
            "the server's unfiltered pages, so page through fully before treating a count "
            "as complete."
        ),
    }


# ---------------------------------------------------------------------------
# Editions that REFUSE pql (Plane 1.4+ Community answers 400 "not supported on this
# edition"). Plane's own advice is "filter results client-side", so do exactly that for
# the subset above, instead of handing the caller a refusal and a 4,000-token syntax guide
# for a language this edition will never accept.
# ---------------------------------------------------------------------------

EDITION_REFUSAL = "not supported on this plane edition"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
MAX_PAGES = 50  # 100 rows a page: a 5,000-item project is still one call


CHILD_OF = re.compile(r"""\bchildOf\(\s*(["'])(?P<ref>[^"']+)\1\s*\)""", re.IGNORECASE)


def rewrite_child_of(pql: str, resolve) -> str:
    """`childOf("PROJ-N")` as `parent = "<uuid>"`, the one function the client side can answer.

    A child is a row whose parent is that work item, so the function is a plain equality on
    a column every row carries. `resolve(identifier) -> uuid | "Error: ..."` looks up a
    PROJ-N (a uuid passes through); an unknown identifier raises Unevaluable with its error.
    """

    def replace(match: re.Match) -> str:
        ref = match.group("ref").strip()
        found = ref if _UUID.match(ref) else resolve(ref)
        if str(found).startswith("Error:"):
            raise Unevaluable(str(found).removeprefix("Error: ").rstrip("."))
        return f'parent = "{found}"'

    return CHILD_OF.sub(replace, pql or "")


def edition_refuses_pql(detail: Any) -> bool:
    return EDITION_REFUSAL in str(detail).lower()


def _resolve_state_names(clauses, state_ids_by_name: dict[str, str]):
    """`state = "Todo"` is how people write it; rows carry the state's uuid."""
    unknown: list[str] = []
    resolved = []
    for field, op, values in clauses:
        if field == "state":
            mapped = []
            for value in values:
                if _UUID.match(value):
                    mapped.append(value)
                elif value.lower() in state_ids_by_name:
                    mapped.append(state_ids_by_name[value.lower()])
                else:
                    unknown.append(value)
            values = mapped
        resolved.append((field, op, values))
    return resolved, unknown


def _state_groups_as_states(clauses, states):
    """`state_group IN ("started")` as `state IN (<ids of the started states>)`."""
    out = []
    for field, op, values in clauses:
        if field == "state_group":
            wanted = {v.lower() for v in values}
            ids = [str(s.id) for s in states if str(getattr(s, "group", "")).lower() in wanted]
            field, op = "state", ("IN" if op in ("=", "IN") else "NOT IN")
            values = ids
        out.append((field, op, values))
    return out


PRIORITY_RANK = {"urgent": 0, "high": 1, "medium": 2, "low": 3, "none": 4}


def _newest_first(row: dict[str, Any]) -> int:
    return -int(row.get("sequence_id") or 0)


def _moment(row: dict[str, Any]) -> float:
    moment = as_datetime(row.get("updated_at"))
    return moment.timestamp() if moment else 0.0


# Client-side orderings. "priority" is the default: urgent first, then high, medium, low,
# none, and the newest ticket first within a priority (the order a scheduler picks in).
ORDERINGS = {
    "priority": (lambda r: (PRIORITY_RANK.get(r.get("priority") or "none", 5), _newest_first(r)), ("priority",)),
    "-updated_at": (lambda r: (-_moment(r), _newest_first(r)), ("updated_at",)),
    "updated_at": (lambda r: (_moment(r), _newest_first(r)), ("updated_at",)),
    "sequence_id": (lambda r: -_newest_first(r), ()),
    "-sequence_id": (_newest_first, ()),
}


def _absent(item: Any, field: str) -> bool:
    """True when the server did not send `field` for this row (as opposed to sending null).

    A pydantic row dumps every declared key, with None for the ones it was never given, so
    the dump cannot tell "not fetched" from "null". `model_fields_set` can.
    """
    if isinstance(item, dict):
        return field not in item
    provided = getattr(item, "model_fields_set", None)
    return provided is not None and field not in provided


def missing_fields(items: Any, fields) -> list[str]:
    """The fields (of `fields`) that some row in `items` never received, sorted."""
    return sorted({f for item in items or [] for f in fields if _absent(item, f)})


def filter_board(
    list_page,
    list_states,
    pql: str,
    fields: str | None,
    dump,
    order_by: str | None = None,
    limit: int = 0,
    fetch_fields: str | None = None,
    also_require: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Every row of a project that matches `pql`, filtered, sorted and capped here.

    `list_page(cursor) -> response` fetches one page (no pql), `list_states() -> [state]`
    lists the project's states and `dump(results, fields)` serialises a page. Kept free of
    the tool module so it can be tested without a server.

    Rows come back in `order_by` order (default "priority", see ORDERINGS). `limit` caps
    the rows returned after sorting; `matched` is the total before the cap.

    `fetch_fields`, when set, is passed to `list_page(cursor, fetch_fields)` so the server
    sends those columns. Whatever the clauses (and `also_require`) read must be present on
    every row: a clause field the server did not send is an error, never a quiet non-match.
    """
    ordering = ORDERINGS.get(order_by or "priority")
    if ordering is None:
        return {
            "error": f"order_by {order_by!r} is not supported when filtering client-side.",
            "supported_order_by": list(ORDERINGS),
        }
    sort_key, sort_fields = ordering
    try:
        clauses = parse(pql) if pql.strip() else []  # no pql: every row
    except Unevaluable as exc:
        return {
            "error": f"This Plane edition cannot filter server-side, and this pql cannot be "
            f"evaluated client-side ({exc}).",
            "supported_here": 'field = "v", field != "v", field IN ("a","b"), NOT IN, joined by AND; '
            'dates take <, <=, >, >= "2026-09-18"; title ~ "word", and an OR of title ~ clauses. Fields: '
            + ", ".join(sorted(EVALUABLE_FIELDS))
            + ". "
            'state accepts a name, e.g. state = "Todo". label = "<uuid>" matches rows carrying that label. '
            'childOf("PROJ-N") is the only function.',
        }
    if any(field == "text" for field, _, _ in clauses):
        return {"error": "text ~ reads descriptions, which only the server add-on can search. Use title ~ here."}
    if any(field in ("state", "state_group") for field, _, _ in clauses):
        states = list(list_states())
        names = {str(s.name).lower(): str(s.id) for s in states}
        clauses, unknown = _resolve_state_names(clauses, names)
        if unknown:
            return {"error": f"unknown state name(s): {unknown}", "known_states": sorted(names)}
        clauses = _state_groups_as_states(clauses, states)

    wanted = None
    if fields:
        needed = {*(f for f, _, _ in clauses), "sequence_id", *sort_fields}
        wanted = ",".join(sorted({*fields.split(","), *needed}))
    required = sorted({*(f for f, _, _ in clauses), *also_require})
    rows: list[dict[str, Any]] = []
    cursor = None
    for _ in range(MAX_PAGES):
        response = list_page(cursor, fetch_fields) if fetch_fields else list_page(cursor)
        absent = missing_fields(response.results, required)
        if absent:
            return {
                "error": f"the server did not send {', '.join(absent)} for some work items, so "
                f"{'that filter' if len(absent) == 1 else 'those filters'} cannot be evaluated. "
                "Refusing to count them as non-matches."
            }
        rows.extend(dump(response.results, wanted))
        if not getattr(response, "next_page_results", False) or not response.next_cursor:
            break
        cursor = response.next_cursor
    else:
        return {"error": f"project has more than {MAX_PAGES * 100} work items; narrow the request"}

    matched = sorted((r for r in rows if matches(r, clauses)), key=sort_key)
    returned = matched[:limit] if limit and limit > 0 else matched
    if fields:
        keep = {f.strip() for f in fields.split(",")}
        returned = [{k: v for k, v in r.items() if k in keep} for r in returned]
    return {
        "results": returned,
        "count": len(returned),
        "matched": len(matched),
        "total_count": len(matched),
        "next_cursor": None,
        "next_page_results": False,
        "pql_applied": "client",
        "scanned": len(rows),
    }


COUNT_BASE_FIELDS = ("id", "sequence_id", "state", "priority")


def group_field(group_by: str) -> str:
    """The row field a `group_by` reads: state_id and state__group both read `state`."""
    if group_by in ("state_id", "state__group"):
        return "state"
    return group_by


# A clause field that is not a row column reads this column instead.
COLUMN_OF = {"state_group": "state", "text": "name"}


def clause_columns(pql: str) -> list[str]:
    """The row columns a pql's clauses read; empty when the pql is not evaluable here."""
    pql = CHILD_OF.sub('parent = "-"', pql or "")  # the columns only; nothing is looked up
    try:
        return sorted({COLUMN_OF.get(f, f) for f, _, _ in parse(pql)}) if pql and pql.strip() else []
    except Unevaluable:
        return []  # apply_fallback / filter_board report the unevaluable pql themselves


def count_fetch_fields(pql: str, group_by: str) -> list[str]:
    """Columns a client-side count must ask the server for, derived from its own request."""
    clause_fields = clause_columns(pql)
    extra = [group_field(group_by)] if group_by else []
    return sorted({*COUNT_BASE_FIELDS, *clause_fields, *extra})


def count_board(list_page, list_states, pql: str, group_by: str, dump) -> dict[str, Any]:
    """`count` for editions whose count endpoint is absent (Community answers 404).

    Counts the rows `filter_board` returns. group_by `state_id` and `state__group` are
    keyed by state name / group rather than uuid, so the answer reads without a lookup.
    `list_page(cursor, fields)` must ask the server for `fields`: the columns the pql and
    the grouping read are derived here, not hard-coded by the caller.
    """
    states = list(list_states())
    wanted = ",".join(count_fetch_fields(pql, group_by))
    page = filter_board(
        list_page,
        lambda: states,
        pql,
        wanted,
        dump,
        fetch_fields=wanted,
        also_require=(group_field(group_by),) if group_by else (),
    )
    if "error" in page:
        return page
    out: dict[str, Any] = {"total": page["count"], "counted": "client", "scanned": page["scanned"]}
    if group_by:
        by_id = {str(s.id): s for s in states}

        def key(row: dict[str, Any]) -> str:
            state = by_id.get(str(row.get("state")))
            if group_by == "state_id":
                return str(state.name) if state else str(row.get("state"))
            if group_by == "state__group":
                return str(getattr(state, "group", None) or "unknown")
            return str(row.get(group_field(group_by)) or "none")

        groups: dict[str, int] = {}
        for row in page["results"]:
            groups[key(row)] = groups.get(key(row), 0) + 1
        out["group_by"] = group_by
        out["groups"] = dict(sorted(groups.items(), key=lambda kv: -kv[1]))
    return out
