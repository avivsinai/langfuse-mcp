"""Capability-based compatibility helpers for Langfuse SDK v3 and v4.

The Langfuse Python SDK reorganized several namespaces between v3.x and v4.x:

- ``langfuse.api.resources.<x>.types.<y>`` was flattened to ``langfuse.api.<x>.types.<y>``.
- ``client.api.score_v_2`` was renamed to ``client.api.scores`` (with method
  ``get`` -> ``get_many``).
- ``client.api.observations.get(observation_id=...)`` was removed; the v1
  legacy route at ``client.api.legacy.observations_v1`` remains page-based.
- Several ``api.<resource>.create*`` and ``update*`` methods now take direct
  kwargs instead of a Pydantic ``request=...`` model.
- Langfuse Cloud removes ``GET /traces``, ``/traces/{id}``, ``/sessions`` and the v1
  ``/observations`` routes on 2026-11-16; trace, session and observation reads go
  through Observations API v2 (``get_observations_v2_method``) instead.

This module exposes small, capability-based helpers — branching is done on
*what the client actually exposes* rather than on a sniffed version string,
which avoids the rot of version-coupled flags.
"""

from __future__ import annotations

import atexit
import importlib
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


def resolve_request_model(category: str, module: str, name: str) -> Any:
    """Import a request-model class from either v4 or v3 paths.

    v4 path:  ``langfuse.api.<category>.types.<module>.<name>``
    v3 path:  ``langfuse.api.resources.<category>.types.<module>.<name>``

    Used only by the v3 ``request=<model>`` branch of the API; v4 callers pass
    direct kwargs and never need to materialize the model. When neither path
    exists (test stubs that mock ``langfuse`` as an empty module, partial SDK
    installs) the function falls back to ``dict`` so callers can still
    construct a request payload via ``Model(**kwargs)``. Only
    ``ModuleNotFoundError`` from absent candidate paths is swallowed —
    ``ImportError`` raised from inside an existing langfuse module (broken
    install, transitive dep failure) is allowed to propagate so genuine
    SDK breakage is not masked.
    """
    candidates = (
        f"langfuse.api.{category}.types.{module}",
        f"langfuse.api.resources.{category}.types.{module}",
    )
    for path in candidates:
        try:
            mod = importlib.import_module(path)
        except ModuleNotFoundError as exc:
            # Only swallow the specific case where this candidate path doesn't
            # exist. ImportError (and other ModuleNotFoundError instances that
            # name a *different* missing module) signal a real SDK problem.
            if exc.name and (exc.name == path or path.startswith(f"{exc.name}.")):
                continue
            raise
        if hasattr(mod, name):
            return getattr(mod, name)
    return dict


def get_score_namespace(client: Any) -> Any | None:
    """Return the score-resource namespace, preferring the v4 ``scores`` name.

    v4: ``client.api.scores`` (methods: ``get_many``, ``get_by_id``).
    v3: ``client.api.score_v_2`` (methods: ``get``, ``get_by_id``).
    Returns ``None`` if neither is present.
    """
    api = getattr(client, "api", None)
    if api is None:
        return None
    return getattr(api, "scores", None) or getattr(api, "score_v_2", None)


def _is_scores_v3_get_many(method: Any) -> bool:
    """Return True when ``method`` is SDK 5's ``api.scores.get_many``, which calls Scores API v3.

    SDK 5 removed the v2 score reads and moved Scores API v3 from ``scores_v3.get_many_v3``
    to ``scores.get_many``. The two ``get_many`` shapes differ by pagination: v2 is
    page-based (``page``), v3 is cursor-based (``cursor``).
    """
    return callable(method) and method_has_param(method, "cursor") is True and method_has_param(method, "page") is False


def get_score_list_method(scores_namespace: Any) -> Any | None:
    """Return the v2 (page-based) list-many callable on a score namespace.

    v4 exposes ``get_many``; v3 exposes ``get`` (singular). SDK 5's ``get_many`` reads
    Scores API v3 instead and is not returned here. Returns ``None`` when no v2 list
    method is present, so callers can degrade gracefully.
    """
    method = getattr(scores_namespace, "get_many", None)
    if method is not None and _is_scores_v3_get_many(method):
        return None
    return method or getattr(scores_namespace, "get", None)


def _metrics_routes(client: Any) -> tuple[Callable[..., Any] | None, Callable[..., Any] | None]:
    """Return v2 and legacy metrics callables exposed by the SDK.

    SDK 3 exposes v2 at ``api.metrics_v_2.metrics`` and legacy at
    ``api.metrics.metrics``. Supported SDK 4.13.1+ and SDK 5 expose v2 at
    ``api.metrics.metrics``. SDK 4 additionally exposes legacy at
    ``api.legacy.metrics_v1.metrics``; SDK 5 removes that namespace, so its
    presence must not be required to recognize the v2 route.
    """
    api = getattr(client, "api", None)
    if api is None:
        return None, None

    v2_namespace = getattr(api, "metrics_v_2", None)
    if v2_namespace is not None and hasattr(v2_namespace, "metrics"):
        # SDK 3 layout: v2 is metrics_v_2, legacy is the plain metrics namespace.
        legacy_namespace = getattr(api, "metrics", None)
        legacy = legacy_namespace.metrics if legacy_namespace is not None and hasattr(legacy_namespace, "metrics") else None
        return v2_namespace.metrics, legacy

    v2_namespace = getattr(api, "metrics", None)
    v2 = getattr(v2_namespace, "metrics", None)
    legacy_api = getattr(api, "legacy", None)
    metrics_v1_namespace = getattr(legacy_api, "metrics_v1", None)
    legacy = getattr(metrics_v1_namespace, "metrics", None)
    return v2 if callable(v2) else None, legacy if callable(legacy) else None


def get_metrics_method(client: Any) -> tuple[Callable[..., Any], Literal["v2", "legacy"]] | None:
    """Return ``(callable, mode)`` for the metrics query endpoint, or ``None``.

    Prefers v2 over legacy; see ``_metrics_routes`` for how each is located across SDK 3
    and SDK 4/5. Both accept ``query=<json string>``.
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
    because that one returns v2 whenever a v2 route exists (true on both SDK 3 and SDK 4),
    which is exactly when the runtime 404 fallback is needed. Never returns the same
    callable as the v2 route: on SDK 4 this is ``legacy.metrics_v1.metrics``, not the
    ``api.metrics.metrics`` that ``get_metrics_method`` already tried.
    """
    return _metrics_routes(client)[1]


def get_observations_single_fetcher(client: Any) -> Callable[[str], Any] | None:
    """Return a callable ``f(observation_id) -> observation`` or ``None``.

    Precedence:
    1. ``client.api.observations.get(observation_id=...)`` (v3)
    2. ``client.api.legacy.observations_v1.get(observation_id)`` (v4 legacy
       route — page-based, self-host safe)
    3. ``client.fetch_observation(observation_id)`` (legacy v2 top-level)
    """
    api = getattr(client, "api", None)
    if api is not None:
        observations = getattr(api, "observations", None)
        if observations is not None and hasattr(observations, "get"):
            return lambda obs_id: observations.get(observation_id=obs_id)

        legacy = getattr(api, "legacy", None)
        legacy_v1 = getattr(legacy, "observations_v1", None) if legacy is not None else None
        if legacy_v1 is not None and hasattr(legacy_v1, "get"):
            return lambda obs_id: legacy_v1.get(obs_id)

    if hasattr(client, "fetch_observation"):

        def _via_top_level(obs_id: str) -> Any:
            response = client.fetch_observation(obs_id)
            return getattr(response, "data", response)

        return _via_top_level

    return None


def get_observations_list_method(client: Any) -> tuple[Any, ObservationListMode] | None:
    """Return (callable, mode) for listing observations.

    Mode is one of:
    - ``"page"``: callable accepts ``page=`` + ``limit=`` (v3 / v4 legacy_v1)
    - ``"cursor"``: callable accepts ``cursor=`` + ``limit=`` (v4 observations_v2)

    Precedence prefers page-capable routes so the MCP tool's ``page`` input
    keeps its current semantics:
    1. ``client.api.observations.get_many`` if it has a ``page`` param (v3)
    2. ``client.api.legacy.observations_v1.get_many`` if it has a ``page`` param (v4 legacy)
    3. ``client.api.observations.get_many`` cursor mode (v4 observations_v2)

    Each candidate is verified by signature inspection — namespace presence
    alone is not sufficient evidence of a page-capable contract.
    """
    api = getattr(client, "api", None)
    if api is None:
        return None

    observations = getattr(api, "observations", None)
    if observations is not None:
        get_many = getattr(observations, "get_many", None)
        if get_many is not None and method_has_param(get_many, "page") is True:
            return get_many, "page"

    legacy = getattr(api, "legacy", None)
    legacy_v1 = getattr(legacy, "observations_v1", None) if legacy is not None else None
    if legacy_v1 is not None:
        legacy_get_many = getattr(legacy_v1, "get_many", None)
        if legacy_get_many is not None and method_has_param(legacy_get_many, "page") is True:
            return legacy_get_many, "page"

    if observations is not None:
        get_many = getattr(observations, "get_many", None)
        if get_many is not None and method_has_param(get_many, "cursor") is True:
            return get_many, "cursor"

    return None


def get_observations_v2_method(client: Any) -> Callable[..., Any] | None:
    """Return the Observations API v2 list callable, or ``None``.

    ``GET /api/public/v2/observations`` replaces the trace, session and v1 observation
    reads that Langfuse Cloud removes on 2026-11-16. It is exposed as:

    - v4: ``client.api.observations.get_many``
    - v3 (3.11.2+): ``client.api.observations_v_2.get_many``

    A callable is returned only when its signature shows both ``cursor`` and ``filter``:
    trace, session and by-id lookups need the structured ``filter``. Presence says nothing
    about the server; a self-hosted Langfuse v3 answers 404/405, which callers handle.
    """
    api = getattr(client, "api", None)
    if api is None:
        return None
    for namespace_name in ("observations", "observations_v_2"):
        namespace = getattr(api, namespace_name, None)
        method = getattr(namespace, "get_many", None) if namespace is not None else None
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


def call_with_request_or_kwargs(
    method: Callable[..., Any],
    build_v3_request: Callable[[], Any],
    /,
    *,
    path_kwargs: dict[str, Any] | None = None,
    **body_kwargs: Any,
) -> Any:
    """Dispatch a write call across v3 (request=Pydantic) and v4 (direct kwargs).

    v3 SDK call shape: ``method(**path_kwargs, request=<request_model>)``
    v4 SDK call shape: ``method(**path_kwargs, **body_kwargs)``

    ``path_kwargs`` carries identifiers that appear in BOTH call shapes
    (``queue_id``, ``item_id``, ...). They are passed by keyword in both paths
    so the dispatcher does not depend on positional binding through
    ``functools.partial``, which mishandles keyword-only path params on
    hypothetical SDK shapes.

    ``body_kwargs`` are the v4 direct-kwargs payload; the v3 path receives them
    via ``build_v3_request()`` instead.

    Dispatch is decided by inspecting the method signature for a ``request``
    parameter. ``method_has_param`` is tri-state — when signature inspection
    fails the dispatcher raises rather than silently choosing the v4 branch.
    """
    has_request = method_has_param(method, "request")
    path_kwargs = path_kwargs or {}
    if has_request is True:
        return method(**path_kwargs, request=build_v3_request())
    if has_request is False:
        return method(**path_kwargs, **body_kwargs)
    raise RuntimeError(
        f"Cannot determine call shape for {getattr(method, '__qualname__', method)!r}: "
        f"signature inspection failed and dispatch requires a definite "
        f"v3 (request=PydanticModel) vs v4 (direct kwargs) decision."
    )


def method_has_param(method: Callable[..., Any], name: str) -> bool | None:
    """Return tri-state presence of parameter ``name`` on ``method``.

    Returns:
        - ``True`` — signature was inspected and ``name`` is a parameter
        - ``False`` — signature was inspected and ``name`` is not a parameter
        - ``None`` — signature could not be inspected (C extension, exotic
          callable wrapper). Callers must treat this as *unknown*; conflating
          it with ``False`` is the bug that hides v4-on-v3 dispatch errors.
    """
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return None
    return name in params
