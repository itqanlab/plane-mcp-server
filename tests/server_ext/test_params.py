"""itqan_ext parameter parsing and tree totals (PMCP-26, PMCP-27). No Django needed."""

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server_ext"))

from itqan_ext.params import (  # noqa: E402
    MAX_DEPTH,
    MAX_PER_PAGE,
    ParamError,
    assemble_tree,
    parse_depth,
    parse_filters,
    parse_group_by,
    parse_identifier,
    parse_paging,
)

UUID = "1d2a7cec-addb-4f32-95f0-3fe3c79364d0"


def test_lists_split_on_commas_and_lowercase_enums():
    f = parse_filters({"state": "Todo, In Review", "priority": "URGENT,high", "state_group": "Started"})
    assert f == {"state": ["Todo", "In Review"], "priority": ["urgent", "high"], "state_group": ["started"]}


def test_unknown_param_is_refused_not_ignored():
    with pytest.raises(ParamError) as exc:
        parse_filters({"stat": "Todo"})
    assert exc.value.param == "stat"


@pytest.mark.parametrize(
    "query,param",
    [
        ({"priority": "critical"}, "priority"),
        ({"state_group": "doing"}, "state_group"),
        ({"sequence_id": "12,x"}, "sequence_id"),
        ({"type_id": "Epic"}, "type_id"),
        ({"parent": "not a ref"}, "parent"),
        ({"updated_before": "yesterday"}, "updated_before"),
    ],
)
def test_bad_values_name_their_param(query, param):
    with pytest.raises(ParamError) as exc:
        parse_filters(query)
    assert exc.value.param == param


def test_parent_takes_uuid_or_identifier():
    assert parse_filters({"parent": f"HLMNA-1630,{UUID}"})["parent"] == ["HLMNA-1630", UUID]


def test_dates_bare_date_is_midnight_utc():
    f = parse_filters({"updated_before": "2026-12-01", "created_after": "2026-11-30T10:00:00Z"})
    assert f["updated_before"] == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert f["created_after"] == datetime(2026, 11, 30, 10, tzinfo=timezone.utc)


def test_identifier_parsing():
    assert parse_identifier("hlmna-1630") == ("HLMNA", 1630)
    assert parse_identifier("1630") is None
    assert parse_identifier(UUID) is None


def test_paging_defaults_caps_and_errors():
    assert parse_paging({}) == (100, 0, "-sequence_id")
    assert parse_paging({"per_page": "5000", "cursor": "200", "order_by": "updated_at"}) == (
        MAX_PER_PAGE,
        200,
        "updated_at",
    )
    for bad in ({"per_page": "0"}, {"cursor": "-1"}, {"cursor": "abc"}, {"order_by": "name"}):
        with pytest.raises(ParamError):
            parse_paging(bad)


def test_group_by_and_depth():
    assert parse_group_by({}) == "state"
    with pytest.raises(ParamError):
        parse_group_by({"group_by": "name"})
    assert parse_depth({}) == MAX_DEPTH
    assert parse_depth({"depth": "99"}) == MAX_DEPTH
    assert parse_depth({"depth": "1"}) == 1
    with pytest.raises(ParamError):
        parse_depth({"depth": "0"})


def test_tree_totals_not_done_and_blocked_by():
    nodes = [
        {
            "id": "a",
            "identifier": "P-1",
            "sequence_id": 1,
            "depth": 1,
            "state_name": "Done",
            "state_group": "completed",
        },
        {
            "id": "b",
            "identifier": "P-2",
            "sequence_id": 2,
            "depth": 1,
            "state_name": "Todo",
            "state_group": "unstarted",
        },
        {
            "id": "c",
            "identifier": "P-3",
            "sequence_id": 3,
            "depth": 2,
            "state_name": "Todo",
            "state_group": "unstarted",
        },
        {
            "id": "d",
            "identifier": "P-4",
            "sequence_id": 4,
            "depth": 2,
            "state_name": "Cancelled",
            "state_group": "cancelled",
        },
    ]
    body = assemble_tree("root", nodes, {"c": ["P-2"]})
    assert body["total"] == 4
    assert body["by_state"] == {"Todo": 2, "Done": 1, "Cancelled": 1}
    assert body["by_state_group"]["unstarted"] == 2
    assert body["not_done"] == ["P-2", "P-3"]
    assert [r["blocked_by"] for r in body["results"]] == [[], [], ["P-2"], []]


def test_tree_empty():
    body = assemble_tree("root", [], {})
    assert body["total"] == 0 and body["not_done"] == [] and body["results"] == []
