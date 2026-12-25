"""Unit tests for prompt management tools."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from tests.fakes import FakeContext, FakeLangfuseV4


@pytest.fixture()
def state(tmp_path):
    """Return an MCPState instance using the fake client."""
    from langfuse_mcp.__main__ import MCPState

    return MCPState(langfuse_client=FakeLangfuseV4(), dump_dir=str(tmp_path))


def test_create_text_prompt(state):
    """create_text_prompt should create a text prompt version."""
    from langfuse_mcp.__main__ import create_text_prompt

    ctx = FakeContext(state)
    result = asyncio.run(
        create_text_prompt(
            ctx,
            name="greeting",
            prompt="Hello {{name}}",
            labels=["production"],
            config={"model": "gpt-4"},
            tags=["v1"],
        )
    )
    data = result["data"]
    assert data["name"] == "greeting"
    assert data["type"] == "text"
    assert data["prompt"] == "Hello {{name}}"
    assert data["labels"] == ["production"]
    assert data["config"]["model"] == "gpt-4"
    assert state.langfuse_client.last_create_kwargs["type"] == "text"


def test_create_chat_prompt(state):
    """create_chat_prompt should create a chat prompt version."""
    from langfuse_mcp.__main__ import create_chat_prompt

    ctx = FakeContext(state)
    messages = [
        {"role": "system", "content": "You are helpful"},
        {"role": "user", "content": "Hi"},
    ]
    result = asyncio.run(
        create_chat_prompt(
            ctx,
            name="chatty",
            prompt=messages,
            labels=["staging"],
        )
    )
    data = result["data"]
    assert data["name"] == "chatty"
    assert data["type"] == "chat"
    assert data["prompt"] == messages
    assert data["labels"] == ["staging"]
    assert state.langfuse_client.last_create_kwargs["type"] == "chat"


def test_update_prompt_labels(state):
    """update_prompt_labels should add labels for a prompt version."""
    from langfuse_mcp.__main__ import create_text_prompt, update_prompt_labels

    ctx = FakeContext(state)
    asyncio.run(create_text_prompt(ctx, name="greeting", prompt="Hello", labels=["staging"]))

    result = asyncio.run(update_prompt_labels(ctx, name="greeting", version=1, labels=["production"]))
    data = result["data"]
    assert data["name"] == "greeting"
    assert data["version"] == 1
    assert data["labels"] == ["production", "staging"]
    assert state.langfuse_client.last_update_kwargs["new_labels"] == ["production"]


def test_list_prompts_called_directly_never_leaks_fieldinfo(state):
    """A direct coroutine call (no MCP/Pydantic in between) must not forward FieldInfo objects.

    ``list_prompts`` declares ``name``/``label``/``tag`` as ``Field(None, ...)``. A caller that
    awaits the coroutine directly -- exactly what an embedder or a test does -- skips Pydantic's
    argument resolution, so an omitted parameter binds to the literal ``FieldInfo`` object via
    Python's own default-argument mechanism. ``FieldInfo`` is truthy, so the unguarded
    ``if name: api_kwargs["name"] = name`` pattern used to forward it straight to the SDK as a
    real filter value. This must fail on unfixed code (the FieldInfo objects show up as filter
    values in ``last_list_kwargs``) and pass once the call boundary normalizes Field defaults.

    """
    from langfuse_mcp.__main__ import list_prompts

    ctx = FakeContext(state)
    asyncio.run(list_prompts(ctx))

    sent_kwargs = state.langfuse_client.api.prompts.last_list_kwargs
    assert sent_kwargs == {"page": 1, "limit": 50}
    for value in sent_kwargs.values():
        assert type(value).__name__ != "FieldInfo"


def test_list_prompts_returns_update_time_and_config_from_sdk_response(state, monkeypatch):
    """SDK models name these fields ``last_updated_at`` and ``last_config``."""
    from langfuse_mcp.__main__ import list_prompts

    prompt = SimpleNamespace(
        name="greeting",
        type="text",
        versions=[1, 2],
        labels=["production"],
        tags=[],
        last_updated_at=datetime(2026, 12, 1, 10, tzinfo=timezone.utc),
        last_config={"temperature": 0.2},
    )
    monkeypatch.setattr(state.langfuse_client.api.prompts, "list", lambda **_: SimpleNamespace(data=[prompt], meta=None))

    listed = asyncio.run(list_prompts(FakeContext(state)))["data"][0]

    assert listed["lastUpdatedAt"] == "2026-12-01T10:00:00+00:00"
    assert listed["lastConfig"] == {"temperature": 0.2}


def test_list_prompts_keeps_an_empty_config(state, monkeypatch):
    """An empty config is not a missing one, and no older field replaces it."""
    from langfuse_mcp.__main__ import list_prompts

    prompt = SimpleNamespace(name="greeting", type="text", last_config={}, config={"temperature": 1})
    monkeypatch.setattr(state.langfuse_client.api.prompts, "list", lambda **_: SimpleNamespace(data=[prompt], meta=None))

    listed = asyncio.run(list_prompts(FakeContext(state)))["data"][0]

    assert listed["lastConfig"] == {}
