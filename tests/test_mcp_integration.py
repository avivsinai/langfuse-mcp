"""Integration tests for langfuse-mcp package using MCP client."""

import asyncio
import base64
import json
import logging
import socket
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer

import anyio
import httpx
import pytest

# Skip the entire module if the `mcp` package is not available. This keeps the
# integration tests optional so that they don't fail in environments where the
# dependency isn't installed (e.g. open source CI).
pytest.importorskip("mcp")

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

# Configure logging to console only
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("langfuse-mcp-test")


def _is_connection_closed_error(exc: BaseException) -> bool:
    """Recursively check if exception is a connection closed error."""
    if "Connection closed" in str(exc):
        return True
    # Check nested ExceptionGroup
    if hasattr(exc, "exceptions"):
        return all(_is_connection_closed_error(e) for e in exc.exceptions)
    return False


@asynccontextmanager
async def graceful_mcp_client(server_params):
    """Wrap Client(stdio) to handle cleanup errors gracefully."""
    try:
        async with Client(stdio_client(server_params)) as client:
            yield client
    except BaseException as e:
        if isinstance(e, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
            raise
        if _is_connection_closed_error(e):
            logger.warning("Ignoring connection closed during cleanup: %s", e)
            return
        raise


def _dummy_langfuse_server_params(host="https://cloud.langfuse.com", env=None):
    """Build server parameters for a local langfuse-mcp stdio process."""
    return StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "langfuse_mcp",
            "--public-key",
            "dummy_public_key",
            "--secret-key",
            "dummy_secret_key",
            "--host",
            host,
        ],
        env=env,
    )


async def run_get_metrics_schema_test():
    """Run the get_metrics_schema tool over MCP stdio with dummy credentials."""
    async with graceful_mcp_client(_dummy_langfuse_server_params()) as client:
        tools_result = await client.list_tools()
        tool_names = {tool.name for tool in tools_result.tools}
        assert {
            "query_metrics",
            "get_metrics_schema",
            "list_dataset_runs",
            "create_dataset_run_item",
            "delete_dataset_run",
        }.issubset(tool_names)

        result = await client.call_tool("get_metrics_schema", {})

        assert result is not None
        assert result.content
        schema_text = result.content[0].text
        assert isinstance(schema_text, str)
        assert schema_text.strip()
        assert "observations" in schema_text
        assert "scores-numeric" in schema_text
        assert "scores-categorical" in schema_text
        assert "p95" in schema_text

        data_schema = await client.call_tool("get_data_schema", {})
        assert "## Trace Schema" in data_schema.content[0].text


@pytest.mark.asyncio
async def test_get_metrics_schema_over_mcp():
    """Test the get_metrics_schema tool over the MCP stdio transport."""
    await run_get_metrics_schema_test()


@pytest.mark.asyncio
async def test_tool_errors_reach_client_without_upstream_response(tmp_path):
    """The client reads the server's own reason, and only the HTTP status of a failed Langfuse request."""

    class Unauthorized(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"message": "marker-body"}'
            self.send_response(401)
            self.send_header("X-Upstream", "marker-header")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = HTTPServer(("127.0.0.1", 0), Unauthorized)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    params = _dummy_langfuse_server_params(
        host=f"http://127.0.0.1:{upstream.server_port}",
        env={"LANGFUSE_MCP_LOG_FILE": str(tmp_path / "server.log")},
    )
    try:
        async with graceful_mcp_client(params) as client:
            own_error = await client.call_tool("fetch_traces", {"age": 60, "page": 99})
            api_error = await client.call_tool("fetch_observation", {"observation_id": "obs"})
    finally:
        upstream.shutdown()
        upstream.server_close()

    assert own_error.is_error
    assert "ERR_LANGFUSE_V2_PAGE_LIMIT" in own_error.content[0].text
    assert "Narrow the filters or raise limit" in own_error.content[0].text
    assert api_error.is_error
    assert "marker" not in api_error.content[0].text
    assert api_error.content[0].text == "Error executing tool fetch_observation: Langfuse API request failed with HTTP status 401"


@pytest.mark.asyncio
async def test_unknown_server_answer_names_the_missing_fields_without_values(tmp_path):
    """An old server omits fields the SDK requires. The client needs the reason, but not the values in the validation error."""

    class OldServer(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"data": [{"id": "marker-id", "name": ["marker-name"]}], "meta": {}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = HTTPServer(("127.0.0.1", 0), OldServer)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    params = _dummy_langfuse_server_params(
        host=f"http://127.0.0.1:{upstream.server_port}",
        env={"LANGFUSE_MCP_LOG_FILE": str(tmp_path / "server.log")},
    )
    try:
        async with graceful_mcp_client(params) as client:
            result = await client.call_tool("list_datasets", {})
    finally:
        upstream.shutdown()
        upstream.server_close()

    text = result.content[0].text
    assert result.is_error
    assert "required fields are missing" in text and "limit" in text
    assert "3.35.0 or newer" in text
    assert "marker" not in text


@pytest.mark.asyncio
async def test_http_caller_reads_only_the_project_of_its_own_credentials(tmp_path):
    """The SDK shares one client per public key, so a wrong secret must not read with the right one."""
    projects = {"dummy_public_key:dummy_secret_key": "startup", "pk-a:sk-a": "a", "pk-b:sk-b": "b"}

    class Upstream(BaseHTTPRequestHandler):
        def do_GET(self):
            credentials = base64.b64decode(self.headers["Authorization"].split()[1]).decode()
            project = projects.get(credentials)
            row = {"id": "obs", "projectId": project, "type": "SPAN", "startTime": "2026-01-01T00:00:00Z"}
            body = json.dumps({"data": [row], "meta": {}} if project else {}).encode()
            self.send_response(200 if project else 401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    params = _dummy_langfuse_server_params(host=f"http://127.0.0.1:{upstream.server_port}")
    server = subprocess.Popen(
        [params.command, *params.args, "--transport", "streamable-http", "--port", str(port)],
        env={"LANGFUSE_MCP_LOG_FILE": str(tmp_path / "server.log")},
    )

    async def read_as(credentials):
        headers = {"Authorization": "Basic " + base64.b64encode(credentials.encode()).decode()}
        async with httpx.AsyncClient(headers=headers) as http_client:
            async with Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http_client)) as client:
                return await client.call_tool("fetch_observation", {"observation_id": "obs"})

    try:
        with anyio.fail_after(60):
            while server.poll() is None:
                try:
                    socket.create_connection(("127.0.0.1", port)).close()
                    break
                except ConnectionRefusedError:
                    await asyncio.sleep(0.05)
        assert server.poll() is None, f"the server stopped at startup with exit code {server.returncode}"
        results = {who: await read_as(who) for who in ("pk-a:sk-a", "pk-a:wrong", "dummy_public_key:wrong")}
        parallel = await asyncio.gather(*(read_as(f"pk-{project}:sk-{project}") for project in "abab"))
    finally:
        server.terminate()
        server.wait()
        upstream.shutdown()
        upstream.server_close()

    assert json.loads(results["pk-a:sk-a"].content[0].text)["data"]["project_id"] == "a"
    for who in ("pk-a:wrong", "dummy_public_key:wrong"):
        assert results[who].is_error, f"{who} read {results[who].content[0].text}"
        assert "HTTP status 401" in results[who].content[0].text
    assert [json.loads(result.content[0].text)["data"]["project_id"] for result in parallel] == ["a", "b", "a", "b"]
