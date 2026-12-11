"""Finding tickets by words in one call (PMCP-28).

title ~ / text ~ in pql, an OR of words on one field, stateGroup, and the add-on's
workspace search. Each path either answers exactly or says it cannot; none guesses.
"""

import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from plane_mcp.toolkit import itqan_ext
from plane_mcp.toolkit.paging import dump_results
from plane_mcp.toolkit.pql_fallback import Unevaluable, apply_fallback, clause_columns, filter_board, parse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server_ext"))

from itqan_ext.params import MAX_WORDS, ParamError, parse_filters, parse_search  # noqa: E402

TODO, DONE = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
STATES = [NS(id=TODO, name="Todo", group="unstarted"), NS(id=DONE, name="Done", group="completed")]
ROWS = [
    {"sequence_id": 1, "name": "Custody 1/4: account type", "state": TODO, "priority": "high"},
    {"sequence_id": 2, "name": "Production: stop a batch", "state": DONE, "priority": "high"},
    {"sequence_id": 3, "name": "Production custody (عهدة)", "state": TODO, "priority": "low"},
    {"sequence_id": 4, "name": "Shipping labels", "state": TODO, "priority": "high"},
]


def board(pql, fields=None):
    page = NS(results=ROWS, next_cursor=None, next_page_results=False)
    out = filter_board(lambda cur: page, lambda: STATES, pql, fields, dump_results, order_by="sequence_id")
    return out if "error" in out else sorted(r["sequence_id"] for r in out["results"])


class TestParse:
    def test_title_is_a_word_clause_on_the_name(self):
        assert parse('title ~ "custody"') == [("name", "~", ["custody"])]

    def test_or_of_words_on_one_field_folds_into_one_clause(self):
        assert parse('title ~ "custody" OR title ~ "عهدة"') == [("name", "~", ["custody", "عهدة"])]
        assert parse('(title ~ "a" OR title ~ "b") AND priority = "high"') == [
            ("name", "~", ["a", "b"]),
            ("priority", "=", ["high"]),
        ]

    def test_and_or_inside_quotes_are_words_not_keywords(self):
        assert parse('title ~ "bread AND butter"') == [("name", "~", ["bread AND butter"])]
        assert parse('title ~ "this OR that"') == [("name", "~", ["this OR that"])]

    @pytest.mark.parametrize(
        "pql",
        [
            'title ~ "a" OR priority = "high"',  # an OR across fields
            'title ~ "a" OR text ~ "b"',  # an OR across word fields
            'priority ~ "high"',  # ~ on a field that is not a word field
            'title = "exact"',  # a word field without ~
        ],
    )
    def test_anything_else_is_unevaluable(self, pql):
        with pytest.raises(Unevaluable):
            parse(pql)

    def test_state_group_alias(self):
        assert parse('stateGroup IN ("started", "unstarted")') == [("state_group", "IN", ["started", "unstarted"])]

    def test_columns_read_are_row_columns(self):
        assert clause_columns('title ~ "a" AND stateGroup = "started"') == ["name", "state"]


class TestClientSide:
    def test_title_words_any_of_them_case_ignored(self):
        assert board('title ~ "CUSTODY" OR title ~ "عهدة"') == [1, 3]

    def test_state_group_reads_the_states_group(self):
        assert board('title ~ "production" AND stateGroup NOT IN ("completed", "cancelled")') == [3]
        assert board('stateGroup = "completed"') == [2]

    def test_text_needs_the_server(self):
        assert "server add-on" in board('text ~ "custody"')["error"]

    def test_fallback_never_claims_a_state_group_check_it_cannot_make(self):
        out = apply_fallback('stateGroup = "started"', [{"state": TODO}])
        assert out["applied"] == "unverified"


class TestServerParams:
    def test_words_and_state_groups_translate(self):
        pql = '(title ~ "custody" OR title ~ "عهدة") AND stateGroup IN ("backlog", "unstarted", "started")'
        assert itqan_ext.pql_params(pql) == {"title": "custody,عهدة", "state_group": "backlog,unstarted,started"}
        assert itqan_ext.pql_params('text ~ "float" AND stateGroup != "cancelled"') == {
            "text": "float",
            "state_group_not": "cancelled",
        }

    def test_a_word_with_a_comma_stays_on_the_client(self):
        assert itqan_ext.pql_params('title ~ "a, b"') is None

    def test_state_functions_expand(self):
        assert itqan_ext.expand_state_functions("stateGroup IN openStates()") == (
            'stateGroup IN ("backlog", "unstarted", "started")'
        )

    def test_search_state_params_take_state_groups_only(self):
        assert itqan_ext.search_state_params("stateGroup IN openStates()") == {
            "state_group": "backlog,unstarted,started"
        }
        assert itqan_ext.search_state_params("") == {}
        assert "stateGroup clauses only" in itqan_ext.search_state_params('priority = "high"')

    @pytest.mark.parametrize(
        "query,words",
        [
            ("custody, عهدة", ["custody", "عهدة"]),
            ("custody OR production", ["custody", "production"]),
            ('"production cost"', ["production cost"]),
            ("  ,  ", []),
        ],
    )
    def test_search_words(self, query, words):
        assert itqan_ext.search_words(query) == words


class TestAddOnParams:
    def test_word_filters_dedupe_and_keep_order(self):
        assert parse_filters({"title": "custody, Custody, عهدة", "text": "float"}) == {
            "title": ["custody", "عهدة"],
            "text": ["float"],
        }

    def test_state_group_not_is_checked(self):
        assert parse_filters({"state_group_not": "Completed"}) == {"state_group_not": ["completed"]}
        with pytest.raises(ParamError):
            parse_filters({"state_group_not": "doing"})

    def test_too_many_words_is_refused(self):
        with pytest.raises(ParamError) as exc:
            parse_filters({"title": ",".join(f"w{i}" for i in range(MAX_WORDS + 1))})
        assert exc.value.param == "title"

    def test_search_needs_words_and_names_bad_params(self):
        assert parse_search({"q": "custody,عهدة", "project": "HLMNA", "state_group": "started"}) == {
            "title": ["custody", "عهدة"],
            "project": ["HLMNA"],
            "state_group": ["started"],
        }
        assert parse_search({"q": "float", "in": "text"}) == {"text": ["float"]}
        for bad, param in (({}, "q"), ({"q": "a", "in": "body"}, "in"), ({"q": "a", "stat": "x"}, "stat")):
            with pytest.raises(ParamError) as exc:
                parse_search(bad)
            assert exc.value.param == param
