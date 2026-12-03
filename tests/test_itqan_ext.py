"""The MCP side of the itqan_ext server add-on (PMCP-25)."""

from types import SimpleNamespace

from plane.errors.errors import HttpError

from plane_mcp.toolkit import itqan_ext

UUID = "1d2a7cec-addb-4f32-95f0-3fe3c79364d0"


def test_pql_translates_exactly_or_not_at_all():
    assert itqan_ext.pql_params("") == {}
    assert itqan_ext.pql_params(f'parent = "{UUID}" AND state NOT IN ("Done", "Cancelled")') == {
        "parent": UUID,
        "state_not": "Done,Cancelled",
    }
    assert itqan_ext.pql_params('priority IN ("urgent","high") AND updated_at < "2026-11-01"') == {
        "priority": "urgent,high",
        "updated_before": "2026-11-01",
    }
    # No exact server equivalent: the caller keeps the client-side path.
    assert itqan_ext.pql_params('priority != "low"') is None
    assert itqan_ext.pql_params('updated_at <= "2026-11-01"') is None
    assert itqan_ext.pql_params('state = "Todo" OR state = "Done"') is None
    assert itqan_ext.pql_params('state = "Todo" AND state = "Done"') is None


class _Resource:
    def __init__(self, base, outcome):
        self.config = SimpleNamespace(base_path=base, timeout=5)
        self.session = SimpleNamespace(get=lambda url, **kw: SimpleNamespace(url=url))
        self._outcome = outcome
        self.calls = 0

    def _headers(self):
        return {}

    def _handle_response(self, response):
        self.calls += 1
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


def test_detection_caches_a_definite_answer_only():
    yes = SimpleNamespace(work_items=_Resource("https://a.example", {"itqan_ext": True}))
    assert itqan_ext.available(yes) and itqan_ext.available(yes)
    assert yes.work_items.calls == 1

    stock = SimpleNamespace(work_items=_Resource("https://b.example", HttpError("nf", status_code=404)))
    assert not itqan_ext.available(stock) and not itqan_ext.available(stock)
    assert stock.work_items.calls == 1

    blip = SimpleNamespace(work_items=_Resource("https://c.example", ConnectionError("down")))
    assert not itqan_ext.available(blip) and not itqan_ext.available(blip)
    assert blip.work_items.calls == 2  # retried, not cached

    assert not itqan_ext.available(SimpleNamespace(work_items=SimpleNamespace()))


def test_ext_url_does_not_double_the_api_prefix():
    """The SDK's config.base_path ends in /api/v1; the add-on lives at <origin>/api/v1/itqan/."""
    seen = []
    resource = _Resource("https://plane.example/api/v1", {"itqan_ext": True})
    resource.session = SimpleNamespace(get=lambda url, **kw: seen.append(url) or SimpleNamespace(url=url))
    itqan_ext.ext_get(SimpleNamespace(work_items=resource), "ping")
    resource.config.api_root = "https://plane.example"
    itqan_ext.ext_get(SimpleNamespace(work_items=resource), "ping")
    assert seen == ["https://plane.example/api/v1/itqan/ping/"] * 2


def test_local_tree_walks_every_level_once():
    rows = [
        {"id": "e", "sequence_id": 1, "name": "epic", "state": "s1", "parent": None},
        {"id": "a", "sequence_id": 2, "name": "a", "state": "s1", "parent": "e"},
        {"id": "b", "sequence_id": 3, "name": "b", "state": "s2", "parent": "e"},
        {"id": "c", "sequence_id": 4, "name": "c", "state": "s1", "parent": "b"},
        {"id": "x", "sequence_id": 5, "name": "other", "state": "s1", "parent": None},
    ]
    states = {"s1": ("Todo", "unstarted"), "s2": ("Done", "completed")}
    tree = itqan_ext.local_tree(rows, states, "e", "P")
    assert tree["total"] == 3
    assert tree["by_state"] == {"Todo": 2, "Done": 1}
    assert tree["not_done"] == ["P-2", "P-4"]
    assert {r["identifier"]: r["depth"] for r in tree["results"]} == {"P-2": 1, "P-3": 1, "P-4": 2}
    assert itqan_ext.local_tree(rows, states, "e", "P", depth=1)["total"] == 2
