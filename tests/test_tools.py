"""Unit tests for langfuse-mcp tool functions."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import wraps
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes import FakeContext, FakeLangfuseV4, FakeObservation, FakePaginatedResponse, FakeSelfHostedLangfuse


@pytest.fixture()
def state(tmp_path):
    """Return an MCPState on a server without Observations API v2, so reads use the legacy routes."""
    from langfuse_mcp.__main__ import MCPState

    return MCPState(langfuse_client=FakeSelfHostedLangfuse(), dump_dir=str(tmp_path))


@pytest.fixture(params=["legacy", "v2"])
def observation_state(request, tmp_path):
    """Return an MCPState on a server without and with Observations API v2.

    Without it, ``api.observations.get_many`` answers 404 and the reads fall back to the
    page-based ``api.legacy.observations_v1``.
    """
    from langfuse_mcp.__main__ import MCPState

    client = FakeSelfHostedLangfuse() if request.param == "legacy" else FakeLangfuseV4()
    if request.param == "v2":
        recent = datetime.now(timezone.utc) - timedelta(minutes=1)
        client._store.observations["obs_1"].start_time = recent
        client._store.observations["obs_1"].end_time = recent
    return MCPState(langfuse_client=client, dump_dir=str(tmp_path))


def _observation_list_fake(client):
    """Return whichever fake namespace recorded the last list call (legacy v1 vs v2)."""
    legacy = client.api.legacy.observations_v1
    return legacy if legacy.last_get_many_kwargs is not None else client.api.observations


def _seed_route_decision_observations(client):
    """Add router-neutral route-decision observations to a fake Langfuse client."""
    now = datetime.now(timezone.utc) - timedelta(minutes=1)
    client._store.observations["route_ok"] = FakeObservation(
        id="route_ok",
        trace_id="trace_route",
        type="SPAN",
        name="mcp.route_decision",
        status="SUCCEEDED",
        start_time=now,
        end_time=now,
        metadata={
            "schema_version": "mcp.route_decision.v1",
            "decision_id": "dec_ok",
            "session_id": "session_route",
            "router_name": "wisepick",
            "provider": "canva",
            "execution_type": "api",
            "capability_id": "canva_capability",
            "callable": True,
            "confidence": 0.91,
            "latency_ms": 120,
            "candidate_count": 2,
            "reason_codes": ["capability_match"],
            "top_candidates": [{"rank": 1, "capability_id": "canva_capability", "score": 0.91}],
        },
    )
    client._store.observations["route_low"] = FakeObservation(
        id="route_low",
        trace_id="trace_route",
        type="SPAN",
        name="mcp.route_decision",
        status="SUCCEEDED",
        start_time=now,
        end_time=now,
        metadata={
            "schema_version": "mcp.route_decision.v1",
            "decision_id": "dec_low",
            "session_id": "session_route",
            "router_name": "wisepick",
            "provider": None,
            "execution_type": None,
            "capability_id": None,
            "callable": False,
            "confidence": 0.08,
            "latency_ms": 7535,
            "candidate_count": 5,
            "reason_codes": ["below_threshold"],
            "top_candidates": [{"rank": 1, "capability_id": "canva_capability", "score": 0.08, "pruned": True}],
        },
    )


def _seed_emitted_failed_route_decision(client):
    """Add the real WisePick-emitted no-route span from issue #43 as a fixture.

    Unlike the synthetic ``route_ok`` / ``route_low`` seeds, this is the exact
    failed-path envelope a producing runtime emits: full span envelope with parent
    linkage, a W3C ``traceparent``, the stable protocol fields
    (``router_version`` / ``policy_version`` / ``decision_method`` /
    ``feedback_expected``), and null selected-decision fields for the no-match case.
    It exercises metadata fields the synthetic seeds never set.
    """
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    end = start + timedelta(seconds=5, milliseconds=78)
    client._store.observations["obs_failed_route_19c5fa4"] = FakeObservation(
        id="obs_failed_route_19c5fa4",
        trace_id="trace_wisepick_eval_002",
        parent_observation_id="obs_parent_agent_turn_99f",
        type="SPAN",
        name="mcp.route_decision",
        status="SUCCEEDED",
        start_time=start,
        end_time=end,
        metadata={
            "schema_version": "mcp.route_decision.v1",
            "traceparent": "00-trace_wisepick_eval_002-span_failed_route_19c5fa4-01",
            "decision_id": "dec_19c5fa40a0f64ff4",
            "router_name": "wisepick",
            "router_version": "0.1.6",
            "policy_version": "bootstrap-v0",
            "decision_method": "ecu_deterministic_routing",
            "capability_id": None,
            "provider": None,
            "execution_type": None,
            "callable": False,
            "selected_tool": None,
            "confidence": 0.0008,
            "latency_ms": 5078,
            "candidate_count": 0,
            "top_candidates": [],
            "reason_codes": ["no_match_found"],
            "feedback_expected": False,
        },
    )


def test_fetch_traces_with_observations(state):
    """fetch_traces should use the legacy traces resource and embed observations."""
    from langfuse_mcp.__main__ import fetch_traces

    ctx = FakeContext(state)
    result = asyncio.run(
        fetch_traces(
            ctx,
            age=10,
            name=None,
            user_id=None,
            session_id=None,
            metadata=None,
            page=1,
            limit=50,
            tags=None,
            include_observations=True,
            output_mode="compact",
        )
    )
    assert result["metadata"]["item_count"] == 1
    assert result["data"][0]["id"] == "trace_1"
    assert isinstance(result["data"][0]["observations"], list)
    assert result["data"][0]["observations"][0]["id"] == "obs_1"
    assert state.langfuse_client.api.trace.last_list_kwargs is not None
    trace_kwargs = state.langfuse_client.api.trace.last_list_kwargs
    assert trace_kwargs["limit"] == 50
    assert "observations" in (trace_kwargs.get("fields") or "")


def test_fetch_trace(state):
    """fetch_trace should pull from the legacy traces resource."""
    from langfuse_mcp.__main__ import fetch_trace

    ctx = FakeContext(state)
    result = asyncio.run(fetch_trace(ctx, trace_id="trace_1", include_observations=True, output_mode="compact"))
    assert result["data"]["id"] == "trace_1"
    assert result["data"]["observations"][0]["id"] == "obs_1"
    # include_observations=True scopes the request to all field groups and raises
    # the per-request read timeout so large traces do not time out.
    kwargs = state.langfuse_client.api.trace.last_get_kwargs
    assert kwargs["trace_id"] == "trace_1"
    request_options = kwargs["request_options"]
    assert request_options["additional_query_parameters"]["fields"] == "core,io,scores,observations,metrics"
    assert request_options["timeout_in_seconds"] == 120


def test_fetch_trace_without_observations_scopes_fields(state):
    """include_observations=False must drop the expensive observations field group."""
    from langfuse_mcp.__main__ import fetch_trace

    ctx = FakeContext(state)
    asyncio.run(fetch_trace(ctx, trace_id="trace_1", include_observations=False, output_mode="compact"))
    fields = state.langfuse_client.api.trace.last_get_kwargs["request_options"]["additional_query_parameters"]["fields"]
    assert "observations" not in fields
    assert fields == "core,io,scores,metrics"


def test_fetch_trace_falls_back_for_clients_without_request_options(tmp_path):
    """Older trace clients without request_options still return a trace."""
    from langfuse_mcp.__main__ import MCPState, fetch_trace

    class LegacyTraceAPI:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def get(self, trace_id: str, **kwargs: Any) -> dict[str, Any]:
            self.calls.append({"trace_id": trace_id, **kwargs})
            if "request_options" in kwargs:
                raise TypeError("unexpected keyword argument 'request_options'")
            return {"id": trace_id, "observations": ["obs_1"]}

    class LegacyAPI:
        def __init__(self) -> None:
            self.trace = LegacyTraceAPI()

    class LegacyLangfuse:
        def __init__(self) -> None:
            self.api = LegacyAPI()

    client = LegacyLangfuse()
    state = MCPState(langfuse_client=client, dump_dir=str(tmp_path))
    ctx = FakeContext(state)

    result = asyncio.run(fetch_trace(ctx, trace_id="trace_1", include_observations=True, output_mode="compact"))

    assert result["data"]["id"] == "trace_1"
    assert client.api.trace.calls == [
        {
            "trace_id": "trace_1",
            "request_options": {
                "additional_query_parameters": {"fields": "core,io,scores,observations,metrics"},
                "timeout_in_seconds": 120,
            },
        },
        {"trace_id": "trace_1"},
    ]


def test_fetch_observations(observation_state):
    """fetch_observations should drive the active observations endpoint."""
    from langfuse_mcp.__main__ import fetch_observations

    ctx = FakeContext(observation_state)
    result = asyncio.run(
        fetch_observations(
            ctx,
            type=None,
            age=10,
            name=None,
            user_id=None,
            trace_id=None,
            parent_observation_id=None,
            page=1,
            limit=50,
            output_mode="compact",
        )
    )
    assert result["metadata"]["item_count"] == 1
    assert result["data"][0]["id"] == "obs_1"

    namespace = _observation_list_fake(observation_state.langfuse_client)
    assert namespace.last_get_many_kwargs is not None
    assert namespace.last_get_many_kwargs["limit"] == 50


def test_fetch_observations_type_filter_covers_every_langfuse_observation_type():
    """The Literal on the ``type`` filter must list exactly what the Langfuse SDK's enum lists."""
    import typing

    from langfuse_mcp.__main__ import OBSERVATION_TYPE_LITERAL

    # langfuse.api ObservationType, as of langfuse 4.15
    expected = {"SPAN", "GENERATION", "EVENT", "AGENT", "TOOL", "CHAIN", "RETRIEVER", "EVALUATOR", "EMBEDDING", "GUARDRAIL"}
    assert set(typing.get_args(OBSERVATION_TYPE_LITERAL)) == expected

    try:
        from langfuse.api.ingestion.types.observation_type import ObservationType
    except ModuleNotFoundError:  # the suite stubs langfuse, and SDK 5 has no such type
        return
    assert {member.value for member in ObservationType} == expected


def test_fetch_observations_passes_a_tool_type_filter_through(observation_state):
    """A TOOL filter reaches the observations endpoint unchanged."""
    from langfuse_mcp.__main__ import fetch_observations

    ctx = FakeContext(observation_state)
    asyncio.run(
        fetch_observations(
            ctx,
            type="TOOL",
            age=10,
            name=None,
            user_id=None,
            trace_id=None,
            parent_observation_id=None,
            page=1,
            limit=50,
            output_mode="compact",
        )
    )

    namespace = _observation_list_fake(observation_state.langfuse_client)
    assert namespace.last_get_many_kwargs is not None
    assert namespace.last_get_many_kwargs["type"] == "TOOL"


@pytest.mark.parametrize("observation_type", ["TOOL", "AGENT"])
def test_fetch_observations_type_literal_accepts_non_span_types(observation_type):
    """Types beyond the original SPAN/GENERATION/EVENT trio pass the tool's actual type validation."""
    import typing

    from pydantic import TypeAdapter

    from langfuse_mcp.__main__ import fetch_observations

    annotation = typing.get_type_hints(fetch_observations)["type"]
    assert TypeAdapter(annotation).validate_python(observation_type) == observation_type


def test_fetch_observation(observation_state):
    """fetch_observation resolves via an ``id`` filter on Observations API v2, or via the legacy getter without v2."""
    from langfuse_mcp.__main__ import fetch_observation

    ctx = FakeContext(observation_state)
    result = asyncio.run(fetch_observation(ctx, observation_id="obs_1", output_mode="compact"))
    assert result["data"]["id"] == "obs_1"

    client = observation_state.langfuse_client
    legacy = client.api.legacy.observations_v1
    if isinstance(client, FakeSelfHostedLangfuse):
        assert legacy.last_get_kwargs["observation_id"] == "obs_1"
    else:
        assert legacy.last_get_kwargs is None
        assert json.loads(client.api.observations.last_get_many_kwargs["filter"]) == [
            {"type": "string", "column": "id", "operator": "=", "value": "obs_1"}
        ]


def test_find_route_decisions_filters_on_metadata_contract(observation_state):
    """find_route_decisions should depend on route-decision metadata, not output payload shape."""
    from langfuse_mcp.__main__ import find_route_decisions

    _seed_route_decision_observations(observation_state.langfuse_client)
    ctx = FakeContext(observation_state)
    result = asyncio.run(
        find_route_decisions(
            ctx,
            age=10,
            trace_id=None,
            session_id="session_route",
            decision_id=None,
            router_name="wisepick",
            provider="canva",
            capability_id=None,
            page=1,
            limit=50,
            output_mode="compact",
        )
    )

    assert result["metadata"]["item_count"] == 1
    assert result["metadata"]["metadata_filter"] == {
        "schema_version": "mcp.route_decision.v1",
        "session_id": "session_route",
        "router_name": "wisepick",
        "provider": "canva",
    }
    assert result["data"][0]["decision_id"] == "dec_ok"
    assert result["data"][0]["provider"] == "canva"

    namespace = _observation_list_fake(observation_state.langfuse_client)
    call = namespace.last_get_many_kwargs
    assert call is not None
    if "filter" in call:
        assert {"type": "string", "column": "type", "operator": "=", "value": "SPAN"} in json.loads(call["filter"])
    else:
        assert call["type"] == "SPAN"


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("find_route_decisions", {}),
        ("get_route_decision", {"decision_id": "dec_low"}),
        ("summarize_route_decisions", {}),
        ("find_low_confidence_route_decisions", {}),
    ],
)
def test_route_tools_read_the_project_of_the_caller(tmp_path, tool_name, arguments):
    """An HTTP caller's Authorization header selects the project, not the server's startup credentials."""
    from langfuse_mcp import __main__ as server

    default_client, caller_client = FakeLangfuseV4(), FakeLangfuseV4()
    _seed_route_decision_observations(caller_client)
    state = server.MCPState(langfuse_client=default_client, dump_dir=str(tmp_path))
    state.project_clients[("pk-caller", "sk-caller")] = caller_client
    ctx = FakeContext(state)
    header = "Basic " + base64.b64encode(b"pk-caller:sk-caller").decode()
    ctx.request_context.request = SimpleNamespace(headers={"authorization": header})

    asyncio.run(getattr(server, tool_name)(ctx, **arguments))

    assert default_client.api.observations.calls == []
    assert len(caller_client.api.observations.calls) == 1


def test_parallel_calls_overlap_and_keep_their_projects_apart(tmp_path):
    """Four slow calls from two projects are in flight together, and each caller reads its own project."""
    from langfuse_mcp import __main__ as server

    all_in_flight = threading.Barrier(4, timeout=1)
    state = server.MCPState(langfuse_client=None, dump_dir=str(tmp_path))
    overlapped = []
    for project in ("a", "b"):
        client = FakeLangfuseV4()
        client._store.observations["obs_1"].name = project

        def get_many(serve=client.api.observations.get_many, *, cursor=None, filter=None, **kwargs):
            with contextlib.suppress(threading.BrokenBarrierError):
                all_in_flight.wait()
                overlapped.append(filter)
            return serve(cursor=cursor, filter=filter, **kwargs)

        client.api.observations.get_many = get_many
        state.project_clients[(f"pk-{project}", f"sk-{project}")] = client

    async def read_as(project):
        ctx = FakeContext(state)
        header = "Basic " + base64.b64encode(f"pk-{project}:sk-{project}".encode()).decode()
        ctx.request_context.request = SimpleNamespace(headers={"authorization": header})
        return (await server.fetch_observation(ctx, observation_id="obs_1"))["data"]["name"]

    async def read_in_parallel():
        return await asyncio.gather(*(read_as(project) for project in "abab"))

    names = asyncio.run(read_in_parallel())

    assert len(overlapped) == 4, "the calls ran one at a time"
    assert names == ["a", "b", "a", "b"]


def test_dumps_of_the_same_moment_do_not_overwrite_each_other(state, monkeypatch):
    """Parallel calls can save at the same microsecond; the file a caller is given keeps that caller's data."""
    from langfuse_mcp import __main__ as server

    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(server, "datetime", SimpleNamespace(now=lambda tz: moment))

    first = server.save_full_data_to_file({"project": "a"}, "traces", state)
    server.save_full_data_to_file({"project": "b"}, "traces", state)

    with open(first["file_path"]) as saved:
        assert json.load(saved) == {"project": "a"}


def test_route_decision_is_found_behind_newer_spans(tmp_path):
    """The server applies the metadata conditions, so newer unrelated spans cannot push a decision off the page."""
    from langfuse_mcp.__main__ import MCPState, find_route_decisions, get_route_decision

    client = FakeLangfuseV4()
    _seed_route_decision_observations(client)
    now = datetime.now(timezone.utc)
    for number in range(60):
        client._store.observations[f"newer_{number}"] = FakeObservation(
            id=f"newer_{number}", trace_id="trace_other", type="SPAN", name="work", status="SUCCEEDED", start_time=now, end_time=now
        )
    other = client._store.observations["route_ok"]
    client._store.observations["route_other"] = replace(other, id="route_other", trace_id="trace_other")
    ctx = FakeContext(MCPState(langfuse_client=client, dump_dir=str(tmp_path)))

    fetched = asyncio.run(get_route_decision(ctx, decision_id="dec_low", age=10))
    listed = asyncio.run(find_route_decisions(ctx, trace_id="trace_route", decision_id="dec_ok", age=10))

    assert fetched["metadata"]["found"] is True
    assert [decision["observation_id"] for decision in listed["data"]] == ["route_ok"]


def test_get_route_decision_follows_empty_v2_pages_once(tmp_path):
    """A v2 page can be empty while a cursor is present; each cursor is requested one time."""
    from langfuse_mcp.__main__ import MCPState, get_route_decision

    client = FakeLangfuseV4()
    _seed_route_decision_observations(client)
    serve = client.api.observations.get_many
    cursors = []

    @wraps(serve)
    def get_many(*, cursor=None, **kwargs):
        cursors.append(cursor)
        position = int(cursor or 0)
        return serve(**kwargs) if position == 3 else FakePaginatedResponse(data=[], meta={"cursor": str(position + 1)})

    client.api.observations.get_many = get_many
    ctx = FakeContext(MCPState(langfuse_client=client, dump_dir=str(tmp_path)))

    result = asyncio.run(get_route_decision(ctx, decision_id="dec_low", age=10))

    assert result["metadata"]["found"] is True
    assert cursors == [None, "1", "2", "3"]


def test_get_route_decision_walks_pages_on_the_legacy_route(state):
    """The legacy v1 route has no metadata filter, so the tool reads further pages until it finds the decision."""
    from langfuse_mcp.__main__ import get_route_decision

    client = state.langfuse_client
    _seed_route_decision_observations(client)
    rows = [client._store.observations["obs_1"].__dict__] * 150 + [client._store.observations["route_low"].__dict__]

    def get_many(*, page=None, limit=None, **kwargs):
        assert limit <= 100, "the v1 API rejects limit > 100"
        start = (page - 1) * limit
        return FakePaginatedResponse(data=rows[start : start + limit], meta={"page": page, "total_pages": -(-len(rows) // limit)})

    v2_not_served = client.api.observations.get_many
    v2_calls = []

    @wraps(v2_not_served)
    def count_v2_calls(**kwargs):
        v2_calls.append(kwargs)
        return v2_not_served(**kwargs)

    client.api.observations.get_many = count_v2_calls
    client.api.legacy.observations_v1.get_many = get_many

    result = asyncio.run(get_route_decision(FakeContext(state), decision_id="dec_low", age=10))

    assert result["metadata"]["found"] is True
    assert len(v2_calls) == 1, "the v2 route answered 404 for the first page and was tried again"


def test_summarize_route_decisions_counts_all_on_the_legacy_route(state):
    """A summary of the first page must not call its count the total; the v1 route rejects a limit over 100."""
    from langfuse_mcp.__main__ import summarize_route_decisions

    client = state.langfuse_client
    _seed_route_decision_observations(client)
    decision = client._store.observations["route_ok"].__dict__
    limits = []
    client.api.legacy.observations_v1.get_many = _serve_v1_pages([{**decision, "id": f"route_{number}"} for number in range(250)], limits)

    result = asyncio.run(summarize_route_decisions(FakeContext(state), age=10))
    one_page = asyncio.run(summarize_route_decisions(FakeContext(state), age=10, limit=50))

    assert result["data"]["total_decisions"] == result["data"]["provider_counts"]["canva"] == 250
    assert result["metadata"]["filtered_count"] == 250
    assert max(limits) == 100
    assert one_page["data"]["page_decisions"] == 50
    assert "total_decisions" not in one_page["data"]


def test_get_route_decision_returns_metadata_decision(observation_state):
    """get_route_decision should return a single route decision by metadata decision_id."""
    from langfuse_mcp.__main__ import get_route_decision

    _seed_route_decision_observations(observation_state.langfuse_client)
    ctx = FakeContext(observation_state)
    result = asyncio.run(get_route_decision(ctx, decision_id="dec_ok", age=10, output_mode="compact"))

    assert result["metadata"]["found"] is True
    assert result["data"]["decision_id"] == "dec_ok"
    assert result["data"]["capability_id"] == "canva_capability"


def test_find_route_decisions_excludes_non_route_metadata(observation_state):
    """Only observations declaring mcp.route_decision.v1 in metadata should be returned."""
    from langfuse_mcp.__main__ import find_route_decisions

    now = datetime(2026, 5, 19, 11, 6, 34, tzinfo=timezone.utc)
    observation_state.langfuse_client._store.observations["wrong_schema"] = FakeObservation(
        id="wrong_schema",
        trace_id="trace_route",
        type="SPAN",
        name="mcp.route_decision",
        status="SUCCEEDED",
        start_time=now,
        end_time=now,
        metadata={
            "schema_version": "agent.route_decision.v1",
            "decision_id": "dec_wrong",
            "session_id": "session_route",
            "router_name": "wisepick",
        },
    )
    observation_state.langfuse_client._store.observations["missing_metadata"] = FakeObservation(
        id="missing_metadata",
        trace_id="trace_route",
        type="SPAN",
        name="mcp.route_decision",
        status="SUCCEEDED",
        start_time=now,
        end_time=now,
    )

    ctx = FakeContext(observation_state)
    result = asyncio.run(
        find_route_decisions(
            ctx,
            age=10,
            trace_id=None,
            session_id="session_route",
            decision_id=None,
            router_name="wisepick",
            provider=None,
            capability_id=None,
            page=1,
            limit=50,
            output_mode="compact",
        )
    )

    assert result["metadata"]["item_count"] == 0
    assert result["data"] == []


def test_get_route_decision_round_trips_real_emitted_failed_path(observation_state):
    """The real WisePick failed-path envelope (issue #43) round-trips through the read layer.

    Guards the full no-route contract end to end: span envelope linkage, the stable
    protocol fields the synthetic seeds never set, and null selected-decision fields.
    """
    from langfuse_mcp.__main__ import get_route_decision

    _seed_emitted_failed_route_decision(observation_state.langfuse_client)
    ctx = FakeContext(observation_state)
    result = asyncio.run(get_route_decision(ctx, decision_id="dec_19c5fa40a0f64ff4", age=30, output_mode="compact"))

    assert result["metadata"]["found"] is True
    decision = result["data"]
    # Read-layer mapping preserves the schema contract the filter keyed on.
    assert decision["schema_version"] == "mcp.route_decision.v1"
    # Span envelope linkage.
    assert decision["trace_id"] == "trace_wisepick_eval_002"
    assert decision["parent_observation_id"] == "obs_parent_agent_turn_99f"
    assert decision["metadata"]["traceparent"] == "00-trace_wisepick_eval_002-span_failed_route_19c5fa4-01"
    # Stable protocol fields not covered by the synthetic seeds.
    assert decision["router_version"] == "0.1.6"
    assert decision["policy_version"] == "bootstrap-v0"
    assert decision["decision_method"] == "ecu_deterministic_routing"
    assert decision["feedback_expected"] is False
    # No-route contract: null selected-decision fields, no candidates.
    assert decision["callable"] is False
    assert decision["selected_tool"] is None
    assert decision["capability_id"] is None
    assert decision["provider"] is None
    assert decision["execution_type"] is None
    assert decision["confidence"] == 0.0008
    assert decision["candidate_count"] == 0
    assert decision["top_candidates"] == []
    assert decision["reason_codes"] == ["no_match_found"]


def test_find_low_confidence_flags_real_emitted_failed_path(observation_state):
    """The real failed-path envelope is surfaced as both low-confidence and uncallable."""
    from langfuse_mcp.__main__ import find_low_confidence_route_decisions

    _seed_emitted_failed_route_decision(observation_state.langfuse_client)
    ctx = FakeContext(observation_state)
    result = asyncio.run(
        find_low_confidence_route_decisions(
            ctx,
            age=30,
            trace_id=None,
            session_id=None,
            router_name="wisepick",
            provider=None,
            capability_id=None,
            max_confidence=0.5,
            include_uncallable=True,
            page=1,
            limit=50,
            output_mode="compact",
        )
    )

    assert result["metadata"]["item_count"] == 1
    assert result["data"][0]["decision_id"] == "dec_19c5fa40a0f64ff4"
    assert result["data"][0]["callable"] is False


def test_summarize_route_decisions_counts_low_confidence(observation_state):
    """summarize_route_decisions should aggregate over generic metadata fields."""
    from langfuse_mcp.__main__ import summarize_route_decisions

    _seed_route_decision_observations(observation_state.langfuse_client)
    ctx = FakeContext(observation_state)
    result = asyncio.run(
        summarize_route_decisions(
            ctx,
            age=10,
            trace_id=None,
            session_id="session_route",
            router_name="wisepick",
            provider=None,
            capability_id=None,
            max_confidence=0.5,
            page=1,
            limit=50,
        )
    )

    assert result["data"]["total_decisions"] == 2
    assert result["data"]["provider_counts"]["canva"] == 1
    assert result["data"]["provider_counts"]["unknown"] == 1
    assert result["data"]["callable_counts"]["True"] == 1
    assert result["data"]["callable_counts"]["False"] == 1
    assert result["data"]["low_confidence_count"] == 1
    assert result["data"]["uncallable_count"] == 1


def test_find_low_confidence_route_decisions_includes_uncallable(observation_state):
    """find_low_confidence_route_decisions should flag confidence threshold and callable cases."""
    from langfuse_mcp.__main__ import find_low_confidence_route_decisions

    _seed_route_decision_observations(observation_state.langfuse_client)
    ctx = FakeContext(observation_state)
    result = asyncio.run(
        find_low_confidence_route_decisions(
            ctx,
            age=10,
            trace_id=None,
            session_id="session_route",
            router_name="wisepick",
            provider=None,
            capability_id=None,
            max_confidence=0.5,
            include_uncallable=True,
            page=1,
            limit=50,
            output_mode="compact",
        )
    )

    assert result["metadata"]["item_count"] == 1
    assert result["metadata"]["candidate_count"] == 2
    assert result["data"][0]["decision_id"] == "dec_low"
    assert result["data"][0]["callable"] is False


def test_list_observations_cursor_only_rejects_page_gt_one(tmp_path):
    """A v4 client without the page-based legacy fallback must raise on page>1."""
    from types import SimpleNamespace

    from langfuse_mcp.__main__ import _list_observations

    def cursor_only_get_many(*, cursor=None, limit=None, **_: object):
        return SimpleNamespace(data=[], meta=SimpleNamespace(cursor=None))

    cursor_client = SimpleNamespace(api=SimpleNamespace(observations=SimpleNamespace(get_many=cursor_only_get_many)))

    with pytest.raises(RuntimeError, match="legacy.observations_v1"):
        _list_observations(
            cursor_client,
            limit=10,
            page=2,
            from_start_time=None,
            to_start_time=None,
            obs_type=None,
            name=None,
            user_id=None,
            trace_id=None,
            parent_observation_id=None,
            metadata=None,
        )


def test_fetch_sessions(state):
    """fetch_sessions should rely on the legacy sessions resource."""
    from langfuse_mcp.__main__ import fetch_sessions

    ctx = FakeContext(state)
    result = asyncio.run(fetch_sessions(ctx, age=10, page=1, limit=50, output_mode="compact"))
    assert result["metadata"]["item_count"] == 1
    assert result["data"][0]["id"] == "session_1"
    assert state.langfuse_client.api.sessions.last_list_kwargs is not None
    sessions_kwargs = state.langfuse_client.api.sessions.last_list_kwargs
    assert sessions_kwargs["limit"] == 50


def test_get_session_details(state):
    """get_session_details should reuse the legacy traces resource."""
    from langfuse_mcp.__main__ import get_session_details

    ctx = FakeContext(state)
    result = asyncio.run(get_session_details(ctx, session_id="session_1", include_observations=True, output_mode="compact"))
    assert result["data"]["found"] is True
    assert result["data"]["trace_count"] == 1
    assert state.langfuse_client.api.trace.last_list_kwargs is not None
    trace_kwargs = state.langfuse_client.api.trace.last_list_kwargs
    assert trace_kwargs["session_id"] == "session_1"
    # Regression: Langfuse ClickHouse rejects epoch-zero DateTime64 filters.
    assert "from_timestamp" not in trace_kwargs


@pytest.mark.parametrize("observation_state", ["v2"], indirect=True)
def test_get_exception_details_works_when_legacy_trace_read_404s(observation_state):
    """B3: self-hosted server v4 removes legacy trace reads; the scan must run on observations alone."""
    from langfuse_mcp.__main__ import get_exception_details

    client = observation_state.langfuse_client
    _seed_error_observation(client._store, obs_id="obs_trace404", metadata={"code.filepath": "sv4.py"})

    class ServerV4Trace404(Exception):
        status_code = 404

    def trace_gone(*args, **kwargs):
        raise ServerV4Trace404("legacy trace endpoint unavailable on server v4")

    client.api.trace.get = trace_gone

    ctx = FakeContext(observation_state)
    result = asyncio.run(get_exception_details(ctx, trace_id="trace_1", span_id=None, output_mode="compact"))
    assert result["metadata"]["item_count"] == 1
    assert result["data"][0]["observation_id"] == "obs_trace404"


@pytest.mark.parametrize("observation_state", ["v2"], indirect=True)
def test_get_exception_details_freezes_upper_time_bound(observation_state):
    """get_exception_details scans by trace_id with one frozen to_start_time upper bound and no lower bound."""
    from langfuse_mcp.__main__ import get_exception_details

    ctx = FakeContext(observation_state)
    result = asyncio.run(get_exception_details(ctx, trace_id="trace_1", span_id=None, output_mode="compact"))
    assert isinstance(result["data"], list)
    assert result["metadata"]["item_count"] == len(result["data"])

    obs_kwargs = observation_state.langfuse_client.api.observations.last_get_many_kwargs
    assert obs_kwargs is not None
    assert obs_kwargs["trace_id"] == "trace_1"
    assert "from_start_time" not in obs_kwargs
    assert "to_start_time" in obs_kwargs
    assert obs_kwargs["to_start_time"] <= datetime.now(tz=timezone.utc)


def test_fetch_traces_full_json_string(state):
    """fetch_traces should honor explicit output mode strings."""
    from langfuse_mcp.__main__ import fetch_traces

    ctx = FakeContext(state)
    result = asyncio.run(
        fetch_traces(
            ctx,
            age=10,
            name=None,
            user_id=None,
            session_id=None,
            metadata=None,
            page=1,
            limit=50,
            tags=None,
            include_observations=False,
            output_mode="full_json_string",
        )
    )
    assert isinstance(result, str)
    loaded = json.loads(result)
    assert isinstance(loaded, list)


def _serve_v1_pages(rows, requests):
    """Return a v1 list method with the pages and the ``meta`` of Langfuse 3; it records the limit of each request."""

    def list_rows(*, page=1, limit=50, **kwargs):
        requests.append(limit)
        start = (page - 1) * limit
        meta = {"page": page, "limit": limit, "totalItems": len(rows), "totalPages": -(-len(rows) // limit)}
        return FakePaginatedResponse(data=rows[start : start + limit], meta=meta)

    return list_rows


@pytest.mark.parametrize("tool_name", ["fetch_traces", "fetch_sessions", "fetch_observations"])
def test_limit_over_the_v1_maximum_reads_more_server_pages(state, tool_name):
    """The v1 routes answer HTTP 400 to a limit over 100, and next_page must count pages of the caller's size."""
    from langfuse_mcp import __main__ as server

    rows, requests = [{"id": f"row_{number}"} for number in range(280)], []
    api = state.langfuse_client.api
    api.trace.list = api.sessions.list = api.legacy.observations_v1.get_many = _serve_v1_pages(rows, requests)

    pages = [asyncio.run(getattr(server, tool_name)(FakeContext(state), age=10, limit=150, page=page)) for page in (1, 2)]

    assert max(requests) <= 100, "the v1 API rejects limit > 100"
    assert [page["metadata"]["item_count"] for page in pages] == [150, 130]
    assert [page["metadata"].get("next_page") for page in pages] == [2, None]
    assert pages[1]["data"][0]["id"] == "row_150"


def test_fetch_sessions_reports_the_next_page_on_the_legacy_route(state):
    """The v1 session listing names only totals, so the tool computes next_page."""
    from langfuse_mcp.__main__ import fetch_sessions

    state.langfuse_client.api.sessions.list = _serve_v1_pages([{"id": f"s_{number}"} for number in range(60)], [])

    pages = [asyncio.run(fetch_sessions(FakeContext(state), age=10, page=page))["metadata"] for page in (1, 2)]

    assert [page.get("next_page") for page in pages] == [2, None]


@pytest.mark.parametrize("tool_name", ["fetch_traces", "list_dataset_items"])
def test_full_json_string_ends_with_a_note_when_more_rows_exist(state, tool_name):
    """The JSON string has no metadata, so without a note a page looks like the complete list."""
    from langfuse_mcp import __main__ as server

    api = state.langfuse_client.api
    api.trace.list = api.dataset_items.list = _serve_v1_pages([{"id": f"row_{number}"} for number in range(3)], [])
    arguments = {"age": 10} if tool_name == "fetch_traces" else {"dataset_name": "d"}

    def rows(page):
        tool = getattr(server, tool_name)
        return json.loads(asyncio.run(tool(FakeContext(state), **arguments, limit=2, page=page, output_mode="full_json_string")))

    assert [row.get("id") for row in rows(1)] == ["row_0", "row_1", None]
    assert rows(1)[-1]["next_page"] == 2
    assert rows(2) == [{"id": "row_2"}]


def test_fetch_trace_drops_observations_the_server_sent_unasked(state):
    """Langfuse before 3.166 ignores ``fields`` on GET /traces/{id} and sends every observation."""
    from langfuse_mcp.__main__ import fetch_trace

    row = {"id": "trace_1", "name": "t", "observations": [{"id": "obs_1", "input": "large"}]}
    state.langfuse_client.api.trace.get = lambda trace_id, request_options=None: dict(row)

    result = asyncio.run(fetch_trace(FakeContext(state), trace_id="trace_1", include_observations=False))

    assert result["data"]["observations"] == []


def test_metadata_filter_searches_every_page_of_the_legacy_route(state):
    """The v1 routes return unfiltered pages, so matches past the first page must be found and counted as matches."""
    from langfuse_mcp.__main__ import fetch_traces

    rows = [{"id": f"t_{number}", "metadata": {"rare": number in (5, 205, 215, 270)}} for number in range(281)]
    state.langfuse_client.api.trace.list = _serve_v1_pages(rows, [])

    pages = [asyncio.run(fetch_traces(FakeContext(state), age=10, metadata={"rare": True}, limit=2, page=page)) for page in (1, 2)]

    assert [[trace["id"] for trace in page["data"]] for page in pages] == [["t_5", "t_205"], ["t_215", "t_270"]]
    assert [page["metadata"].get("next_page") for page in pages] == [2, None]
    assert pages[1]["metadata"]["total"] == 4, "total must not be the number of unfiltered rows"


def test_metadata_scan_at_its_cap_says_how_to_get_the_matches(state, monkeypatch):
    """A scan that stops early must not look like a complete answer, and its advice must work."""
    from langfuse_mcp import __main__ as server

    monkeypatch.setattr(server, "V2_SCAN_MAX_REQUESTS", 2)
    rows = [{"id": f"t_{number}", "metadata": {"rare": number == 5}} for number in range(281)]
    state.langfuse_client.api.trace.list = _serve_v1_pages(rows, [])

    with pytest.raises(RuntimeError, match="read 200 rows .* found 1 that match .* limit=1 "):
        asyncio.run(server.fetch_traces(FakeContext(state), age=10, metadata={"rare": True}))
    result = asyncio.run(server.fetch_traces(FakeContext(state), age=10, metadata={"rare": True}, limit=1))

    assert [trace["id"] for trace in result["data"]] == ["t_5"]


def test_fetch_traces_metadata_filter_compares_json_types(state):
    """In Python True == 1 and a missing key reads as None, so a filter must look at JSON types and key presence."""
    from langfuse_mcp.__main__ import fetch_traces

    values = {"int": {"v": 1}, "float": {"v": 1.0}, "bool": {"v": True}, "null": {"v": None}, "nested": {"v": {"a": [1]}}, "none": {}}
    rows = [{"id": name, "metadata": metadata} for name, metadata in values.items()]
    state.langfuse_client.api.trace.list = lambda **kwargs: FakePaginatedResponse(data=rows, meta={"totalItems": 6, "totalPages": 1})

    def matches(value):
        result = asyncio.run(fetch_traces(FakeContext(state), age=10, metadata={"v": value}))
        return [trace["id"] for trace in result["data"]]

    assert matches(1) == ["int", "float"]
    assert matches(True) == ["bool"]
    assert matches(None) == ["null"]
    assert matches({"a": [True]}) == []


def test_find_exceptions_returns_envelope(state):
    """find_exceptions should return the standard response envelope."""
    from langfuse_mcp.__main__ import find_exceptions

    ctx = FakeContext(state)
    result = asyncio.run(find_exceptions(ctx, age=60, group_by="file"))
    assert set(result.keys()) == {"data", "metadata"}
    assert isinstance(result["data"], list)
    assert result["metadata"].get("item_count") == len(result["data"])


def _seed_error_observation(
    store, *, obs_id, trace_id="trace_1", type="TOOL", level="ERROR", metadata=None, status_message=None, name="tool_call"
):
    """Seed one realistic observation (no invented events) into a fake store."""
    start = datetime.now(timezone.utc) - timedelta(minutes=1)
    store.observations[obs_id] = FakeObservation(
        id=obs_id,
        type=type,
        name=name,
        status="ERROR" if level == "ERROR" else "SUCCEEDED",
        start_time=start,
        end_time=start,
        trace_id=trace_id,
        metadata=metadata or {},
        level=level,
        status_message=status_message,
    )


def test_error_scan_finds_non_span_error_observation(observation_state):
    """All four tools reach an ERROR observation recorded on a TOOL-type observation."""
    from langfuse_mcp.__main__ import find_exceptions, find_exceptions_in_file, get_error_count

    client = observation_state.langfuse_client
    _seed_error_observation(
        client._store,
        obs_id="obs_tool_err",
        metadata={"code.filepath": "src/ai/tools.py", "code.function": "run_tool", "exception.type": "ValueError"},
    )
    ctx = FakeContext(observation_state)

    grouped = asyncio.run(find_exceptions(ctx, age=60, group_by="file"))
    assert grouped["metadata"]["count_basis"] == "error_level_observations"
    file_groups = [g for g in grouped["data"] if g["group"] == "src/ai/tools.py"]
    assert len(file_groups) == 1
    assert file_groups[0]["count"] == 1
    assert file_groups[0]["observation_id"] == "obs_tool_err"
    assert file_groups[0]["trace_id"] == "trace_1"

    in_file = asyncio.run(find_exceptions_in_file(ctx, filepath="src/ai/tools.py", age=60, output_mode="compact"))
    assert in_file["metadata"]["item_count"] == 1
    record = in_file["data"][0]
    assert record["observation_id"] == "obs_tool_err"
    assert record["exception_type"] == "ValueError"
    assert record["level"] == "ERROR"
    assert record["observation_type"] == "TOOL"
    assert record["event_id"] is None and record["event_name"] is None

    count = asyncio.run(get_error_count(ctx, age=60))
    assert count["data"]["observation_count"] == 1
    assert count["data"]["trace_count"] == 1
    assert count["data"]["exception_count"] == 1
    assert count["metadata"]["count_basis"] == "error_level_observations"


def test_status_message_alone_is_not_an_error(observation_state):
    """A non-empty status_message without level=ERROR is never counted as an error."""
    from langfuse_mcp.__main__ import get_error_count

    client = observation_state.langfuse_client
    _seed_error_observation(
        client._store,
        obs_id="obs_warn_msg",
        level="WARNING",
        status_message="something notable happened",
    )
    ctx = FakeContext(observation_state)

    result = asyncio.run(get_error_count(ctx, age=60))
    assert result["data"]["observation_count"] == 0


def test_absent_metadata_yields_unknown_group_and_null_fields(observation_state):
    """Missing recorded metadata groups as unknown and leaves exception fields null — no invention."""
    from langfuse_mcp.__main__ import find_exceptions

    client = observation_state.langfuse_client
    _seed_error_observation(client._store, obs_id="obs_bare_err", metadata={})
    ctx = FakeContext(observation_state)

    result = asyncio.run(find_exceptions(ctx, age=60, group_by="file"))
    unknown = [g for g in result["data"] if g["group"] == "unknown"]
    assert len(unknown) == 1


def test_metadata_attributes_fallback_and_top_level_precedence(observation_state):
    """Key-presence precedence: top-level selected when present (invalid -> null, no resurrection); attributes only when key absent."""
    from langfuse_mcp.__main__ import _metadata_value

    obs = {"metadata": {"attributes": {"exception.type": "TimeoutError"}}}
    assert _metadata_value(obs, "exception.type") == "TimeoutError"

    obs_precedence = {"metadata": {"exception.type": "ValueError", "attributes": {"exception.type": "TimeoutError"}}}
    assert _metadata_value(obs_precedence, "exception.type") == "ValueError"

    # Cleared top-level value must NOT resurrect the copied attributes value (B5).
    obs_cleared = {"metadata": {"exception.type": None, "attributes": {"exception.type": "TimeoutError"}}}
    assert _metadata_value(obs_cleared, "exception.type") is None

    obs_empty = {"metadata": {"exception.type": "", "attributes": {"exception.type": "TimeoutError"}}}
    assert _metadata_value(obs_empty, "exception.type") is None

    # Absent at both locations -> None.
    assert _metadata_value({"metadata": {}}, "exception.type") is None
    assert _metadata_value({}, "exception.type") is None


@pytest.mark.parametrize("observation_state", ["v2"], indirect=True)
def test_error_scan_cap_raises_no_partial_data(observation_state, monkeypatch):
    """Hitting the request cap raises the scan-limit error instead of returning partial counts."""
    from langfuse_mcp import __main__ as m

    monkeypatch.setattr(m, "ERROR_SCAN_MAX_REQUESTS", 2)

    client = observation_state.langfuse_client

    calls = {"n": 0}

    def endless_cursor(*, cursor=None, limit=None, level=None, fields=None, expand_metadata=None, **kwargs):
        calls["n"] += 1
        return FakePaginatedResponse(data=[], meta={"cursor": f"cursor-{calls['n']}"})

    client.api.observations.get_many = endless_cursor

    with pytest.raises(m.ErrorScanLimitError) as exc_info:
        asyncio.run(
            m._scan_error_observations(
                client, from_start_time=datetime(2023, 1, 1, tzinfo=timezone.utc), to_start_time=datetime(2023, 1, 2, tzinfo=timezone.utc)
            )
        )
    assert "ERR_LANGFUSE_ERROR_SCAN_LIMIT" in str(exc_info.value)
    assert calls["n"] == 2


@pytest.mark.parametrize("observation_state", ["v2"], indirect=True)
def test_error_scan_normalizes_camel_case_rows(observation_state):
    """V2 rows are raw camelCase dicts; the scan dedupes and builds details."""
    from langfuse_mcp import __main__ as m

    client = observation_state.langfuse_client
    alias_row = {
        "id": "obs_alias_1",
        "traceId": "trace_alias_1",
        "type": "TOOL",
        "name": "tool_call",
        "startTime": "2023-01-01T00:00:00Z",
        "level": "ERROR",
        "statusMessage": "boom",
        "metadata": {"attributes": {"exception.message": "boom from attrs"}},
    }
    alias_row_same_id_diff_trace = {
        "id": "obs_alias_1",
        "traceId": "trace_alias_2",
        "type": "TOOL",
        "name": "tool_call",
        "startTime": "2023-01-01T00:00:00Z",
        "level": "ERROR",
        "statusMessage": None,
    }

    def alias_cursor(*, cursor=None, limit=None, level=None, trace_id=None, fields=None, expand_metadata=None, **kwargs):
        rows = [alias_row, alias_row_same_id_diff_trace]
        if trace_id is not None:
            rows = [r for r in rows if r.get("traceId") == trace_id]
        return FakePaginatedResponse(data=rows, meta={"cursor": None})

    client.api.observations.get_many = alias_cursor

    # Dedupe identity is (trace_id, observation_id): same obs id in two traces -> both kept.
    observations = m._scan_error_observations(
        client,
        from_start_time=datetime(2023, 1, 1, tzinfo=timezone.utc),
        to_start_time=datetime(2023, 1, 2, tzinfo=timezone.utc),
    )
    assert len(observations) == 2
    assert {obs["trace_id"] for obs in observations} == {"trace_alias_1", "trace_alias_2"}

    # Detail fields read snake_case after normalization.
    from langfuse_mcp.__main__ import get_exception_details

    ctx = FakeContext(observation_state)
    result = asyncio.run(get_exception_details(ctx, trace_id="trace_alias_1", span_id=None, output_mode="compact"))
    assert result["metadata"]["item_count"] == 1
    record = result["data"][0]
    assert record["trace_id"] == "trace_alias_1"
    assert record["timestamp"] == "2023-01-01T00:00:00Z"
    assert record["status_message"] == "boom"


@pytest.mark.parametrize("observation_state", ["v2"], indirect=True)
def test_error_scan_two_page_cursor_happy_path(observation_state):
    """V2 cursor scan: later-page ERROR found; same (trace_id, observation_id) on page 1 AND page 2 dedupes."""
    from langfuse_mcp import __main__ as m

    client = observation_state.langfuse_client
    _seed_error_observation(client._store, obs_id="obs_page1_dupe", metadata={"code.filepath": "early.py"})
    _seed_error_observation(client._store, obs_id="obs_page2", metadata={"code.filepath": "late.py"})
    dupe_dict = client._store.observations["obs_page1_dupe"].__dict__
    page2_dict = client._store.observations["obs_page2"].__dict__

    requests: list[dict[str, Any]] = []

    def two_page_cursor(*, cursor=None, limit=None, level=None, fields=None, expand_metadata=None, **kwargs):
        requests.append({"cursor": cursor, "level": level, "fields": fields, "expand_metadata": expand_metadata})
        if cursor is None:
            return FakePaginatedResponse(data=[dupe_dict], meta={"cursor": "cursor-2"})
        return FakePaginatedResponse(data=[page2_dict, dupe_dict], meta={"cursor": None})

    client.api.observations.get_many = two_page_cursor

    result = m._scan_error_observations(
        client,
        from_start_time=datetime(2023, 1, 1, tzinfo=timezone.utc),
        to_start_time=datetime(2023, 1, 2, tzinfo=timezone.utc),
    )
    # Cross-page duplicate (page1 dupe re-served on page 2) appears once; distinct page-2 ERROR included.
    assert [obs["id"] for obs in result] == ["obs_page1_dupe", "obs_page2"]
    assert len(requests) == 2
    assert requests[0]["cursor"] is None and requests[1]["cursor"] == "cursor-2"
    assert all(req["level"] == "ERROR" for req in requests)
    assert all(req["fields"] == "core,basic,metadata" for req in requests)
    assert all(
        req["expand_metadata"] == "attributes,code.filepath,code.function,code.lineno,exception.type,exception.message,exception.stacktrace"
        for req in requests
    )


@pytest.mark.parametrize("observation_state", ["v2"], indirect=True)
def test_error_scan_404_falls_back_to_page_route_then_propagates_without_one(observation_state):
    """A 404 on the cursor route switches once to a confirmed page route; without one the original 404 propagates."""
    from langfuse_mcp import __main__ as m

    client = observation_state.langfuse_client

    class EndpointNotFound(Exception):
        status_code = 404

    calls = {"cursor": 0, "page": 0}

    def cursor_404(*, cursor=None, limit=None, level=None, **kwargs):
        calls["cursor"] += 1
        raise EndpointNotFound("not found")

    def page_ok(*, page=None, limit=None, level=None, **kwargs):
        calls["page"] += 1
        return FakePaginatedResponse(data=[], meta={"next_page": None, "total_pages": 1, "total": 0})

    # Case 1: a confirmed page route exists -> fallback happens exactly once, then success via page mode.
    client.api.observations.get_many = cursor_404
    client.api.legacy.observations_v1.get_many = page_ok
    result = m._scan_error_observations(
        client,
        from_start_time=datetime(2023, 1, 1, tzinfo=timezone.utc),
        to_start_time=datetime(2023, 1, 2, tzinfo=timezone.utc),
    )
    assert result == []
    assert calls["cursor"] == 1 and calls["page"] == 1

    # Case 2: remove the page route -> the original 404 propagates with exactly one cursor call.
    del client.api.legacy.observations_v1
    calls["cursor"] = 0
    client.api.observations.get_many = cursor_404
    with pytest.raises(EndpointNotFound):
        asyncio.run(
            m._scan_error_observations(
                client,
                from_start_time=datetime(2023, 1, 1, tzinfo=timezone.utc),
                to_start_time=datetime(2023, 1, 2, tzinfo=timezone.utc),
            )
        )
    assert calls["cursor"] == 1


@pytest.mark.parametrize("observation_state", ["legacy"], indirect=True)
def test_error_scan_page_mode_uses_total_pages_and_level_filter(observation_state):
    """V1 page scan: real total_pages shape drives continuation, level filter is sent and applied."""
    from langfuse_mcp import __main__ as m

    client = observation_state.langfuse_client
    _seed_error_observation(client._store, obs_id="obs_v1_p2")
    obs_dict = client._store.observations["obs_v1_p2"].__dict__

    requests: list[dict[str, Any]] = []

    def two_page_v1(*, page=None, limit=None, level=None, trace_id=None, **kwargs):
        requests.append({"page": page, "level": level})
        if page == 1:
            # v1 MetaResponse carries only integer pagination fields (totalPages + page);
            # no next_page. Continuation MUST come from total_pages.
            return FakePaginatedResponse(data=[], meta={"total_pages": 2, "total": 1})
        return FakePaginatedResponse(data=[obs_dict], meta={"total_pages": 2, "total": 1})

    client.api.legacy.observations_v1.get_many = two_page_v1

    result = m._scan_error_observations(
        client,
        from_start_time=datetime(2023, 1, 1, tzinfo=timezone.utc),
        to_start_time=datetime(2023, 1, 2, tzinfo=timezone.utc),
    )
    assert [obs["id"] for obs in result] == ["obs_v1_p2"]
    assert [req["page"] for req in requests] == [1, 2]
    assert all(req["level"] == "ERROR" for req in requests)


def test_error_scan_preserves_integer_line_number(observation_state):
    """A recorded integer code.lineno passes through as an int — not stringified or dropped."""
    from langfuse_mcp.__main__ import _error_record

    obs = {
        "id": "obs_lineno",
        "trace_id": "trace_1",
        "start_time": "2023-01-01T00:00:00+00:00",
        "level": "ERROR",
        "type": "TOOL",
        "status_message": None,
        "metadata": {"code.function": "run", "code.lineno": 42},
    }
    record = _error_record(obs)
    assert record["line_number"] == 42
    assert isinstance(record["line_number"], int)


def test_find_exceptions_group_by_name_and_observation_type(observation_state):
    """New grouping choices work; existing default (file) unchanged."""
    from langfuse_mcp.__main__ import find_exceptions

    client = observation_state.langfuse_client
    _seed_error_observation(client._store, obs_id="obs_named", name="my_tool", type="TOOL")
    ctx = FakeContext(observation_state)

    by_name = asyncio.run(find_exceptions(ctx, age=60, group_by="name"))
    assert any(g["group"] == "my_tool" for g in by_name["data"])

    by_type = asyncio.run(find_exceptions(ctx, age=60, group_by="observation_type"))
    assert any(g["group"] == "TOOL" for g in by_type["data"])


def test_get_exception_details_scans_by_trace_id(observation_state):
    """get_exception_details uses the shared scan filtered by trace_id; span_id filters by observation id."""
    from langfuse_mcp.__main__ import get_exception_details

    client = observation_state.langfuse_client
    _seed_error_observation(client._store, obs_id="obs_t1_err", trace_id="trace_1")
    _seed_error_observation(client._store, obs_id="obs_t1_err2", trace_id="trace_1")
    ctx = FakeContext(observation_state)

    result = asyncio.run(get_exception_details(ctx, trace_id="trace_1", span_id="obs_t1_err2", output_mode="compact"))
    assert result["metadata"]["item_count"] == 1
    assert result["data"][0]["observation_id"] == "obs_t1_err2"
    assert result["data"][0]["status_message"] is None or isinstance(result["data"][0]["status_message"], str)


def test_get_user_sessions_returns_envelope(state):
    """get_user_sessions should always return an envelope structure."""
    from langfuse_mcp.__main__ import get_user_sessions

    ctx = FakeContext(state)
    result = asyncio.run(get_user_sessions(ctx, user_id="user_1", age=60, include_observations=False, output_mode="compact"))
    assert set(result.keys()) == {"data", "metadata"}
    assert isinstance(result["data"], list)


def test_negative_age_rejected(state):
    """All age parameters should be validated."""
    from langfuse_mcp.__main__ import fetch_traces

    ctx = FakeContext(state)
    with pytest.raises(ValueError):
        asyncio.run(
            fetch_traces(
                ctx,
                age=-5,
                name=None,
                user_id=None,
                session_id=None,
                metadata=None,
                page=1,
                limit=10,
                tags=None,
                include_observations=False,
                output_mode="compact",
            )
        )


def test_truncate_large_strings_case_insensitive():
    """Large field detection should be case-insensitive."""
    from langfuse_mcp.__main__ import MAX_FIELD_LENGTH, truncate_large_strings

    payload = {"Metadata.langfusePrompt": "x" * (MAX_FIELD_LENGTH + 50)}
    truncated, _ = truncate_large_strings(payload)
    value = truncated["Metadata.langfusePrompt"]
    assert isinstance(value, str)
    assert value.endswith("...")
    assert len(value) <= MAX_FIELD_LENGTH + len("...")


def test_parity_nested_strings_use_one_base_limit_and_nonessential_strings_truncate():
    """Nesting does not compound the level limit, while nonessential text remains bounded."""
    from langfuse_mcp.__main__ import truncate_large_strings

    nested, _ = truncate_large_strings([{"custom": {"note": "x" * 150}}], max_length=500, truncation_level=1)
    oversized, _ = truncate_large_strings({"custom": "y" * 600}, max_length=500)
    essential, _ = truncate_large_strings([{"id": "i" * 36, "custom": "z" * 600}], max_length=500, truncation_level=2)

    assert nested[0]["custom"]["note"] == "x" * 150
    assert oversized["custom"].endswith("...") and len(oversized["custom"]) < 600
    assert essential[0]["id"] == "i" * 36
    assert "custom" not in essential[0]


def test_parity_long_essential_text_keeps_base_limit():
    """Long names and status messages stay bounded without shortening normal IDs."""
    from langfuse_mcp.__main__ import MAX_FIELD_LENGTH, truncate_large_strings

    payload = {"id": "x" * 36, "status_message": "E" * 20000, "input": {"messages": [{"name": "N" * 20000, "content": "c"}]}}
    compact, size = truncate_large_strings(payload, truncation_level=0)
    aggressive, _ = truncate_large_strings({"id": "x" * 36}, truncation_level=2)
    oversized, _ = truncate_large_strings({"id": "x" * 600, "status_message": "E" * 600}, truncation_level=2)

    assert compact["id"] == "x" * 36
    assert compact["status_message"] == "E" * MAX_FIELD_LENGTH + "..."
    assert compact["input"]["messages"][0]["name"] == "N" * MAX_FIELD_LENGTH + "..."
    assert aggressive["id"] == "x" * 36
    assert oversized["id"] == "x" * MAX_FIELD_LENGTH + "..."
    assert oversized["status_message"] == "E" * MAX_FIELD_LENGTH + "..."
    assert size < 2000


def test_app_factory_accepts_default_output_mode():
    """app_factory should accept and store the configured default_output_mode."""
    from langfuse_mcp.__main__ import OutputMode, app_factory

    app = app_factory(
        public_key="pk",
        secret_key="sk",
        host="https://cloud.langfuse.com",
        default_output_mode=OutputMode.FULL_JSON_FILE,
    )

    assert app is not None


def test_bind_default_output_mode_noop_for_compact():
    """_bind_default_output_mode returns the original function when default is COMPACT."""
    from langfuse_mcp.__main__ import OutputMode, _bind_default_output_mode, fetch_trace

    result = _bind_default_output_mode(fetch_trace, OutputMode.COMPACT)
    assert result is fetch_trace


def test_bind_default_output_mode_preserves_schema_description():
    """_bind_default_output_mode must preserve the FieldInfo description in the new signature."""
    import inspect

    from langfuse_mcp.__main__ import FieldInfo, OutputMode, _bind_default_output_mode, fetch_trace

    bound = _bind_default_output_mode(fetch_trace, OutputMode.FULL_JSON_FILE)
    sig = inspect.signature(bound)
    new_default = sig.parameters["output_mode"].default

    if FieldInfo is not None and isinstance(new_default, FieldInfo):
        assert new_default.default == "full_json_file"
        assert new_default.description is not None and len(new_default.description) > 0
        orig_sig = inspect.signature(fetch_trace)
        orig_desc = orig_sig.parameters["output_mode"].default.description
        assert new_default.description == orig_desc
    else:
        assert new_default == "full_json_file"


def test_bind_default_output_mode_does_not_mutate_original():
    """_bind_default_output_mode must not mutate the original module-level function."""
    import inspect

    from langfuse_mcp.__main__ import OutputMode, _bind_default_output_mode, fetch_trace

    orig_sig = inspect.signature(fetch_trace)
    orig_default = orig_sig.parameters["output_mode"].default

    _bind_default_output_mode(fetch_trace, OutputMode.FULL_JSON_FILE)

    after_sig = inspect.signature(fetch_trace)
    assert after_sig.parameters["output_mode"].default is orig_default


def test_explicit_compact_stays_compact(state):
    """Explicit output_mode='compact' must remain compact even when default is FULL_JSON_FILE."""
    from langfuse_mcp.__main__ import OutputMode, _bind_default_output_mode, fetch_traces

    bound = _bind_default_output_mode(fetch_traces, OutputMode.FULL_JSON_FILE)
    ctx = FakeContext(state)
    result = asyncio.run(
        bound(
            ctx,
            age=10,
            name=None,
            user_id=None,
            session_id=None,
            metadata=None,
            page=1,
            limit=50,
            tags=None,
            include_observations=False,
            output_mode="compact",
        )
    )
    assert isinstance(result, dict)
    assert "data" in result


def test_omitted_output_mode_uses_configured_default(state):
    """When output_mode is omitted, the bound function should use the configured default."""
    import inspect

    from langfuse_mcp.__main__ import FieldInfo, OutputMode, _bind_default_output_mode, fetch_traces

    bound = _bind_default_output_mode(fetch_traces, OutputMode.FULL_JSON_FILE)
    sig = inspect.signature(bound)
    schema_default = sig.parameters["output_mode"].default

    if FieldInfo is not None and isinstance(schema_default, FieldInfo):
        assert schema_default.default == "full_json_file"
    else:
        assert schema_default == "full_json_file"

    ctx = FakeContext(state)
    result = asyncio.run(
        bound(
            ctx,
            age=10,
            name=None,
            user_id=None,
            session_id=None,
            metadata=None,
            page=1,
            limit=50,
            tags=None,
            include_observations=False,
            output_mode="full_json_file",
        )
    )
    assert isinstance(result, dict)
    assert result["metadata"].get("file_path") is not None


def test_direct_call_without_output_mode_uses_configured_default(state):
    """A direct call that really omits output_mode gets the configured default, not the schema's compact."""
    from langfuse_mcp.__main__ import OutputMode, _bind_default_output_mode, fetch_traces

    bound = _bind_default_output_mode(fetch_traces, OutputMode.FULL_JSON_STRING)

    assert isinstance(asyncio.run(bound(FakeContext(state), age=10)), str)
    assert isinstance(asyncio.run(fetch_traces(FakeContext(state), age=10)), dict)


def test_invalid_output_mode_falls_back_to_compact(state):
    """Invalid output_mode values must fall back to compact, not to the configured default."""
    from langfuse_mcp.__main__ import OutputMode, _ensure_output_mode

    assert _ensure_output_mode("bogus_value") == OutputMode.COMPACT


def test_ensure_output_mode_normalizes_valid_values():
    """_ensure_output_mode should normalize all valid string values."""
    from langfuse_mcp.__main__ import OutputMode, _ensure_output_mode

    assert _ensure_output_mode("compact") == OutputMode.COMPACT
    assert _ensure_output_mode("full_json_string") == OutputMode.FULL_JSON_STRING
    assert _ensure_output_mode("full_json_file") == OutputMode.FULL_JSON_FILE
    assert _ensure_output_mode(OutputMode.COMPACT) == OutputMode.COMPACT


@pytest.mark.parametrize(
    ("field_kwargs", "expected"),
    [({"default": 1}, 1), ({"default": None}, None), ({"default_factory": list}, []), ({}, None)],
)
def test_normalize_field_default_resolves_like_pydantic(field_kwargs, expected):
    """FieldInfo resolves to the value Pydantic would bind; a required Field(...) resolves to None."""
    from pydantic import Field

    from langfuse_mcp.__main__ import _normalize_field_default

    field = Field(**field_kwargs) if field_kwargs else Field(...)
    assert _normalize_field_default(field) == expected
    assert _normalize_field_default("explicit") == "explicit"


@pytest.mark.parametrize("error_count", [0, 3, 55])
def test_error_count_matches_exception_scan_for_the_same_window(observation_state, monkeypatch, error_count):
    """Count every error observation, including groups beyond the top-50 response."""
    import langfuse_mcp.__main__ as server

    fixed_now = datetime(2026, 10, 24, 5, 0, tzinfo=timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(server, "datetime", FrozenDatetime)
    client = observation_state.langfuse_client
    for index in range(error_count):
        _seed_error_observation(
            client._store,
            obs_id=f"count_error_{index}",
            trace_id=f"trace_{index % 2}",
            metadata={"exception.type": f"Error{index}"},
        )
    _seed_error_observation(client._store, obs_id="not_an_error", level="WARNING", status_message="warning only")
    for observation in client._store.observations.values():
        observation.start_time = fixed_now - timedelta(minutes=1)
        observation.end_time = fixed_now - timedelta(minutes=1)
    windows = []
    original_scan = server._scan_error_observations

    def record_scan(client, **kwargs):
        windows.append((kwargs["from_start_time"], kwargs["to_start_time"]))
        return original_scan(client, **kwargs)

    monkeypatch.setattr(server, "_scan_error_observations", record_scan)
    ctx = FakeContext(observation_state)
    grouped = asyncio.run(server.find_exceptions(ctx, age=60, group_by="type"))
    count = asyncio.run(server.get_error_count(ctx, age=60))

    assert windows == [(fixed_now - timedelta(minutes=60), fixed_now)] * 2
    assert count["data"]["exception_count"] == grouped["metadata"]["observation_count"] == error_count
    assert count["data"]["observation_count"] == error_count
    assert count["data"]["trace_count"] == min(error_count, 2)
    assert count["data"]["from_timestamp"] == windows[0][0].isoformat()
    assert count["data"]["to_timestamp"] == fixed_now.isoformat()
    assert count["metadata"]["count_basis"] == grouped["metadata"]["count_basis"] == "error_level_observations"
    if error_count <= 50:
        assert count["data"]["exception_count"] == sum(group["count"] for group in grouped["data"])
    else:
        assert len(grouped["data"]) == 50
        assert count["data"]["exception_count"] > sum(group["count"] for group in grouped["data"])
