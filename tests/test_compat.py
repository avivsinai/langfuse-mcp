"""Unit tests for langfuse_mcp._compat capability helpers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from langfuse_mcp._compat import (
    get_observations_list_method,
    get_score_namespace,
    method_has_param,
)

# ---------- get_score_namespace ----------


def test_get_score_namespace_returns_none_when_missing() -> None:
    """Helper should yield ``None`` when no score namespace is exposed."""
    client = SimpleNamespace(api=SimpleNamespace())
    assert get_score_namespace(client) is None


# ---------- get_observations_list_method ----------


def test_observations_list_falls_back_to_legacy_v1() -> None:
    """List-method helper should jump to ``legacy.observations_v1`` when only cursor v2 is present."""

    def cursor_only(*, cursor: str | None = None, limit: int | None = None) -> dict:
        return {}

    def legacy_page(*, page: int | None = None, limit: int | None = None) -> dict:
        return {}

    api = SimpleNamespace(
        observations=SimpleNamespace(get_many=cursor_only),
        legacy=SimpleNamespace(observations_v1=SimpleNamespace(get_many=legacy_page)),
    )
    client = SimpleNamespace(api=api)
    method, mode = get_observations_list_method(client)  # type: ignore[misc]
    assert method is legacy_page
    assert mode == "page"


def test_observations_list_uses_cursor_when_no_page_route() -> None:
    """List-method helper should fall through to cursor mode when nothing else exists."""

    def cursor_only(*, cursor: str | None = None, limit: int | None = None) -> dict:
        return {}

    api = SimpleNamespace(observations=SimpleNamespace(get_many=cursor_only))
    client = SimpleNamespace(api=api)
    method, mode = get_observations_list_method(client)  # type: ignore[misc]
    assert method is cursor_only
    assert mode == "cursor"


def test_observations_list_returns_none_when_unsupported() -> None:
    """List-method helper should return ``None`` when no observation route is found."""
    client = SimpleNamespace(api=SimpleNamespace())
    assert get_observations_list_method(client) is None


def test_method_has_param_tri_state_returns_none_on_failure() -> None:
    """``method_has_param`` must return ``None`` (not ``False``) when introspection fails."""

    class _Unsignable:
        @property
        def __signature__(self) -> Any:
            raise ValueError("unresolvable")

        def __call__(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
            return None

    assert method_has_param(_Unsignable(), "request") is None


def test_method_has_param_returns_true_for_present_param() -> None:
    """Sanity check that ``method_has_param`` still returns explicit ``True`` for present params."""

    def has_request(*, request: Any) -> None:
        return None

    assert method_has_param(has_request, "request") is True


def test_method_has_param_returns_false_for_absent_param() -> None:
    """Sanity check that ``method_has_param`` returns explicit ``False`` for absent params."""

    def no_request(*, name: str) -> None:
        return None

    assert method_has_param(no_request, "request") is False


def test_observations_list_skips_legacy_v1_when_page_param_absent() -> None:
    """A legacy ``observations_v1.get_many`` lacking a ``page`` param must not be selected."""

    def cursor_only_obs(*, cursor: str | None = None, limit: int | None = None) -> dict:
        return {}

    def cursor_only_legacy(*, cursor: str | None = None, limit: int | None = None) -> dict:
        return {}

    api = SimpleNamespace(
        observations=SimpleNamespace(get_many=cursor_only_obs),
        legacy=SimpleNamespace(observations_v1=SimpleNamespace(get_many=cursor_only_legacy)),
    )
    client = SimpleNamespace(api=api)
    # legacy doesn't expose `page`, so the helper must fall through to cursor mode
    # rather than blindly trusting the legacy namespace's existence.
    method, mode = get_observations_list_method(client)  # type: ignore[misc]
    assert mode == "cursor"
    assert method is cursor_only_obs


# ---------- _extract_items_from_response (response.data + meta) ----------


def test_extract_items_preserves_meta_on_data_branch() -> None:
    """Response with ``.data`` + ``.meta`` should expose pagination, not collapse to ``{}``."""
    from langfuse_mcp.__main__ import _extract_items_from_response

    class CursorMeta:
        def __init__(self) -> None:
            self.cursor = "abc123"

    class CursorResponse:
        def __init__(self) -> None:
            self.data = ["a", "b"]
            self.meta = CursorMeta()

    items, pagination = _extract_items_from_response(CursorResponse())
    assert items == ["a", "b"]
    assert pagination.get("cursor") == "abc123"
