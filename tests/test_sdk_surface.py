"""The compat layer resolves every route it needs on the installed Langfuse SDK.

Runs against the real ``langfuse`` wheel with no network (the client is never asked to send).
CI installs the newest SDK the pin allows on each Python version and the floor on one row,
so this catches an SDK release that moves or deletes a method the server still uses.

Each probe runs in a subprocess: ``tests/conftest.py`` replaces ``langfuse`` and friends with
stubs, and importing the real SDK into this process would leak real modules into later tests.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

_PROBE = textwrap.dedent(
    """
    import importlib.metadata
    import json

    from langfuse import Langfuse

    from langfuse_mcp import _compat

    client = Langfuse(
        public_key="pk-lf-surface-test",
        secret_key="sk-lf-surface-test",
        host="http://127.0.0.1:9",
        tracing_enabled=False,
    )
    paths = [
        "observations.get_many",
        "metrics.metrics",
        "experiments.list",
        "trace.delete_multiple",
        "datasets.list",
        "prompts.list",
        "trace.list",
        "trace.get",
        "sessions.list",
        "datasets.get_runs",
        "dataset_run_items.create",
    ]
    namespace = _compat.get_score_namespace(client)
    v3 = _compat.get_scores_v3_method(client)
    print(json.dumps({
        "version": importlib.metadata.version("langfuse"),
        "paths": {path: _compat.get_sdk_method(client, path) is not None for path in paths},
        "scores_v3": v3 is not None,
        "scores_v3_is_scores_get_many": v3 is not None and v3 == getattr(namespace, "get_many", None),
        "v2_score_list": namespace is not None and _compat.get_score_list_method(namespace) is not None,
    }))
    """
)


# ``client_of`` resolves the client of one HTTP caller through a cache that evicts all the time.
_CALLERS = textwrap.dedent(
    """
    import base64
    import json
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from langfuse_mcp import __main__ as server

    state = server.MCPState(
        langfuse_client=None,
        host="http://127.0.0.1:9",
        project_clients=server._BoundedClientCache(maxsize=2),
    )

    def client_of(public_key, secret_key):
        header = "Basic " + base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        request = SimpleNamespace(headers={"authorization": header})
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=state, request=request))
        return server._resolve_client(state, ctx)
    """
)


def _probe(source: str = _PROBE) -> dict:
    result = subprocess.run(
        [sys.executable, "-c", source],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def _major(probe: dict) -> int:
    return int(probe["version"].split(".", 1)[0])


def test_current_routes_resolve():
    """The v2 observations, v3 scores, v2 metrics, experiments and trace-delete clients exist."""
    probe = _probe()

    assert _major(probe) >= 4, probe["version"]
    assert probe["scores_v3"]
    for path in ("observations.get_many", "metrics.metrics", "experiments.list", "trace.delete_multiple", "datasets.list", "prompts.list"):
        assert probe["paths"][path], path


def test_v2_score_reader_only_on_sdk4():
    """SDK 4 keeps the page-based v2 reader; SDK 5's ``get_many`` is v3 and must not be used as v2."""
    probe = _probe()

    if _major(probe) >= 5:
        assert not probe["v2_score_list"]
        assert probe["scores_v3_is_scores_get_many"]
    else:
        assert probe["v2_score_list"]
        assert not probe["scores_v3_is_scores_get_many"]


def test_removed_routes_are_absent_on_sdk5():
    """SDK 5 deletes the legacy clients, and ``get_sdk_method`` reports each as missing."""
    probe = _probe()

    removed = ("trace.list", "trace.get", "sessions.list", "datasets.get_runs", "dataset_run_items.create")
    if _major(probe) >= 5:
        assert not any(probe["paths"][path] for path in removed)
    else:
        assert all(probe["paths"][path] for path in removed)


def test_parallel_callers_get_a_client_with_their_own_credentials():
    """Callers on 16 threads never get a client that holds the keys of another caller."""
    source = """
def held_keys(caller):
    resources = client_of(*caller)._resources
    return resources.public_key, resources.secret_key

callers = [(f"pk-{n % 3}", f"sk-{n % 7}") for n in range(42)]
with ThreadPoolExecutor(16) as pool:
    held = list(pool.map(held_keys, callers))
print(json.dumps({"foreign": [pair for pair in zip(callers, held) if pair[0] != pair[1]]}))
"""
    foreign = _probe(_CALLERS + source)["foreign"]

    assert foreign == [], "callers got a client with the keys of somebody else"


def test_evicted_clients_leave_no_thread_behind():
    """Threads grow with the clients in the cache, not with every client the server has ever created."""
    source = """
def threads_after(clients):
    created = [client_of(f"pk-{n}", "sk") for n in range(clients)]
    for evicted in created[:-2]:
        for thread in evicted._resources.prompt_cache._task_manager._consumers:
            thread.join(1)
    return threading.active_count()

print(json.dumps({"full_cache": threads_after(2), "after_evictions": threads_after(5)}))
"""
    threads = _probe(_CALLERS + source)

    assert threads["after_evictions"] == threads["full_cache"], "evicted clients left threads behind"


def test_eviction_does_not_wait_for_a_prompt_refresh():
    """Eviction runs under the lock that every HTTP caller takes, so a slow refresh must not hold it."""
    source = """
refreshing, upstream_answers = threading.Event(), threading.Event()

def slow_refresh():
    refreshing.set()
    upstream_answers.wait()

client_of("pk-0", "sk")._resources.prompt_cache.add_refresh_prompt_task("prompt", slow_refresh)
refreshing.wait()
client_of("pk-1", "sk")
new_caller = threading.Thread(target=client_of, args=("pk-2", "sk"))
new_caller.start()
new_caller.join(2)
waited = new_caller.is_alive()
upstream_answers.set()
new_caller.join()
print(json.dumps({"waited": waited}))
"""
    assert not _probe(_CALLERS + source)["waited"], "a new caller waited for the prompt refresh of an evicted client"
