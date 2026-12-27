"""Trace, session and observation reads over Observations API v2 (GET /api/public/v2/observations).

Langfuse Cloud removes GET /traces, /traces/{id}, /sessions and the v1 /observations routes on
2026-11-16. These tests pin the v2 routing on the v4 fake (which mirrors the real endpoint), the
404/405 fallback for servers without v2, and that the tools keep their legacy output shape.
"""

from __future__ import annotations

import asyncio
import functools
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tests.fakes import (
    FakeContext,
    FakeLangfuseV4,
    FakeObservation,
    FakeSelfHostedLangfuse,
    FakeTrace,
    _ObservationsV4API,
    _v2_condition_matches,
)

T0 = datetime.now(timezone.utc) - timedelta(minutes=10)


@pytest.fixture()
def v4_state(tmp_path):
    """Return an MCPState backed by the v4 fake client."""
    from langfuse_mcp.__main__ import MCPState

    return MCPState(langfuse_client=FakeLangfuseV4(), dump_dir=str(tmp_path))


def _add_trace(client: Any, trace_id: str, *, minutes: int, session_id: str | None = "s_a", tags: list[str] | None = None) -> None:
    """Add a trace with a root span and one child generation, ``minutes`` after T0."""
    start = T0 + timedelta(minutes=minutes)
    root_id, child_id = f"{trace_id}_root", f"{trace_id}_gen"
    client._store.observations[root_id] = FakeObservation(
        id=root_id,
        type="AGENT",
        name="agent",
        status="SUCCEEDED",
        start_time=start,
        end_time=start + timedelta(seconds=3),
        trace_id=trace_id,
        metadata={"route": "support"},
        input={"question": "where is my order?"},
        output="It ships tomorrow.",
        total_cost=0.25,
    )
    client._store.observations[child_id] = FakeObservation(
        id=child_id,
        type="GENERATION",
        name="llm",
        status="SUCCEEDED",
        start_time=start + timedelta(seconds=1),
        end_time=start + timedelta(seconds=2),
        trace_id=trace_id,
        parent_observation_id=root_id,
        total_cost=0.5,
    )
    client._store.traces[trace_id] = FakeTrace(
        id=trace_id,
        name="support-turn",
        user_id="user_a",
        session_id=session_id,
        created_at=start,
        tags=tags or ["prod"],
        observations=[root_id, child_id],
    )


def _filters(call: dict[str, Any]) -> list[dict[str, Any]]:
    return json.loads(call["filter"])


def _fetch_traces(state: Any, **overrides: Any) -> Any:
    from langfuse_mcp.__main__ import fetch_traces

    kwargs: dict[str, Any] = {
        "age": 60,
        "name": None,
        "user_id": None,
        "session_id": None,
        "metadata": None,
        "page": 1,
        "limit": 50,
        "tags": None,
        "include_observations": False,
        "output_mode": "compact",
    }
    kwargs.update(overrides)
    return asyncio.run(fetch_traces(FakeContext(state), **kwargs))


@pytest.mark.parametrize("value, expected", [("", None), ("known", "known")])
def test_parity_trace_context_optional_strings(value, expected):
    """The rebuilt trace uses legacy nulls for missing trace-context strings."""
    from langfuse_mcp.__main__ import _trace_from_v2_root

    trace = _trace_from_v2_root({"trace_id": "trace_1", "session_id": value, "user_id": value, "release": value})
    assert (trace["session_id"], trace["user_id"], trace["release"]) == (expected, expected, expected)


def test_parity_empty_trace_context_in_trace_and_session_reads(v4_state, monkeypatch):
    """Trace lists, one trace, and session summaries agree on empty user context."""
    from langfuse_mcp.__main__ import fetch_sessions, fetch_trace

    _add_trace(v4_state.langfuse_client, "trace_empty", minutes=1, session_id="session_a")
    original = _ObservationsV4API._row

    def empty_context(self, obs):
        row = original(self, obs)
        if row["traceId"] == "trace_empty":
            row["userId"] = ""
            row["release"] = ""
        return row

    monkeypatch.setattr(_ObservationsV4API, "_row", empty_context)
    listed = _fetch_traces(v4_state)["data"][0]
    fetched = asyncio.run(fetch_trace(FakeContext(v4_state), trace_id="trace_empty", output_mode="compact"))["data"]
    sessions = asyncio.run(fetch_sessions(FakeContext(v4_state), age=60, output_mode="compact"))["data"]

    assert listed["user_id"] is None and listed["release"] is None
    assert fetched["user_id"] is None and fetched["release"] is None
    assert next(session for session in sessions if session["id"] == "session_a")["user_id"] is None


def test_parity_compact_trace_page_keeps_fifty_ids_with_large_io(v4_state):
    """The default compact result retains every actionable ID within its size budget."""
    from langfuse_mcp.__main__ import MAX_RESPONSE_SIZE

    client = v4_state.langfuse_client
    ids = [f"ced71c8c-47cf-4834-abcd-{number:012d}" for number in range(50)]
    for number, trace_id in enumerate(ids):
        _add_trace(client, trace_id, minutes=1)
        client._store.observations[f"{trace_id}_root"].start_time += timedelta(seconds=number)
        client._store.observations[f"{trace_id}_root"].input = "x" * 3000
        client._store.observations[f"{trace_id}_root"].output = "y" * 3000

    result = _fetch_traces(v4_state)
    returned = result["data"]
    assert len(returned) == 50
    assert {row["id"] for row in returned} == set(ids)
    assert len(json.dumps(returned)) <= MAX_RESPONSE_SIZE
    assert all("input" not in row or len(row["input"]) < 3000 for row in returned)


def _add_virtual_trace(client: Any, trace_id: str, *, minutes: int = 1) -> None:
    """Add a migration-created root above one real span and its child."""
    _add_trace(client, trace_id, minutes=minutes)
    real_root = client._store.observations[f"{trace_id}_root"]
    virtual_id = f"t-{trace_id}"
    client._store.observations[virtual_id] = FakeObservation(
        id=virtual_id,
        type="SPAN",
        name="support-turn",
        status="SUCCEEDED",
        start_time=real_root.start_time,
        end_time=real_root.end_time,
        trace_id=trace_id,
    )
    real_root.parent_observation_id = virtual_id
    client._store.traces[trace_id].observations.append(virtual_id)


def test_parity_virtual_root_is_hidden_from_lists_but_explicit_fetch_works(v4_state):
    """Only the exact migration root is hidden; a different t-prefix ID survives."""
    from langfuse_mcp.__main__ import fetch_observation, fetch_observations, fetch_trace, get_session_details, get_user_sessions

    client = v4_state.langfuse_client
    _add_virtual_trace(client, "trace_virtual")
    real_root = client._store.observations["trace_virtual_root"]
    client._store.observations["t-other"] = FakeObservation(
        id="t-other",
        type="SPAN",
        name="other",
        status="SUCCEEDED",
        start_time=real_root.start_time,
        end_time=real_root.end_time,
        trace_id="trace_virtual",
        parent_observation_id="t-trace_virtual",
    )
    listed = asyncio.run(fetch_observations(FakeContext(v4_state), age=60, trace_id="trace_virtual", output_mode="compact"))["data"]
    trace_list = _fetch_traces(v4_state, include_observations=True)["data"]
    trace = asyncio.run(fetch_trace(FakeContext(v4_state), trace_id="trace_virtual", include_observations=True, output_mode="compact"))[
        "data"
    ]
    session = asyncio.run(get_session_details(FakeContext(v4_state), session_id="s_a", include_observations=True, output_mode="compact"))[
        "data"
    ]
    user_sessions = asyncio.run(
        get_user_sessions(FakeContext(v4_state), user_id="user_a", age=60, include_observations=True, output_mode="compact")
    )["data"]
    explicit = asyncio.run(fetch_observation(FakeContext(v4_state), observation_id="t-trace_virtual", output_mode="compact"))["data"]
    explicit_child = asyncio.run(fetch_observation(FakeContext(v4_state), observation_id="trace_virtual_root", output_mode="compact"))[
        "data"
    ]

    expected = {"trace_virtual_root", "trace_virtual_gen", "t-other"}
    assert {row["id"] for row in listed} == expected
    assert {row["id"] for row in trace_list[0]["observations"]} == expected
    assert {row["id"] for row in trace["observations"]} == expected
    assert trace["name"] == "support-turn"
    assert next(row for row in listed if row["id"] == "trace_virtual_root")["parent_observation_id"] is None
    assert next(row for row in listed if row["id"] == "t-other")["parent_observation_id"] is None
    assert {row["id"] for row in session["traces"][0]["observations"]} == expected
    assert {row["id"] for row in user_sessions[0]["traces"][0]["observations"]} == expected
    assert explicit["id"] == "t-trace_virtual"
    assert explicit_child["parent_observation_id"] is None


def test_parity_native_root_is_unchanged(v4_state):
    """A native OTel trace without a migration root keeps its observations and parents."""
    from langfuse_mcp.__main__ import fetch_observations

    _add_trace(v4_state.langfuse_client, "native", minutes=1)
    rows = asyncio.run(fetch_observations(FakeContext(v4_state), age=60, trace_id="native", output_mode="compact"))["data"]
    assert {row["id"] for row in rows} == {"native_root", "native_gen"}
    assert next(row for row in rows if row["id"] == "native_gen")["parent_observation_id"] == "native_root"


def test_parity_error_scan_excludes_virtual_root(v4_state):
    """Exception tools do not count a migration root as another ERROR observation."""
    from langfuse_mcp.__main__ import _scan_error_observations

    client = v4_state.langfuse_client
    _add_virtual_trace(client, "trace_error")
    client._store.observations["t-trace_error"].level = "ERROR"
    client._store.observations["trace_error_root"].level = "ERROR"

    rows = _scan_error_observations(client, from_start_time=T0, to_start_time=datetime.now(timezone.utc))

    assert {row["id"] for row in rows} == {"trace_error_root"}
    assert rows[0]["parent_observation_id"] is None


@pytest.mark.parametrize(
    ("operator", "expected"),
    [("<", True), ("<=", True), (">", False), (">=", False)],
)
def test_v2_datetime_filter_compares_start_time(operator: str, expected: bool):
    """The fake applies all four ordered datetime operators."""
    row = {"startTime": T0.isoformat()}
    condition = {"type": "datetime", "column": "startTime", "operator": operator, "value": (T0 + timedelta(seconds=1)).isoformat()}

    assert _v2_condition_matches(row, condition) is expected


def test_v2_datetime_filter_rejects_unknown_operator():
    """An invalid datetime operator fails even when the row lacks that column."""
    condition = {"type": "datetime", "column": "startTime", "operator": "<>", "value": T0.isoformat()}

    with pytest.raises(ValueError, match="datetime filter does not support"):
        _v2_condition_matches({}, condition)


class _Status(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


def test_fetch_traces_lists_root_observations_with_every_condition_in_the_filter(v4_state):
    """Trace name and tags only exist as filter columns, and ``filter`` overrides query params server-side."""
    client = v4_state.langfuse_client
    _add_trace(client, "t_1", minutes=1, tags=["prod", "eu"])

    result = _fetch_traces(v4_state, name="support-turn", user_id="user_a", session_id="s_a", tags="prod,eu")

    call = client.api.observations.calls[-1]
    assert not {"user_id", "session_id", "name", "trace_id", "is_root_observation"} & call.keys()
    columns = {(f["column"], f["operator"]) for f in _filters(call)}
    assert columns == {
        ("isRootObservation", "="),
        ("startTime", ">="),
        ("userId", "="),
        ("sessionId", "="),
        ("traceName", "="),
        ("tags", "all of"),
    }
    assert client.api.trace.last_list_kwargs is None

    [trace] = result["data"]
    assert trace["id"] == "t_1"
    assert trace["name"] == "support-turn"
    assert trace["session_id"] == "s_a"
    assert trace["user_id"] == "user_a"
    assert trace["tags"] == ["prod", "eu"]
    assert trace["input"] == {"question": "where is my order?"}
    assert trace["html_path"] == "/project/project_1/traces/t_1"


def test_fetch_traces_excludes_roots_older_than_age(v4_state):
    """The startTime lower bound removes a root just beyond the requested age."""
    client = v4_state.langfuse_client
    _add_trace(client, "inside", minutes=-49)
    _add_trace(client, "outside", minutes=-51)

    result = _fetch_traces(v4_state, age=60)

    assert [trace["id"] for trace in result["data"]] == ["inside"]


def test_fetch_traces_include_observations_hydrates_from_v2(v4_state):
    """Observations come from the v2 listing, as snake_case rows."""
    client = v4_state.langfuse_client
    _add_trace(client, "t_1", minutes=1)

    result = _fetch_traces(v4_state, name="support-turn", include_observations=True)

    [trace] = result["data"]
    assert {obs["id"] for obs in trace["observations"]} == {"t_1_root", "t_1_gen"}
    assert all(obs["trace_id"] == "t_1" and "start_time" in obs for obs in trace["observations"])
    assert client.api.legacy.observations_v1.last_get_kwargs is None


def test_fetch_traces_reads_the_observations_of_all_traces_together(v4_state):
    """Observations of a page of traces take one bulk request, not one request per trace."""
    client = v4_state.langfuse_client
    for number in range(5):
        _add_trace(client, f"t_{number}", minutes=number)
    _add_trace(client, "t_other", minutes=9, session_id="s_b")

    result = _fetch_traces(v4_state, session_id="s_a", include_observations=True, output_mode="full_json_string")

    traces = json.loads(result)
    assert [(trace["id"], {obs["id"] for obs in trace["observations"]}) for trace in traces] == [
        (f"t_{number}", {f"t_{number}_root", f"t_{number}_gen"}) for number in (4, 3, 2, 1, 0)
    ]
    assert len(client.api.observations.calls) == 2, "expected one trace listing and one bulk read of observations"


def test_fetch_traces_ignores_observations_of_other_traces(v4_state):
    """A server that ignores the traceId filter also returns the rows of traces that were not asked for."""
    client = v4_state.langfuse_client
    _add_trace(client, "t_1", minutes=1)
    _add_trace(client, "t_other", minutes=2, session_id="s_b")
    serve = client.api.observations.get_many

    @functools.wraps(serve)
    def without_trace_filter(*, filter=None, **kwargs):
        conditions = [condition for condition in json.loads(filter) if condition["column"] != "traceId"]
        return serve(filter=json.dumps(conditions), **kwargs)

    client.api.observations.get_many = without_trace_filter

    try:
        result = _fetch_traces(v4_state, session_id="s_a", include_observations=True)
    except KeyError as exc:
        pytest.fail(f"a row of another trace failed the whole call: KeyError {exc}")

    [trace] = result["data"]
    assert {obs["id"] for obs in trace["observations"]} == {"t_1_root", "t_1_gen"}


def test_fetch_traces_metadata_filter_reaches_the_server(v4_state):
    """A matching trace is found although newer traces without the metadata fill the requested page."""
    client = v4_state.langfuse_client
    for minutes in (1, 2, 3):
        _add_trace(client, f"t_{minutes}", minutes=minutes)
    client._store.observations["t_1_root"].metadata = {"route": "billing", "attempt": 3, "retry": True}

    result = _fetch_traces(v4_state, metadata={"route": "billing", "attempt": 3, "retry": True}, limit=1)

    assert [trace["id"] for trace in result["data"]] == ["t_1"]


def test_compact_output_says_what_it_dropped(v4_state):
    """Compact mode drops observations from a long list; the result says so and names the way to get them."""
    client = v4_state.langfuse_client
    for minutes in range(5):
        _add_trace(client, f"t_{minutes}", minutes=minutes)
        client._store.observations[f"t_{minutes}_root"].input = "x" * 3000
        client._store.observations[f"t_{minutes}_root"].output = "y" * 3000
        for number in range(8):
            child = replace(client._store.observations[f"t_{minutes}_gen"], id=f"t_{minutes}_gen_{number}", input="z" * 3000)
            client._store.observations[child.id] = child

    result = _fetch_traces(v4_state, include_observations=True)

    assert "full_json_string" in result["metadata"].get("truncated", "")
    assert all("10 observations" in trace["_note"] for trace in result["data"])


def test_fetch_traces_page_two_walks_the_cursor(v4_state):
    """``page`` survives on the cursor-only endpoint: skipped pages are requested with ``core`` only."""
    client = v4_state.langfuse_client
    for minutes in (1, 2, 3):
        _add_trace(client, f"t_{minutes}", minutes=minutes)

    result = _fetch_traces(v4_state, name="support-turn", limit=1, page=2)

    assert [trace["id"] for trace in result["data"]] == ["t_2"]
    assert result["metadata"]["next_page"] == 3
    skip_call, page_call = client.api.observations.calls[-2:]
    assert skip_call["fields"] == "core" and skip_call["cursor"] is None
    assert page_call["cursor"] == "1"


def test_page_beyond_the_walk_cap_raises(v4_state):
    """A page past the cursor-walk cap fails loudly instead of issuing unbounded requests."""
    from langfuse_mcp.__main__ import V2_PAGE_WALK_MAX

    with pytest.raises(RuntimeError, match="ERR_LANGFUSE_V2_PAGE_LIMIT"):
        _fetch_traces(v4_state, page=V2_PAGE_WALK_MAX + 1)


def test_fetch_trace_rebuilds_the_trace_from_its_observation_rows(v4_state):
    """fetch_trace rebuilds the trace from v2 rows, sums costs and reads scores via Scores API v3."""
    from langfuse_mcp.__main__ import fetch_trace

    client = v4_state.langfuse_client
    _add_trace(client, "t_1", minutes=1)
    client._store.scores["score_1"].trace_id = "t_1"

    result = asyncio.run(fetch_trace(FakeContext(v4_state), trace_id="t_1", include_observations=True, output_mode="compact"))

    trace = result["data"]
    assert trace["id"] == "t_1"
    assert trace["output"] == "It ships tomorrow."
    assert trace["total_cost"] == pytest.approx(0.75)
    assert {obs["id"] for obs in trace["observations"]} == {"t_1_root", "t_1_gen"}
    assert [score["id"] for score in trace["scores"]] == ["score_1"]
    assert client.api.scores_v3.calls[-1]["trace_id"] == "t_1"
    assert client.api.trace.last_get_kwargs is None


def test_fetch_trace_without_observations_reads_root_io_by_id(v4_state):
    """The all-rows listing skips IO; only the root row is read with IO and metadata."""
    from langfuse_mcp.__main__ import V2_TRACE_COST_FIELDS, fetch_trace

    client = v4_state.langfuse_client
    _add_trace(client, "t_1", minutes=1)

    result = asyncio.run(fetch_trace(FakeContext(v4_state), trace_id="t_1", include_observations=False, output_mode="compact"))

    trace = result["data"]
    assert "observations" not in trace
    assert trace["input"] == {"question": "where is my order?"}
    assert trace["metadata"] == {"route": "support"}
    rows_call, root_call = client.api.observations.calls[:2]
    assert rows_call["trace_id"] == "t_1" and rows_call["fields"] == V2_TRACE_COST_FIELDS
    assert {f["column"]: f["value"] for f in _filters(root_call)} == {"id": "t_1_root", "traceId": "t_1"}


def test_fetch_trace_for_an_unknown_id_raises(v4_state):
    """A trace id with no observation rows is reported as not found."""
    from langfuse_mcp.__main__ import fetch_trace

    with pytest.raises(RuntimeError, match="ERR_LANGFUSE_TRACE_NOT_FOUND"):
        asyncio.run(fetch_trace(FakeContext(v4_state), trace_id="missing", include_observations=False, output_mode="compact"))


def test_fetch_observations_page_two_works_on_v2(v4_state):
    """page>1 used to raise on cursor-only clients; v2 walks the cursor instead."""
    from langfuse_mcp.__main__ import fetch_observations

    client = v4_state.langfuse_client
    _add_trace(client, "t_1", minutes=1)

    result = asyncio.run(
        fetch_observations(
            FakeContext(v4_state),
            type=None,
            age=60,
            name=None,
            user_id=None,
            trace_id="t_1",
            parent_observation_id=None,
            page=2,
            limit=1,
            output_mode="compact",
        )
    )

    assert [obs["id"] for obs in result["data"]] == ["t_1_root"]
    assert client.api.observations.calls[-1]["trace_id"] == "t_1"
    assert client.api.legacy.observations_v1.last_get_many_kwargs is None


def test_fetch_observations_excludes_rows_older_than_age(v4_state):
    """The startTime lower bound excludes observations just outside the window."""
    from langfuse_mcp.__main__ import fetch_observations

    client = v4_state.langfuse_client
    _add_trace(client, "inside", minutes=-49)
    _add_trace(client, "outside", minutes=-51)

    result = asyncio.run(
        fetch_observations(
            FakeContext(v4_state),
            type=None,
            age=60,
            name=None,
            user_id=None,
            trace_id=None,
            parent_observation_id=None,
            page=1,
            limit=50,
            output_mode="compact",
        )
    )

    assert {obs["id"] for obs in result["data"]} == {"inside_root", "inside_gen"}


def test_fetch_sessions_groups_root_observations_by_session(v4_state):
    """Sessions come from root observations grouped by sessionId, newest activity first."""
    from langfuse_mcp.__main__ import fetch_sessions

    client = v4_state.langfuse_client
    _add_trace(client, "t_1", minutes=1, session_id="s_old")
    _add_trace(client, "t_2", minutes=2, session_id="s_new")
    _add_trace(client, "t_3", minutes=3, session_id="s_old")
    _add_trace(client, "t_4", minutes=4, session_id=None)

    result = asyncio.run(fetch_sessions(FakeContext(v4_state), age=60, page=1, limit=2, output_mode="compact"))

    # Newest activity first; t_4 has no session, and the seeded 2023 session_1 is outside the window.
    assert [session["id"] for session in result["data"]] == ["s_old", "s_new"]
    assert result["data"][0]["last_trace_at"] == (T0 + timedelta(minutes=3)).isoformat()
    assert "next_page" not in result["metadata"]
    assert {"column": "sessionId", "operator": "is not null", "type": "null", "value": ""} in _filters(client.api.observations.calls[-1])
    assert client.api.sessions.last_list_kwargs is None


def test_fetch_sessions_excludes_sessions_older_than_age(v4_state):
    """A session whose root is just outside the window does not appear."""
    from langfuse_mcp.__main__ import fetch_sessions

    client = v4_state.langfuse_client
    _add_trace(client, "inside", minutes=-49, session_id="inside_session")
    _add_trace(client, "outside", minutes=-51, session_id="outside_session")

    result = asyncio.run(fetch_sessions(FakeContext(v4_state), age=60, page=1, limit=50, output_mode="compact"))

    assert [session["id"] for session in result["data"]] == ["inside_session"]


def test_get_session_details_filters_by_session_without_a_time_bound(v4_state):
    """Mirrors the v3 regression: no epoch-zero lower bound on the session lookup."""
    from langfuse_mcp.__main__ import get_session_details

    client = v4_state.langfuse_client
    _add_trace(client, "t_1", minutes=1, session_id="s_x")

    result = asyncio.run(get_session_details(FakeContext(v4_state), session_id="s_x", include_observations=False, output_mode="compact"))

    assert result["data"]["found"] is True
    assert result["data"]["trace_count"] == 1
    columns = {f["column"] for f in _filters(client.api.observations.calls[-1])}
    assert "sessionId" in columns and "startTime" not in columns


def test_get_session_details_covers_the_whole_session(v4_state, monkeypatch):
    """The tool walks every page, so a long session is not cut."""
    from langfuse_mcp import __main__ as server

    monkeypatch.setattr(server, "V2_MAX_LIMIT", 50)
    client = v4_state.langfuse_client
    for number in range(120):
        _add_trace(client, f"t_{number}", minutes=-number, session_id="s_long")

    session = asyncio.run(server.get_session_details(FakeContext(v4_state), session_id="s_long"))["data"]

    assert session["trace_count"] == 120


def test_get_session_details_orders_first_and_last_timestamp(v4_state):
    """Rows arrive newest first; the session's first timestamp is still the oldest one."""
    from langfuse_mcp.__main__ import get_session_details

    client = v4_state.langfuse_client
    for minutes in (1, 2):
        _add_trace(client, f"t_{minutes}", minutes=minutes, session_id="s_x")

    session = asyncio.run(get_session_details(FakeContext(v4_state), session_id="s_x"))["data"]

    assert session["first_timestamp"] == (T0 + timedelta(minutes=1)).isoformat()
    assert session["last_timestamp"] == (T0 + timedelta(minutes=2)).isoformat()


def test_get_session_details_covers_the_whole_session_on_the_legacy_route(tmp_path):
    """The legacy route serves at most 100 traces per page, so the tool walks its pages."""
    from langfuse_mcp.__main__ import MCPState, get_session_details

    client = FakeSelfHostedLangfuse()
    rows = [
        {"id": f"t_{number}", "session_id": "s_long", "timestamp": (T0 - timedelta(minutes=number)).isoformat()} for number in range(120)
    ]

    def list_traces(*, page=None, limit=None, **kwargs):
        assert limit <= 100, "the v1 API rejects limit > 100"
        start = (page - 1) * limit
        return {"data": rows[start : start + limit], "meta": {"page": page, "total_pages": -(-len(rows) // limit)}}

    client.api.trace.list = list_traces
    state = MCPState(langfuse_client=client, dump_dir=str(tmp_path))

    session = asyncio.run(get_session_details(FakeContext(state), session_id="s_long"))["data"]

    assert session["trace_count"] == 120
    assert (session["first_timestamp"], session["last_timestamp"]) == (rows[-1]["timestamp"], rows[0]["timestamp"])


def test_get_session_details_counts_a_trace_once_when_legacy_pages_shift(tmp_path):
    """A trace that arrives between two page requests moves the last row of page 1 to page 2."""
    from langfuse_mcp.__main__ import MCPState, get_session_details

    client = FakeSelfHostedLangfuse()
    rows = [
        {"id": f"t_{number}", "session_id": "s_long", "timestamp": (T0 - timedelta(minutes=number)).isoformat()} for number in range(120)
    ]

    def list_traces(*, page=None, limit=None, **kwargs):
        start = (page - 1) * limit
        response = {"data": rows[start : start + limit], "meta": {"page": page, "total_pages": 2}}
        rows.insert(0, {**rows[0], "id": f"t_new_{page}"})
        return response

    client.api.trace.list = list_traces
    state = MCPState(langfuse_client=client, dump_dir=str(tmp_path))

    session = asyncio.run(get_session_details(FakeContext(state), session_id="s_long"))["data"]

    assert session["trace_count"] == 120


def test_get_user_sessions_covers_every_trace_in_the_window(v4_state):
    """Sessions behind the user's newest 100 traces appear, and compact rows keep their count and time range."""
    from langfuse_mcp.__main__ import get_user_sessions

    client = v4_state.langfuse_client
    for number in range(150):
        _add_trace(client, f"t_{number}", minutes=-number, session_id=f"s_{number // 50}")

    sessions = asyncio.run(get_user_sessions(FakeContext(v4_state), user_id="user_a", age=1440))["data"]

    assert [(session["id"], session.get("trace_count")) for session in sessions] == [("s_0", 50), ("s_1", 50), ("s_2", 50)]
    assert sessions[1]["first_timestamp"] == (T0 - timedelta(minutes=99)).isoformat()
    assert sessions[1]["last_timestamp"] == (T0 - timedelta(minutes=50)).isoformat()


def test_session_traces_past_the_observation_limit_say_how_to_read_them(v4_state, monkeypatch):
    """Observations are read only for the newest traces; older traces carry a pointer to fetch_trace instead."""
    from langfuse_mcp import __main__ as server

    monkeypatch.setattr(server, "SESSION_OBSERVATION_TRACES", 2, raising=False)
    client = v4_state.langfuse_client
    for number in range(3):
        _add_trace(client, f"t_{number}", minutes=-number, session_id="s_x")

    result = asyncio.run(
        server.get_session_details(FakeContext(v4_state), session_id="s_x", include_observations=True, output_mode="full_json_string")
    )

    newest, middle, oldest = json.loads(result)["traces"]
    assert len(newest["observations"]) == len(middle["observations"]) == 2
    assert "observations" not in oldest
    assert "fetch_trace" in oldest["observations_omitted"]


@pytest.mark.parametrize("output_mode", ["compact", "full_json_file"])
def test_session_metadata_counts_the_traces_without_observations(v4_state, monkeypatch, output_mode):
    """Compaction drops the per-trace markers and no output mode holds the unread observations, so metadata says it."""
    from langfuse_mcp import __main__ as server

    monkeypatch.setattr(server, "SESSION_OBSERVATION_TRACES", 2, raising=False)
    client = v4_state.langfuse_client
    for number in range(3):
        _add_trace(client, f"t_{number}", minutes=-number, session_id="s_x")
    _add_trace(client, "t_no_session", minutes=-3, session_id=None)

    options = {"include_observations": True, "output_mode": output_mode}
    details = asyncio.run(server.get_session_details(FakeContext(v4_state), session_id="s_x", **options))
    sessions = asyncio.run(server.get_user_sessions(FakeContext(v4_state), user_id="user_a", age=1440, **options))

    for result in (details, sessions):
        note = result["metadata"].get("observations_omitted", "")
        assert "1 of 3 traces" in note
        assert "fetch_trace" in note


@pytest.mark.parametrize("status_code", [404, 405, 501])
def test_servers_without_v2_fall_back_to_the_legacy_routes(v4_state, monkeypatch, status_code):
    """A self-hosted Langfuse v3 answers 404, or 501 from 3.143 to 3.158, on /v2/observations; every read falls back."""
    from langfuse_mcp.__main__ import fetch_observation, fetch_sessions, fetch_trace, find_exceptions

    client = v4_state.langfuse_client

    def v2_not_served(self: Any, *, cursor=None, filter=None, **kwargs: Any) -> Any:
        raise _Status(status_code)

    # The signature keeps cursor + filter, so the capability check still selects v2.
    monkeypatch.setattr(_ObservationsV4API, "get_many", v2_not_served)

    _fetch_traces(v4_state)
    asyncio.run(fetch_trace(FakeContext(v4_state), trace_id="trace_1", include_observations=False, output_mode="compact"))
    asyncio.run(fetch_sessions(FakeContext(v4_state), age=60, page=1, limit=5, output_mode="compact"))
    asyncio.run(fetch_observation(FakeContext(v4_state), observation_id="obs_1", output_mode="compact"))
    asyncio.run(find_exceptions(FakeContext(v4_state), age=60))

    assert client.api.trace.last_list_kwargs is not None
    assert client.api.trace.last_get_kwargs is not None
    assert client.api.sessions.last_list_kwargs is not None
    assert client.api.legacy.observations_v1.last_get_kwargs is not None


def test_other_v2_errors_propagate_without_a_fallback(v4_state, monkeypatch):
    """Only 404, 405 and 501 mean 'v2 not served'; any other error propagates."""
    client = v4_state.langfuse_client

    def server_error(self: Any, *, cursor=None, filter=None, **kwargs: Any) -> Any:
        raise _Status(500)

    monkeypatch.setattr(_ObservationsV4API, "get_many", server_error)

    with pytest.raises(_Status):
        _fetch_traces(v4_state)
    assert client.api.trace.last_list_kwargs is None


def test_normalize_v2_row_snake_cases_keys_and_parses_json_io():
    """v2 rows get the snake_case keys and parsed IO the v1 SDK models produced."""
    from langfuse_mcp.__main__ import _normalize_v2_row

    row = {
        "traceId": "t",
        "startTime": "2026-09-01T12:00:00Z",
        "timeToFirstToken": 0.2,
        "input": '{"a": 1}',
        "output": "plain text",
        "metadata": {"camelKey": "kept"},
    }

    assert _normalize_v2_row(row) == {
        "trace_id": "t",
        "start_time": "2026-09-01T12:00:00Z",
        "time_to_first_token": 0.2,
        "input": {"a": 1},
        "output": "plain text",
        "metadata": {"camelKey": "kept"},
    }


def test_get_observations_v2_method_needs_cursor_and_filter():
    """The v2 route is selected only when the method takes both cursor and filter."""
    from types import SimpleNamespace

    from langfuse_mcp import _compat

    def cursor_only(*, cursor=None, limit=None):
        return None

    def cursor_and_filter(*, cursor=None, limit=None, filter=None):
        return None

    assert (
        _compat.get_observations_v2_method(SimpleNamespace(api=SimpleNamespace(observations=SimpleNamespace(get_many=cursor_only)))) is None
    )
    v2_shape = SimpleNamespace(api=SimpleNamespace(observations=SimpleNamespace(get_many=cursor_and_filter)))
    assert _compat.get_observations_v2_method(v2_shape) is cursor_and_filter
