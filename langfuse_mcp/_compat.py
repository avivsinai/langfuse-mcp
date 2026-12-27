"""Capability-based compatibility helpers for Langfuse SDK 4 and 5.

- SDK 4 still has clients for the legacy routes (``client.api.legacy``, ``api.trace.get``/``list``,
  ``api.sessions``, ...). SDK 5 removed them.
- Langfuse Cloud removes ``GET /traces``, ``/traces/{id}``, ``/sessions`` and the v1
  ``/observations`` routes on 2026-11-16; trace, session and observation reads go
  through Observations API v2 (``get_observations_v2_method``) instead. The legacy routes
  stay as the fallback for self-hosted servers without v2.

This module exposes small, capability-based helpers — branching is done on
*what the client actually exposes* rather than on a sniffed version string,
which avoids the rot of version-coupled flags.
"""

from __future__ import annotations

import atexit
import inspect
from collections.abc import Callable
from typing import Any, Literal

ObservationListMode = Literal["page", "cursor"]


def forget_sdk_client(public_key: str) -> None:
    """Make the next ``Langfuse(public_key=...)`` use its own secret key.

    The SDK keeps one set of API clients per public key for the whole process and returns it
    whatever secret key the caller passes. Without this, a wrong secret reads the project with
    the right secret that somebody else sent before. Existing clients keep their own set.
    """
    from langfuse._client.resource_manager import LangfuseResourceManager

    LangfuseResourceManager._instances.pop(public_key, None)


def close_sdk_client(client: Any) -> None:
    """Stop everything ``client`` runs in the background; its HTTP client stays open for a call still in progress.

    The SDK's ``shutdown`` leaves the thread that refreshes the prompt cache running. The refresh manager
    has its own ``shutdown``, but that waits for a refresh in progress, and the caller holds a lock that
    every HTTP caller needs. So the thread is only told to end after its current refresh.
    """
    client.flush()
    client.shutdown()
    refresh = client._resources.prompt_cache._task_manager
    atexit.unregister(refresh.shutdown)
    for consumer in refresh._consumers:
        consumer.pause()
        refresh._queue.put(lambda: None)  # wakes an idle thread, which then sees the pause


def get_score_namespace(client: Any) -> Any | None:
    """Return the ``client.api.scores`` namespace, or ``None`` when absent."""
    return getattr(getattr(client, "api", None), "scores", None)


def _is_scores_v3_get_many(method: Any) -> bool:
    """Return True when ``method`` is SDK 5's ``api.scores.get_many``, which calls Scores API v3.

    SDK 5 removed the v2 score reads and moved Scores API v3 from ``scores_v3.get_many_v3``
    to ``scores.get_many``. The two ``get_many`` shapes differ by pagination: v2 is
    page-based (``page``), v3 is cursor-based (``cursor``).
    """
    return callable(method) and method_has_param(method, "cursor") is True and method_has_param(method, "page") is False


def get_score_list_method(scores_namespace: Any) -> Any | None:
    """Return the v2 (page-based) list-many callable on a score namespace.

    SDK 5's ``get_many`` reads Scores API v3 instead and is not returned here. Returns
    ``None`` when no v2 list method is present, so callers can degrade gracefully.
    """
    method = getattr(scores_namespace, "get_many", None)
    if method is not None and _is_scores_v3_get_many(method):
        return None
    return method


def _metrics_routes(client: Any) -> tuple[Callable[..., Any] | None, Callable[..., Any] | None]:
    """Return v2 and legacy metrics callables exposed by the SDK.

    SDK 4 and SDK 5 expose v2 at ``api.metrics.metrics``. SDK 4 additionally exposes legacy
    at ``api.legacy.metrics_v1.metrics``; SDK 5 removes that namespace, so its presence must
    not be required to recognize the v2 route.
    """
    return get_sdk_method(client, "metrics.metrics"), get_sdk_method(client, "legacy.metrics_v1.metrics")


def get_metrics_method(client: Any) -> tuple[Callable[..., Any], Literal["v2", "legacy"]] | None:
    """Return ``(callable, mode)`` for the metrics query endpoint, or ``None``.

    Prefers v2 over legacy; see ``_metrics_routes`` for how each is located. Both accept
    ``query=<json string>``.
    """
    v2, legacy = _metrics_routes(client)
    if v2 is not None:
        return v2, "v2"
    if legacy is not None:
        return legacy, "legacy"
    return None


def get_legacy_metrics_method(client: Any) -> Callable[..., Any] | None:
    """Return the legacy metrics callable (``GET /api/public/metrics``), or ``None``.

    Used as the v2-404 fallback: the legacy route accepts the same query envelope and
    supports the same ``observations`` / ``scores-numeric`` / ``scores-categorical`` views
    (plus ``traces``, which the caller does not pass). Distinct from ``get_metrics_method``
    because that one returns v2 whenever a v2 route exists, which is exactly when the
    runtime 404 fallback is needed.
    """
    return _metrics_routes(client)[1]


def get_observations_list_method(client: Any) -> tuple[Any, ObservationListMode] | None:
    """Return (callable, mode) for listing observations.

    Mode is one of:
    - ``"page"``: ``client.api.legacy.observations_v1.get_many`` (SDK 4), which accepts
      ``page=`` + ``limit=``. Preferred, so the MCP tool's ``page`` input keeps its semantics.
    - ``"cursor"``: ``client.api.observations.get_many`` (Observations API v2), which accepts
      ``cursor=`` + ``limit=``.

    Each candidate is verified by signature inspection — namespace presence
    alone is not sufficient evidence of a page-capable contract.
    """
    legacy_get_many = get_sdk_method(client, "legacy.observations_v1.get_many")
    if legacy_get_many is not None and method_has_param(legacy_get_many, "page") is True:
        return legacy_get_many, "page"

    get_many = get_sdk_method(client, "observations.get_many")
    if get_many is not None and method_has_param(get_many, "cursor") is True:
        return get_many, "cursor"

    return None


def get_observations_v2_method(client: Any) -> Callable[..., Any] | None:
    """Return the Observations API v2 list callable (``client.api.observations.get_many``), or ``None``.

    ``GET /api/public/v2/observations`` replaces the trace, session and v1 observation
    reads that Langfuse Cloud removes on 2026-11-16.

    The callable is returned only when its signature shows both ``cursor`` and ``filter``:
    trace, session and by-id lookups need the structured ``filter``. Presence says nothing
    about the server; a self-hosted Langfuse v3 answers 404 or 501, which callers handle.
    """
    method = get_sdk_method(client, "observations.get_many")
    if method is not None and method_has_param(method, "cursor") is True and method_has_param(method, "filter") is True:
        return method
    return None


def get_scores_v3_method(client: Any) -> Callable[..., Any] | None:
    """Return the Scores API v3 list callable, or ``None``.

    - SDK 4.8.1+: ``client.api.scores_v3.get_many_v3``.
    - SDK 5: ``client.api.scores.get_many`` (cursor-based; ``scores_v3`` was removed).
    """
    api = getattr(client, "api", None)
    if api is None:
        return None
    scores_v3 = getattr(api, "scores_v3", None)
    method = getattr(scores_v3, "get_many_v3", None) if scores_v3 is not None else None
    if method is not None:
        return method
    scores = getattr(api, "scores", None)
    method = getattr(scores, "get_many", None) if scores is not None else None
    return method if method is not None and _is_scores_v3_get_many(method) else None


def get_sdk_method(client: Any, path: str) -> Callable[..., Any] | None:
    """Return the callable at dotted ``path`` under ``client.api``, or ``None`` when absent.

    SDK 5 deleted the legacy resources outright (``api.legacy``, ``api.trace.get``/``list``,
    ``api.sessions``, ``api.dataset_run_items``, ``api.datasets.get_runs``/``get_run``/
    ``delete_run``). Callers treat ``None`` like a 404/405 from a removed route.
    """
    node: Any = getattr(client, "api", None)
    for part in path.split("."):
        if node is None:
            return None
        node = getattr(node, part, None)
    return node if callable(node) else None


def get_experiments_methods(client: Any) -> tuple[Callable[..., Any], Callable[..., Any]] | None:
    """Return the experiment and experiment-item list methods when both are exposed."""
    api = getattr(client, "api", None)
    experiments = getattr(api, "experiments", None) if api is not None else None
    list_runs = getattr(experiments, "list", None)
    list_items = getattr(experiments, "list_items", None)
    if callable(list_runs) and callable(list_items):
        return list_runs, list_items
    return None


def method_has_param(method: Callable[..., Any], name: str) -> bool | None:
    """Return tri-state presence of parameter ``name`` on ``method``.

    Returns:
        - ``True`` — signature was inspected and ``name`` is a parameter
        - ``False`` — signature was inspected and ``name`` is not a parameter
        - ``None`` — signature could not be inspected (C extension, exotic
          callable wrapper). Callers must treat this as *unknown*, not as
          ``False``.
    """
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return None
    return name in params
