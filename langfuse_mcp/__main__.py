"""MCP integration for Langfuse SDK.

This module provides the Langfuse MCP (Machine Context Protocol) integration, allowing
agents to query trace data, observations, and exceptions from Langfuse.
"""

import argparse
import base64
import functools
import inspect
import json
import logging
import os
import re
import sys
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock
from typing import Annotated, Any, Literal, cast

import anyio.to_thread
from cachetools import LRUCache
from langfuse import Langfuse
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import AfterValidator, BaseModel, Field

from langfuse_mcp import _compat

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - exercised only on Python 3.10
    import tomli as tomllib  # pyright: ignore[reportMissingImports]

try:
    from pydantic.fields import FieldInfo
except ImportError:  # pragma: no cover - pydantic stubbed in tests
    FieldInfo = None

try:
    __version__ = version("langfuse-mcp")
except PackageNotFoundError:
    # Package is not installed (development mode)
    __version__ = "0.1.1.dev0"

# Set up logging with rotation
LOG_FILE = Path(os.getenv("LANGFUSE_MCP_LOG_FILE", "/tmp/langfuse_mcp.log")).expanduser()
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

file_handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=10 * 1024 * 1024,  # 10 MB
    backupCount=5,  # Keep 5 backup files
    encoding="utf-8",
)

formatter = logging.Formatter(LOG_FORMAT, LOG_DATE_FORMAT)
file_handler.setFormatter(formatter)


def configure_logging(log_level: str, log_to_console: bool) -> logging.Logger:
    """Configure application logging based on CLI flags."""
    level = logging.getLevelName(log_level.upper()) if isinstance(log_level, str) else logging.INFO

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)

    file_handler.setLevel(level)
    root_logger.addHandler(file_handler)

    if log_to_console:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        console_handler.setLevel(level)
        root_logger.addHandler(console_handler)

    return logging.getLogger("langfuse_mcp")


logger = logging.getLogger("langfuse_mcp")

# Constants
HOUR = 60  # minutes
DAY = 24 * HOUR
DEFAULT_MAX_AGE_DAYS = 7


def _read_max_age_days() -> int:
    """Read the configured maximum lookback window in days."""
    raw_value = os.environ.get("LANGFUSE_MAX_AGE_DAYS", str(DEFAULT_MAX_AGE_DAYS))
    try:
        max_age_days = int(raw_value)
    except ValueError as exc:
        raise ValueError("LANGFUSE_MAX_AGE_DAYS must be an integer number of days") from exc
    if max_age_days <= 0:
        raise ValueError("LANGFUSE_MAX_AGE_DAYS must be a positive integer")
    return max_age_days


# MAX_AGE_MINUTES caps the lookback window for time-based tools (fetch_traces,
# fetch_observations, etc.). Set to match your Langfuse instance's data
# retention. Override via LANGFUSE_MAX_AGE_DAYS env var.
MAX_AGE_DAYS = _read_max_age_days()
MAX_AGE_MINUTES = MAX_AGE_DAYS * DAY
AGE_LOOKBACK_DESCRIPTION = f"Number of minutes to look back (positive integer, max {MAX_AGE_DAYS} days/{MAX_AGE_MINUTES} minutes)"
MAX_FIELD_LENGTH = 500  # Maximum string length for field values
MAX_RESPONSE_SIZE = 20000  # Maximum size of response object in characters
TRUNCATE_SUFFIX = "..."  # Suffix to add to truncated fields


def _read_trace_get_timeout_seconds() -> int:
    """Read the per-request read timeout for single-trace fetches.

    A single trace with many observations can take far longer than the default
    client timeout (``LANGFUSE_TIMEOUT``, 30s) to download. This override applies
    only to ``GET /traces/{id}`` so the heavier ``include_observations=True`` path
    does not hit a premature read timeout. Override via
    ``LANGFUSE_MCP_TRACE_TIMEOUT_SECONDS``.
    """
    raw_value = os.environ.get("LANGFUSE_MCP_TRACE_TIMEOUT_SECONDS", "120")
    try:
        timeout_seconds = int(raw_value)
    except ValueError as exc:
        raise ValueError("LANGFUSE_MCP_TRACE_TIMEOUT_SECONDS must be an integer number of seconds") from exc
    if timeout_seconds <= 0:
        raise ValueError("LANGFUSE_MCP_TRACE_TIMEOUT_SECONDS must be a positive integer")
    return timeout_seconds


TRACE_GET_TIMEOUT_SECONDS = _read_trace_get_timeout_seconds()

# Tool groups for selective loading (reduces token overhead)
TOOL_GROUPS = {
    "traces": ["fetch_traces", "fetch_trace"],
    "observations": ["fetch_observations", "fetch_observation"],
    "routing": [
        "find_route_decisions",
        "get_route_decision",
        "summarize_route_decisions",
        "find_low_confidence_route_decisions",
    ],
    "sessions": ["fetch_sessions", "get_session_details", "get_user_sessions"],
    "exceptions": ["find_exceptions", "find_exceptions_in_file", "get_exception_details", "get_error_count"],
    "prompts": ["get_prompt", "get_prompt_unresolved", "list_prompts", "create_text_prompt", "create_chat_prompt", "update_prompt_labels"],
    "schema": ["get_data_schema"],
    "datasets": [
        "list_datasets",
        "get_dataset",
        "list_dataset_items",
        "get_dataset_item",
        "create_dataset",
        "create_dataset_item",
        "delete_dataset_item",
        # Dataset-run tools: Codex dataset-runs lane. Claude owns final cross-branch merge.
        "list_dataset_runs",
        "get_dataset_run",
        "list_dataset_run_items",
        "create_dataset_run_item",
        "delete_dataset_run",
    ],
    "annotation_queues": [
        "list_annotation_queues",
        "create_annotation_queue",
        "get_annotation_queue",
        "list_annotation_queue_items",
        "get_annotation_queue_item",
        "create_annotation_queue_item",
        "update_annotation_queue_item",
        "delete_annotation_queue_item",
        "create_annotation_queue_assignment",
        "delete_annotation_queue_assignment",
    ],
    "scores": ["list_scores_v2", "get_score_v2"],
    "metrics": ["query_metrics", "get_metrics_schema"],
}
ALL_TOOL_GROUPS = set(TOOL_GROUPS.keys())
ROUTE_DECISION_SCHEMA_VERSION = "mcp.route_decision.v1"
# Metadata keys a route-decision record reads; Observations API v2 truncates metadata values
# over 200 characters unless the key is expanded (top_candidates and reason_codes run long).
_ROUTE_DECISION_METADATA_KEYS = (
    "schema_version,decision_id,session_id,router_name,router_version,policy_version,decision_method,capability_id,"
    "provider,execution_type,callable,selected_tool,confidence,latency_ms,candidate_count,reason_codes,top_candidates,"
    "feedback_expected"
)

# Tools that perform write operations (disabled in read-only mode)
WRITE_TOOLS = {
    "create_text_prompt",
    "create_chat_prompt",
    "update_prompt_labels",
    "create_dataset",
    "create_dataset_item",
    "delete_dataset_item",
    # Dataset-run writes: Codex dataset-runs lane. Claude owns final cross-branch merge.
    "create_dataset_run_item",
    "delete_dataset_run",
    "create_annotation_queue",
    "create_annotation_queue_item",
    "update_annotation_queue_item",
    "delete_annotation_queue_item",
    "create_annotation_queue_assignment",
    "delete_annotation_queue_assignment",
}

# Common field names that often contain large values
LARGE_FIELDS = [
    "input",
    "output",
    "content",
    "prompt",
    "completion",
    "system_prompt",
    "user_prompt",
    "message",
    "exception.stacktrace",
    "exception.message",
    "stacktrace",
    # OTEL specific fields
    "llm.prompts",
    "llm.prompt",
    "llm.prompts.system",
    "llm.prompts.user",
    "llm.prompt.system",
    "llm.prompt.user",
    # Langfuse-specific fields
    "langfusePrompt",
    "prompt.content",
    "prompt.messages",
    "prompt.system",
    "metadata.langfusePrompt",
    "metadata.system_prompt",
    "metadata.prompt",
    # Additional attribute paths
    "attributes.llm.prompts",
    "attributes.llm.prompt",
    "attributes.system_prompt",
    "attributes.prompt",
    "attributes.input",
    "attributes.output",
    # Dataset-specific fields
    "expected_output",
    "expectedOutput",
    "input_schema",
    "expected_output_schema",
]

LOWER_LARGE_FIELDS = {field.lower() for field in LARGE_FIELDS}

# Fields that are considered essential and should be preserved even in minimal representation
ESSENTIAL_FIELDS = [
    "id",
    "trace_id",
    "observation_id",
    "parent_observation_id",
    "name",
    "type",
    "timestamp",
    "start_time",
    "end_time",
    "level",
    "status_message",
    "user_id",
    "session_id",
    "trace_count",
    "first_timestamp",
    "last_timestamp",
]


# Literal enum for output modes
class OutputMode(str, Enum):
    """Enum for output modes controlling response format."""

    COMPACT = "compact"
    FULL_JSON_STRING = "full_json_string"
    FULL_JSON_FILE = "full_json_file"


OUTPUT_MODE_LITERAL = Literal["compact", "full_json_string", "full_json_file"]
OBSERVATION_TYPE_LITERAL = Literal[
    "SPAN", "GENERATION", "EVENT", "AGENT", "TOOL", "CHAIN", "RETRIEVER", "EVALUATOR", "EMBEDDING", "GUARDRAIL"
]

# Define a custom Dict type for our standardized response format
ResponseDict = dict[str, Any]


def _ensure_output_mode(mode: OUTPUT_MODE_LITERAL | OutputMode | str | OutputMode) -> OutputMode:
    """Normalize user-provided output mode values."""
    if isinstance(mode, OutputMode):
        return mode

    try:
        return OutputMode(str(mode))
    except (ValueError, TypeError):
        logger.warning(f"Unknown output mode '{mode}', defaulting to compact")
        return OutputMode.COMPACT


def _bind_default_output_mode(fn: Any, default_output_mode: "OutputMode") -> Any:
    """Return a copy of *fn* whose ``output_mode`` parameter defaults to *default_output_mode*.

    The copy preserves the original ``FieldInfo`` metadata (description, title, etc.)
    so that the MCP tool schema exposed to clients remains complete.

    If *default_output_mode* is ``COMPACT`` (the schema-hardcoded default) or the
    function has no ``output_mode`` parameter, the original function is returned
    unchanged.
    """
    if default_output_mode == OutputMode.COMPACT:
        return fn

    sig = inspect.signature(fn)
    params = sig.parameters
    if "output_mode" not in params:
        return fn

    old_param = params["output_mode"]
    old_default = old_param.default

    # Build a new FieldInfo preserving description from the original
    if FieldInfo is not None and isinstance(old_default, FieldInfo):
        new_field = Field(
            default=default_output_mode.value,
            description=old_default.description,
        )
    else:
        new_field = Field(default=default_output_mode.value)

    new_param = old_param.replace(default=new_field)
    new_sig = sig.replace(parameters=[new_param if p.name == "output_mode" else p for p in params.values()])

    # A wrapper, not a copy, so that direct calls which omit output_mode also get the configured default.
    @functools.wraps(fn)
    async def bound(*args: Any, **kwargs: Any) -> Any:
        if "output_mode" not in new_sig.bind_partial(*args, **kwargs).arguments:
            kwargs["output_mode"] = default_output_mode.value
        return await fn(*args, **kwargs)

    bound.__signature__ = new_sig  # pyright: ignore[reportAttributeAccessIssue]
    return bound


def _read_default_output_mode() -> OutputMode:
    """Read the configured default output mode from the environment."""
    return _ensure_output_mode(os.getenv("LANGFUSE_MCP_DEFAULT_OUTPUT_MODE", OutputMode.COMPACT.value))


def _load_env_file(env_path: Path | None = None) -> None:
    """Load environment variables from a `.env` file if present."""
    if env_path is None:
        env_path = Path(__file__).resolve().parent.parent / ".env"

    if not env_path.exists() or not env_path.is_file():
        return

    try:
        with env_path.open("r", encoding="utf-8") as env_file:
            for line in env_file:
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if "=" not in stripped:
                    continue
                key, value = stripped.split("=", 1)
                key = key.strip()
                value = value.strip()
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError as exc:
        logger.warning(f"Unable to load environment file {env_path}: {exc}")


PROFILE_FIELDS = {"public_key": "LANGFUSE_PUBLIC_KEY", "secret_key": "LANGFUSE_SECRET_KEY", "host": "LANGFUSE_HOST"}


class ProfileError(ValueError):
    """Raised when a named credentials profile cannot be loaded."""


def _default_profiles_path() -> Path:
    """Return the XDG location of the profiles file."""
    config_home = os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home).expanduser() / "langfuse-mcp" / "profiles.toml"


def _load_profile(name: str, path: Path) -> dict[str, str]:
    """Load one named profile from a TOML profiles file.

    Each of ``public_key``, ``secret_key`` and ``host`` is given either literally or as
    ``<field>_env``, the name of an environment variable that holds the value.
    """
    try:
        with path.open("rb") as profiles_file:
            data = tomllib.load(profiles_file)
    except FileNotFoundError:
        raise ProfileError(f"profile {name!r} requested but profiles file {path} does not exist") from None
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"cannot read profiles file {path}: {exc}") from exc

    profiles = data.get("profiles")
    profiles = profiles if isinstance(profiles, dict) else {}
    profile = profiles.get(name)
    if not isinstance(profile, dict):
        available = ", ".join(sorted(profiles)) or "none"
        raise ProfileError(f"unknown profile {name!r} in {path} (available profiles: {available})")

    allowed = set(PROFILE_FIELDS) | {f"{field_name}_env" for field_name in PROFILE_FIELDS}
    unknown = sorted(set(profile) - allowed)
    if unknown:
        raise ProfileError(f"profile {name!r} in {path} has unknown keys: {', '.join(unknown)} (allowed: {', '.join(sorted(allowed))})")

    resolved: dict[str, str] = {}
    for field_name in PROFILE_FIELDS:
        if field_name in profile and f"{field_name}_env" in profile:
            raise ProfileError(f"profile {name!r} in {path} sets both {field_name} and {field_name}_env")
        if field_name in profile:
            resolved[field_name] = str(profile[field_name])
        elif f"{field_name}_env" in profile:
            var_name = str(profile[f"{field_name}_env"])
            value = os.getenv(var_name)
            if not value:
                raise ProfileError(f"profile {name!r} in {path}: {field_name}_env names {var_name}, which is not set")
            resolved[field_name] = value
    return resolved


def _read_env_defaults(profile: dict[str, str] | None = None) -> dict[str, Any]:
    """Read CLI defaults: environment variables first, then the selected profile, then built-in defaults."""
    profile = profile or {}
    # Parse timeout with fallback to our default of 30s (SDK defaults to 5s which is too aggressive)
    timeout_str = os.getenv("LANGFUSE_TIMEOUT", "30")
    try:
        timeout = int(timeout_str)
    except ValueError:
        timeout = 30
    return {
        "public_key": os.getenv("LANGFUSE_PUBLIC_KEY") or profile.get("public_key"),
        "secret_key": os.getenv("LANGFUSE_SECRET_KEY") or profile.get("secret_key"),
        "host": os.getenv("LANGFUSE_HOST") or profile.get("host") or "https://cloud.langfuse.com",
        "timeout": timeout,
        "log_level": os.getenv("LANGFUSE_LOG_LEVEL", "INFO"),
        "log_to_console": os.getenv("LANGFUSE_LOG_TO_CONSOLE", "").lower() in {"1", "true", "yes"},
        "default_output_mode": _read_default_output_mode().value,
    }


def _build_profile_parser() -> argparse.ArgumentParser:
    """Construct the parser for the options that select a credentials profile."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--profile",
        type=str,
        default=os.getenv("LANGFUSE_MCP_PROFILE"),
        help=(
            "Named profile from the profiles file that supplies public key, secret key and host. "
            "CLI flags and LANGFUSE_* environment variables override profile values. Set via LANGFUSE_MCP_PROFILE."
        ),
    )
    parser.add_argument(
        "--profiles-file",
        type=str,
        default=os.getenv("LANGFUSE_MCP_PROFILES_FILE"),
        help=(
            "Path of the TOML profiles file (default: $XDG_CONFIG_HOME/langfuse-mcp/profiles.toml, "
            "or ~/.config/langfuse-mcp/profiles.toml). Set via LANGFUSE_MCP_PROFILES_FILE."
        ),
    )
    return parser


def _resolve_args(argv: list[str] | None = None) -> tuple[argparse.Namespace, dict[str, Any], list[str]]:
    """Parse the CLI with precedence: CLI flags > environment variables > selected profile > defaults.

    Returns the parsed arguments, the defaults they were parsed against, and the names of
    the winning sources (the CLI flag when given, else the environment variable) that override a value
    of the selected profile and also have an environment variable set.
    """
    profile_args, _ = _build_profile_parser().parse_known_args(argv)
    profile: dict[str, str] = {}
    profile_error: ProfileError | None = None
    if profile_args.profile:
        path = Path(profile_args.profiles_file).expanduser() if profile_args.profiles_file else _default_profiles_path()
        try:
            profile = _load_profile(profile_args.profile, path)
        except ProfileError as exc:
            profile_error = exc

    env_defaults = _read_env_defaults(profile)
    parser = _build_arg_parser(env_defaults)
    args = parser.parse_args(argv)  # parse first so --help still works when the profile is bad
    if profile_error is not None:
        parser.error(str(profile_error))
    flags = {arg.split("=", 1)[0] for arg in (sys.argv[1:] if argv is None else argv) if arg.startswith("--")}
    overrides = []
    for field_name, var in PROFILE_FIELDS.items():
        if field_name in profile and os.getenv(var):
            flag = "--" + field_name.replace("_", "-")
            overrides.append(flag if flag in flags else var)
    return args, env_defaults, overrides


def _build_arg_parser(env_defaults: dict[str, Any]) -> argparse.ArgumentParser:
    """Construct the CLI argument parser using provided defaults."""
    parser = argparse.ArgumentParser(description="Langfuse MCP Server", parents=[_build_profile_parser()])
    parser.add_argument(
        "--public-key",
        type=str,
        default=env_defaults["public_key"],
        required=False,
        help="Langfuse public key (optional if provided via Authorization: Basic <base64(public_key:secret_key)> HTTP header)",
    )
    parser.add_argument(
        "--secret-key",
        type=str,
        default=env_defaults["secret_key"],
        required=False,
        help="Langfuse secret key (optional if provided via Authorization: Basic <base64(public_key:secret_key)> HTTP header)",
    )
    parser.add_argument("--host", type=str, default=env_defaults["host"], help="Langfuse host URL")
    parser.add_argument(
        "--timeout",
        type=int,
        default=env_defaults["timeout"],
        help="API timeout in seconds (default: 30). SDK defaults to 5s which is too aggressive. Set via LANGFUSE_TIMEOUT.",
    )
    parser.add_argument("--cache-size", type=int, default=100, help="Size of LRU caches used for caching data")
    parser.add_argument(
        "--dump-dir",
        type=str,
        default="/tmp/langfuse_mcp_dumps",
        help=(
            "Directory to save full JSON dumps when 'output_mode' is 'full_json_file'. The directory will be created if it doesn't exist."
        ),
    )
    parser.add_argument(
        "--default-output-mode",
        type=str,
        default=env_defaults["default_output_mode"],
        choices=[mode.value for mode in OutputMode],
        help=("Default output_mode exposed in MCP tool schemas when clients omit the parameter. Set via LANGFUSE_MCP_DEFAULT_OUTPUT_MODE."),
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default=env_defaults["log_level"],
        choices=["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"],
        help="Logging level (defaults to INFO).",
    )
    parser.add_argument(
        "--log-to-console",
        action="store_true",
        default=env_defaults["log_to_console"],
        help="Also emit logs to stdout in addition to the rotating file handler.",
    )
    parser.add_argument(
        "--no-log-to-console",
        action="store_false",
        dest="log_to_console",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--tools",
        type=str,
        default=os.getenv("LANGFUSE_MCP_TOOLS", "all"),
        help=(
            "Comma-separated tool groups to enable: "
            "traces,observations,routing,sessions,exceptions,prompts,datasets,annotation_queues,scores,schema "
            "or 'all' (default). Reduces token overhead when only specific capabilities needed."
        ),
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        default=os.getenv("LANGFUSE_MCP_READ_ONLY", "").lower() in ("1", "true", "yes"),
        help="Disable all write operations (create/update/delete tools). Safer for read-only access.",
    )
    parser.add_argument(
        "--transport",
        type=str,
        default=os.getenv("LANGFUSE_MCP_TRANSPORT", "stdio"),
        choices=["stdio", "streamable-http"],
        help="MCP transport: stdio (default) or streamable-http. Set via LANGFUSE_MCP_TRANSPORT.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.getenv("LANGFUSE_MCP_PORT", "8000")),
        help="Port for HTTP transport (default: 8000). Set via LANGFUSE_MCP_PORT.",
    )
    parser.add_argument(
        "--bind-host",
        type=str,
        default=os.getenv("LANGFUSE_MCP_BIND_HOST", "127.0.0.1"),
        help=(
            "Bind address for HTTP transport (default: 127.0.0.1, localhost only). "
            "Use 0.0.0.0 to expose on all interfaces — only do this behind an "
            "authenticating reverse-proxy or within a trusted network. "
            "Set via LANGFUSE_MCP_BIND_HOST."
        ),
    )

    return parser


def _sdk_object_to_python(obj: Any) -> Any:
    """Convert Langfuse SDK models (pydantic/dataclasses) into plain Python types."""
    if obj is None:
        return None

    if isinstance(obj, (str, int, float, bool)):
        return obj

    if isinstance(obj, datetime):
        # Preserve timezone info when available
        return obj.isoformat()

    if isinstance(obj, (list, tuple, set)):
        return [_sdk_object_to_python(item) for item in obj]

    if isinstance(obj, dict):
        return {key: _sdk_object_to_python(value) for key, value in obj.items()}

    if hasattr(obj, "model_dump"):
        return _sdk_object_to_python(obj.model_dump())

    if hasattr(obj, "dict"):
        return _sdk_object_to_python(obj.dict())

    if hasattr(obj, "__dict__"):
        data = {key: value for key, value in vars(obj).items() if not key.startswith("_")}
        return _sdk_object_to_python(data)

    return obj


_MIN_SORT_DATETIME = datetime.min.replace(tzinfo=timezone.utc)


def _parse_datetime_for_sort(value: Any) -> datetime | None:
    """Parse ISO8601 timestamps (or datetimes) into an aware datetime.

    Used for stable sorting when timestamps can be strings, datetimes, or None.
    """
    if value is None:
        return None

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _datetime_sort_key(value: Any) -> datetime:
    """Return a datetime suitable for `key=` sorting with None-safe fallback."""
    return _parse_datetime_for_sort(value) or _MIN_SORT_DATETIME


def _normalize_field_default(value: Any) -> Any:
    """Resolve a pydantic FieldInfo default to the plain value Pydantic would have bound.

    MCP tool calls resolve ``Field(...)`` defaults through Pydantic before the tool body
    runs, so a registered call always sees a plain value (``1``, ``None``, ``"compact"``,
    ...). A caller that awaits the coroutine directly -- a test, an embedder, another tool
    -- skips that resolution: an omitted Field-default parameter binds to the literal
    ``FieldInfo`` object via Python's own default-argument mechanism, and ``FieldInfo`` is
    truthy, so an unguarded check treats it as a real value. This mirrors what Pydantic
    would have done: ``Field(1, ...)`` normalizes to ``1``, ``Field(None, ...)`` to
    ``None``, ``Field(default_factory=list)`` to ``[]``, and a required ``Field(...)`` (no default to
    fall back to) to ``None``.
    """
    if FieldInfo is not None and isinstance(value, FieldInfo):
        return None if value.is_required() else value.get_default(call_default_factory=True, validated_data={})
    return value


def _normalize_tool_fields(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a synchronous tool as a coroutine that runs it on a worker thread, with plain argument values.

    The Langfuse SDK client blocks, so a tool body on the event loop would stop every other
    call of the server until its request ends. AnyIO runs at most 40 worker threads per event
    loop; further calls wait for a free one.

    The wrapper also keeps an unresolved ``Field(...)`` default out of the body. MCP tool calls
    validate arguments through Pydantic before the tool function runs, so a registered call
    always sees plain values. A caller that awaits the coroutine directly -- a test, an
    embedder, another tool -- skips that validation: any omitted Field-default parameter binds
    to the literal ``FieldInfo`` object via Python's own default-argument mechanism.
    ``FieldInfo`` is truthy, so an unguarded ``if name:`` (or a bare pass-through into an SDK
    kwargs dict) treats it as a real filter value.

    This applies ``_normalize_field_default`` to every bound argument at the call boundary,
    once, instead of hand-normalizing each parameter inside every tool body.
    """
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        bound = sig.bind_partial(*args, **kwargs)
        bound.apply_defaults()
        for param_name, value in bound.arguments.items():
            if FieldInfo is not None and isinstance(value, FieldInfo):
                bound.arguments[param_name] = _normalize_field_default(value)
        return await anyio.to_thread.run_sync(functools.partial(fn, *bound.args, **bound.kwargs))

    wrapper.__signature__ = sig  # pyright: ignore[reportAttributeAccessIssue]
    return wrapper


def _coerce_optional_datetime(value: Any, field_name: str) -> datetime | None:
    """Convert optional datetime input into an aware datetime instance.

    Accepts datetime objects and ISO8601 strings. Raises ValueError for invalid strings.
    """
    value = _normalize_field_default(value)
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        parsed = _parse_datetime_for_sort(value)
        if parsed is None:
            raise ValueError(f"Invalid ISO8601 datetime for '{field_name}': {value}")
        return parsed
    raise TypeError(f"Invalid type for '{field_name}': expected datetime or ISO8601 string")


def _prompts_get(prompts_client: Any, *, name: str, **kwargs: Any) -> Any:
    """Call prompts.get with the correct parameter name across SDK versions.

    When signature inspection fails (``method_has_param`` returns ``None``),
    fall back to the older ``name=`` shape — matching the prior behavior
    before the helper was tri-state.
    """
    call_kwargs = dict(kwargs)
    if _compat.method_has_param(prompts_client.get, "prompt_name") is True:
        call_kwargs["prompt_name"] = name
    else:
        call_kwargs["name"] = name

    return prompts_client.get(**call_kwargs)


def _prompts_get_supports_resolve(prompts_client: Any) -> bool:
    """Return True when the SDK's prompts.get accepts the ``resolve`` kwarg."""
    return _compat.method_has_param(prompts_client.get, "resolve") is True


_OBSERVATION_ALIAS_FIELDS: dict[str, str] = {
    # Known observation-envelope camelCase aliases consumed by the error scan (Langfuse SDK
    # v3 serializes models with by_alias=True; V2 rows are raw dicts). Normalized once at
    # the scan boundary so dedupe and record building see snake_case. Arbitrary metadata
    # keys are left untouched.
    "traceId": "trace_id",
    "startTime": "start_time",
    "statusMessage": "status_message",
}


def _normalize_observation_envelope(obs: Any) -> Any:
    """Copy known camelCase alias keys onto their snake_case names on a normalized dict.

    A snake_case key present at any value — including None — wins over the alias; the
    alias is copied only when the snake_case key is entirely absent. Returns non-dicts
    unchanged.
    """
    if not isinstance(obs, dict):
        return obs
    for alias, canonical in _OBSERVATION_ALIAS_FIELDS.items():
        if alias in obs and canonical not in obs:
            obs[canonical] = obs[alias]
    return obs


def _pagination_from_meta(meta: Any) -> dict[str, Any]:
    """Convert a list response's ``meta`` to a dict that carries the item count as ``total``.

    The Langfuse API names the count ``totalItems``, which the SDK models expose as ``total_items``.
    """
    pagination = _sdk_object_to_python(meta)
    if not isinstance(pagination, dict):
        return {}
    if pagination.get("total") is None:
        pagination["total"] = pagination.get("total_items", pagination.get("totalItems"))
    return pagination


def _extract_items_from_response(response: Any) -> tuple[list[Any], dict[str, Any]]:
    """Normalize Langfuse SDK list responses into items and pagination metadata."""
    if response is None:
        return [], {}

    if isinstance(response, dict):
        items = response.get("items") or response.get("data") or []
        return list(items), _pagination_from_meta(response.get("meta"))

    if hasattr(response, "items"):
        items = getattr(response, "items")
        pagination = {
            "next_page": getattr(response, "next_page", None),
            "total": getattr(response, "total", None),
        }
        return list(items), pagination

    if hasattr(response, "data"):
        return list(response.data), _pagination_from_meta(getattr(response, "meta", None))

    if isinstance(response, list):
        return response, {}

    return [response], {}


def _metadata_matches(item: Any, metadata_filter: dict[str, Any]) -> bool:
    """Determine whether the provided item matches the requested metadata filter."""
    item_dict = _sdk_object_to_python(item)
    metadata = item_dict.get("metadata") or {}
    return all(metadata.get(key) == value for key, value in metadata_filter.items())


# Observations API v2 (GET /api/public/v2/observations) replaces the trace, session and v1
# observation reads that Langfuse Cloud removes on 2026-11-16. It is cursor-only and returns
# observation rows; the helpers below keep each tool's parameters and legacy output shape.
V2_PAGE_WALK_MAX = 50
V2_SCAN_MAX_REQUESTS = 50
V2_MAX_LIMIT = 1000
SCORES_V3_MAX_LIMIT = 100
LEGACY_MAX_LIMIT = 100  # The v1 routes reject a larger limit.
# Session tools list every trace, but read observations only for the newest ones.
SESSION_OBSERVATION_TRACES = 100
# Observations are read for this many traces at once; the ids travel in the URL, so the number keeps it short.
OBSERVATION_TRACE_BATCH = 50
V2_FULL_FIELDS = "core,basic,time,io,metadata,model,usage,prompt,metrics,trace_context"
V2_TRACE_ROOT_FIELDS = "core,basic,time,io,metadata,metrics,trace_context"
V2_TRACE_COST_FIELDS = "core,basic,usage"
V2_SESSION_FIELDS = "core,basic"
ERR_V2_PAGE_LIMIT = "ERR_LANGFUSE_V2_PAGE_LIMIT"
ERR_V2_SCAN_LIMIT = "ERR_LANGFUSE_V2_SCAN_LIMIT"
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _route_missing(exc: Exception) -> bool:
    """Return True when the server does not serve the route (404/405), e.g. self-hosted Langfuse v3 without v2.

    Also True for ``LegacyRouteUnavailableError``: the installed SDK (Langfuse Python SDK 5) no
    longer has a client method for the route, which callers handle like a removed route.
    """
    return getattr(exc, "status_code", None) in (404, 405)


class LegacyRouteUnavailableError(RuntimeError):
    """The installed Langfuse SDK has no client method for a legacy route.

    Langfuse Python SDK 5 deleted the clients for the routes Langfuse Cloud removes on
    2026-11-16 (``api.trace.get``/``list``, ``api.sessions``, ``api.dataset_run_items``,
    ``api.datasets.get_runs``/``get_run``/``delete_run``, ``api.legacy``). ``status_code`` is
    404 so the existing route-removed handling applies unchanged.
    """

    status_code = 404

    def __init__(self, path: str) -> None:
        """Name the missing ``client.api`` method."""
        super().__init__(
            f"The installed Langfuse SDK has no api.{path}: Langfuse Python SDK 5 removed the legacy routes "
            "(Langfuse Cloud removes them on 2026-11-16)"
        )
        self.path = path


def _legacy_route(client: Any, path: str) -> Callable[..., Any]:
    """Return the legacy SDK method at ``client.api.<path>``, or raise ``LegacyRouteUnavailableError``."""
    method = _compat.get_sdk_method(client, path)
    if method is None:
        raise LegacyRouteUnavailableError(path)
    return method


def _parse_io_text(value: Any) -> Any:
    """Parse a v2 ``input``/``output`` string back into JSON when it is JSON.

    v2 always returns IO as raw strings; the v1 routes returned it parsed. Text that is not
    valid JSON is returned unchanged.
    """
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def _normalize_v2_row(row: Any) -> Any:
    """Return a v2 row with snake_case top-level keys and parsed ``input``/``output``.

    v2 rows are raw camelCase dicts, while the SDK models the v1 routes returned dump to
    snake_case; normalizing keeps ``trace_id``/``start_time``/``session_id`` stable for the
    tools and their callers. Nested values (metadata keys) are left untouched.
    """
    row = _sdk_object_to_python(row)
    if not isinstance(row, dict):
        return row
    normalized = {_CAMEL_BOUNDARY.sub("_", key).lower(): value for key, value in row.items()}
    trace_id = normalized.get("trace_id")
    if trace_id and normalized.get("parent_observation_id") == f"t-{trace_id}":
        normalized["parent_observation_id"] = None
    for key in ("input", "output"):
        if key in normalized:
            normalized[key] = _parse_io_text(normalized[key])
    return normalized


def _is_virtual_trace_root(row: Any) -> bool:
    """Identify the exact virtual root ID created by the Langfuse trace migration."""
    # langfuse worker/src/backgroundMigrations/createRootSpansFromTraces.ts materializes t-<traceId>.
    return isinstance(row, dict) and bool(row.get("trace_id")) and row.get("id") == f"t-{row['trace_id']}"


def _v2_timestamp(value: datetime) -> str:
    """Format a datetime for a v2 ``filter`` condition (UTC, ISO 8601, millisecond precision)."""
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _v2_metadata_conditions(metadata: dict[str, Any] | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Split a metadata filter into v2 ``filter`` conditions and the rest, which only the client can compare.

    The server stores metadata values as strings: text and booleans match by their string form,
    numbers by value. Nested values and ``None`` have no server-side condition.
    """
    conditions: list[dict[str, Any]] = []
    rest: dict[str, Any] = {}
    for key, value in (metadata or {}).items():
        if isinstance(value, (str, bool)):
            text = value if isinstance(value, str) else json.dumps(value)
            conditions.append({"type": "stringObject", "column": "metadata", "key": key, "operator": "=", "value": text})
        elif isinstance(value, (int, float)):
            conditions.append({"type": "numberObject", "column": "metadata", "key": key, "operator": "=", "value": value})
        else:
            rest[key] = value
    return conditions, rest


def _v2_request(
    method: Callable[..., Any],
    *,
    cursor: str | None,
    limit: int,
    fields: str,
    filters: list[dict[str, Any]] | None = None,
    expand_metadata: str | None = None,
    timeout_seconds: int | None = None,
    **params: Any,
) -> tuple[list[Any], str | None]:
    """Issue one Observations API v2 request and return ``(normalized rows, next cursor)``.

    ``filters`` becomes the structured ``filter`` parameter. The server ignores query-parameter
    filters whenever ``filter`` is present, so a filtered query carries every condition in
    ``filters`` and passes no other filter params.
    """
    kwargs: dict[str, Any] = {key: value for key, value in params.items() if value is not None}
    kwargs["limit"] = limit
    if cursor:
        kwargs["cursor"] = cursor
    if _compat.method_has_param(method, "fields") is True:
        kwargs["fields"] = fields
    if filters:
        kwargs["filter"] = json.dumps(filters)

    request_options: dict[str, Any] = {}
    if expand_metadata:
        if _compat.method_has_param(method, "expand_metadata") is True:
            kwargs["expand_metadata"] = expand_metadata
        else:
            # SDK 3.11.2's cursor route has no first-class expand_metadata parameter.
            request_options["additional_query_parameters"] = {"expandMetadata": expand_metadata}
    if timeout_seconds is not None:
        request_options["timeout_in_seconds"] = timeout_seconds
    if request_options and _compat.method_has_param(method, "request_options") is True:
        kwargs["request_options"] = request_options

    items, pagination = _extract_items_from_response(method(**kwargs))
    next_cursor = pagination.get("cursor")
    return [_normalize_v2_row(item) for item in items], next_cursor if isinstance(next_cursor, str) and next_cursor else None


def _v2_page(method: Callable[..., Any], *, page: int, **request: Any) -> tuple[list[Any], str | None]:
    """Return one 1-based page of a v2 listing by walking the cursor forward ``page - 1`` times.

    Keeps the tools' ``page`` parameter on the cursor-only endpoint. The skipped pages are
    requested with the ``core`` field group only; the cursor is positional, so it does not
    depend on the requested fields.
    """
    if page > V2_PAGE_WALK_MAX:
        raise RuntimeError(
            f"{ERR_V2_PAGE_LIMIT}: page {page} would need {page - 1} cursor requests (max {V2_PAGE_WALK_MAX - 1}). "
            "Narrow the filters or raise limit and retry."
        )
    cursor: str | None = None
    for _ in range(page - 1):
        _, cursor = _v2_request(method, cursor=cursor, **{**request, "fields": "core"})
        if cursor is None:
            return [], None
    return _v2_request(method, cursor=cursor, **request)


def _v2_collect(method: Callable[..., Any], *, max_requests: int = V2_SCAN_MAX_REQUESTS, **request: Any) -> list[Any]:
    """Walk every page of a v2 listing; raise at the request cap instead of returning partial data."""
    rows: list[Any] = []
    cursor: str | None = None
    for _ in range(max_requests):
        page_rows, cursor = _v2_request(method, cursor=cursor, **request)
        rows.extend(page_rows)
        if cursor is None:
            return rows
    raise RuntimeError(f"{ERR_V2_SCAN_LIMIT}: stopped after {max_requests} requests with more rows remaining. Narrow the query and retry.")


def _v2_root(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Pick a trace's root observation: a logical root without a parent, else any parentless row, else the earliest."""
    for row in rows:
        if row.get("is_root_observation") and row.get("parent_observation_id") is None:
            return row
    for row in rows:
        if row.get("parent_observation_id") is None:
            return row
    return min(rows, key=lambda row: _datetime_sort_key(row.get("start_time")))


def _as_number(value: Any) -> float | None:
    """Return a numeric value (v2 may send decimals as strings), or None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _trace_from_v2_root(root: dict[str, Any], *, trace_id: str | None = None) -> dict[str, Any]:
    """Rebuild the legacy trace shape from a trace's root observation row.

    v4 has no trace object: name, tags and release come from the ``trace_context`` field
    group, and input, output, metadata and latency from the root observation, as Langfuse's
    deprecated-API migration guide prescribes.
    """
    resolved_id = trace_id or root.get("trace_id")
    project_id = root.get("project_id")
    return {
        "id": resolved_id,
        "name": root.get("trace_name") or root.get("name"),
        "timestamp": root.get("start_time"),
        "input": root.get("input"),
        "output": root.get("output"),
        "metadata": root.get("metadata"),
        "session_id": root.get("session_id") or None,
        "user_id": root.get("user_id") or None,
        "tags": root.get("tags") or [],
        "release": root.get("release") or None,
        "version": root.get("version"),
        "environment": root.get("environment"),
        "public": root.get("public"),
        "latency": root.get("latency"),
        "html_path": f"/project/{project_id}/traces/{resolved_id}" if project_id and resolved_id else None,
    }


def _v2_trace_list_filters(
    *,
    from_timestamp: datetime | None,
    name: str | None,
    user_id: str | None,
    session_id: str | None,
    tags: list[str] | None,
) -> list[dict[str, Any]]:
    """Build the v2 ``filter`` that lists one root observation per trace."""
    filters: list[dict[str, Any]] = [{"type": "boolean", "column": "isRootObservation", "operator": "=", "value": True}]
    if from_timestamp is not None:
        filters.append({"type": "datetime", "column": "startTime", "operator": ">=", "value": _v2_timestamp(from_timestamp)})
    for column, value in (("userId", user_id), ("sessionId", session_id), ("traceName", name)):
        if value is not None:
            filters.append({"type": "string", "column": column, "operator": "=", "value": value})
    if tags:
        filters.append({"type": "arrayOptions", "column": "tags", "operator": "all of", "value": tags})
    return filters


def _list_traces_v2(
    method: Callable[..., Any],
    *,
    limit: int | None,
    page: int,
    include_observations: bool,
    tags: list[str] | None,
    from_timestamp: datetime | None,
    name: str | None,
    user_id: str | None,
    session_id: str | None,
    metadata: dict[str, Any] | None,
) -> tuple[list[Any], dict[str, Any]]:
    """List traces as root observations (one per trace) and rebuild the legacy trace shape."""
    conditions, metadata_rest = _v2_metadata_conditions(metadata)
    filters = _v2_trace_list_filters(from_timestamp=from_timestamp, name=name, user_id=user_id, session_id=session_id, tags=tags)
    request: dict[str, Any] = {"fields": V2_TRACE_ROOT_FIELDS, "filters": filters + conditions}
    if limit is None:
        rows, next_cursor = _v2_collect(method, limit=V2_MAX_LIMIT, **request), None
    else:
        rows, next_cursor = _v2_page(method, page=page, limit=limit, **request)
    traces: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("trace_id") in seen:
            continue
        seen.add(row.get("trace_id"))
        traces.append(_trace_from_v2_root(row))

    pagination: dict[str, Any] = {"next_page": page + 1 if next_cursor else None}
    if metadata:
        traces = [trace for trace in traces if _metadata_matches(trace, metadata_rest)]
        pagination["filtered_count"] = len(traces)
    if include_observations:
        _embed_v2_observations(method, traces if limit is not None else _observation_traces(traces))
    return traces, pagination


def _embed_v2_observations(method: Callable[..., Any], traces: list[dict[str, Any]]) -> None:
    """Add its observations to each trace, reading those of many traces with one listing."""
    for start in range(0, len(traces), OBSERVATION_TRACE_BATCH):
        observations: dict[Any, list[Any]] = {trace["id"]: [] for trace in traces[start : start + OBSERVATION_TRACE_BATCH]}
        rows = _v2_collect(
            method,
            max_requests=V2_SCAN_MAX_REQUESTS * len(observations),
            limit=V2_MAX_LIMIT,
            fields=V2_FULL_FIELDS,
            filters=[{"type": "stringOptions", "column": "traceId", "operator": "any of", "value": list(observations)}],
        )
        for row in rows:
            if not _is_virtual_trace_root(row):
                observations[row["trace_id"]].append(row)
        for trace in traces[start : start + OBSERVATION_TRACE_BATCH]:
            trace["observations"] = observations[trace["id"]]


def _observation_traces(traces: list[Any]) -> list[Any]:
    """Return the newest traces, to read observations for; mark the others with how to read theirs."""
    ordered = sorted(traces, key=lambda trace: _datetime_sort_key(trace.get("timestamp")), reverse=True)
    for trace in ordered[SESSION_OBSERVATION_TRACES:]:
        trace.pop("observations", None)
        trace["observations_omitted"] = (
            f"Observations are read only for the newest {SESSION_OBSERVATION_TRACES} traces. "
            "Use fetch_trace with this trace id and include_observations=true."
        )
    return ordered[:SESSION_OBSERVATION_TRACES]


def _observations_omitted_metadata(traces: list[Any]) -> dict[str, Any]:
    """Return the metadata entry that counts the traces ``_observation_traces`` marked, or nothing when none is marked."""
    omitted = sum("observations_omitted" in trace for trace in traces)
    if not omitted:
        return {}
    return {
        "observations_omitted": (
            f"{omitted} of {len(traces)} traces have no observations here in any output mode, saved file included: "
            f"observations are read only for the newest {SESSION_OBSERVATION_TRACES} traces. "
            "For each older trace, use fetch_trace with its id and include_observations=true."
        )
    }


def _list_traces(
    langfuse_client: Any,
    *,
    limit: int | None,
    page: int,
    include_observations: bool,
    tags: list[str] | None,
    from_timestamp: datetime | None,
    name: str | None,
    user_id: str | None,
    session_id: str | None,
    metadata: dict[str, Any] | None,
) -> tuple[list[Any], dict[str, Any]]:
    """Fetch traces via Observations API v2, falling back to ``GET /traces`` where v2 is not served.

    ``limit=None`` returns every matching trace, or raises at the request cap; ``page`` is then ignored.
    """
    v2_method = _compat.get_observations_v2_method(langfuse_client)
    if v2_method is not None:
        try:
            return _list_traces_v2(
                v2_method,
                limit=None if limit is None else limit or 50,
                page=page or 1,
                include_observations=include_observations,
                tags=tags,
                from_timestamp=from_timestamp,
                name=name,
                user_id=user_id,
                session_id=session_id,
                metadata=metadata,
            )
        except Exception as exc:
            if not _route_missing(exc):
                raise
            logger.info(f"Observations API v2 not served (HTTP {getattr(exc, 'status_code', None)}); listing traces via GET /traces")

    if not hasattr(langfuse_client, "api") or not hasattr(langfuse_client.api, "trace"):
        raise RuntimeError("Unsupported Langfuse client: no trace listing method available")

    list_kwargs: dict[str, Any] = {
        "limit": limit or None,
        "page": page or None,
        "user_id": user_id,
        "name": name,
        "session_id": session_id,
        "from_timestamp": from_timestamp,
        "tags": tags,
    }

    # Include observation payloads via the fields selector when requested.
    if include_observations and metadata:
        list_kwargs["fields"] = "core,io,observations"
    elif include_observations:
        list_kwargs["fields"] = "core,observations"
    elif metadata:
        list_kwargs["fields"] = "core,io"

    list_kwargs = {k: v for k, v in list_kwargs.items() if v is not None}

    list_method = _legacy_route(langfuse_client, "trace.list")
    if limit is None:
        by_id: dict[Any, Any] = {}
        pagination: dict[str, Any] = {}
        for number in range(1, V2_SCAN_MAX_REQUESTS + 1):
            page_items, page_info = _extract_items_from_response(list_method(**{**list_kwargs, "limit": LEGACY_MAX_LIMIT, "page": number}))
            for item in map(_sdk_object_to_python, page_items):
                by_id.setdefault(item.get("id"), item)  # A new trace shifts the pages and repeats a row.
            if _error_scan_next("page", page_info, number) is None:
                break
        else:
            raise RuntimeError(
                f"{ERR_V2_SCAN_LIMIT}: stopped after {V2_SCAN_MAX_REQUESTS} requests with more traces remaining. Narrow the query."
            )
        items = list(by_id.values())
        if include_observations:
            _observation_traces(items)
    else:
        items, pagination = _extract_items_from_response(list_method(**list_kwargs))
        pagination = {**pagination, "next_page": _error_scan_next("page", pagination, page or 1)}

    if metadata:
        items = [item for item in items if _metadata_matches(item, metadata)]
        pagination = {**pagination, "filtered_count": len(items)}

    return items, pagination


def _list_observations(
    langfuse_client: Any,
    *,
    limit: int | None,
    page: int,
    from_start_time: datetime | None,
    to_start_time: datetime | None,
    obs_type: str | None,
    name: str | None,
    user_id: str | None,
    trace_id: str | None,
    parent_observation_id: str | None,
    metadata: dict[str, Any] | None,
    expand_metadata: str | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Fetch observations via Observations API v2, falling back to the page-based v1 listing where v2 is not served.

    ``expand_metadata`` names metadata keys to return untruncated on v2, which cuts metadata
    values at 200 characters by default. ``limit=None`` returns every match on v2, or raises at the request
    cap; the v1 route filters metadata after paging, so there it returns ``page`` at the largest page size.
    """
    v2_method = _compat.get_observations_v2_method(langfuse_client)
    if v2_method is not None:
        conditions, metadata_rest = _v2_metadata_conditions(metadata)
        # The parent id has no documented filter column. No caller combines it with metadata.
        query: dict[str, Any] = {
            "fields": V2_FULL_FIELDS,
            "expand_metadata": expand_metadata,
            "parent_observation_id": parent_observation_id,
        }
        if conditions:
            columns = (("name", name), ("userId", user_id), ("type", obs_type), ("traceId", trace_id))
            conditions += [{"type": "string", "column": column, "operator": "=", "value": value} for column, value in columns if value]
            bounds = ((">=", from_start_time), ("<", to_start_time))
            conditions += [
                {"type": "datetime", "column": "startTime", "operator": operator, "value": _v2_timestamp(bound)}
                for operator, bound in bounds
                if bound
            ]
            query["filters"] = conditions
        else:
            query.update(
                name=name,
                user_id=user_id,
                type=obs_type,
                trace_id=trace_id,
                from_start_time=from_start_time,
                to_start_time=to_start_time,
            )
        try:
            if limit is None:
                rows, next_cursor = _v2_collect(v2_method, limit=V2_MAX_LIMIT, **query), None
            else:
                rows, next_cursor = _v2_page(v2_method, page=page or 1, limit=limit or 50, **query)
        except Exception as exc:
            if not _route_missing(exc):
                raise
            logger.info(f"Observations API v2 not served (HTTP {getattr(exc, 'status_code', None)}); listing via the v1 route")
        else:
            v2_pagination: dict[str, Any] = {"next_page": (page or 1) + 1 if next_cursor else None}
            rows = [row for row in rows if not _is_virtual_trace_root(row)]
            if metadata:
                rows = [row for row in rows if _metadata_matches(row, metadata_rest)]
                v2_pagination["filtered_count"] = len(rows)
            return rows, v2_pagination

    list_method = _compat.get_observations_list_method(langfuse_client)
    if list_method is None:
        raise RuntimeError("Unsupported Langfuse client: no observation listing method available")
    method, mode = list_method

    list_kwargs: dict[str, Any] = {
        "limit": LEGACY_MAX_LIMIT if limit is None else limit or None,
        "name": name,
        "user_id": user_id,
        "type": obs_type,
        "trace_id": trace_id,
        "parent_observation_id": parent_observation_id,
        "from_start_time": from_start_time,
        "to_start_time": to_start_time,
    }

    if mode == "page":
        list_kwargs["page"] = page or None
    else:
        # v4 ObservationsV2 endpoint uses cursor-based pagination only. Page=1 maps to
        # an empty cursor (first page); higher page numbers cannot be honored without
        # walking, so surface a clear error rather than silently returning page=1.
        if page > 1:
            raise RuntimeError(
                "ERR_LANGFUSE_OBSERVATIONS_CURSOR_PAGE_UNSUPPORTED: "
                "Retry with page=1; this MCP schema cannot request page>1 unless the "
                "active Langfuse client exposes api.legacy.observations_v1 (page-based)."
            )

    list_kwargs = {k: v for k, v in list_kwargs.items() if v is not None}

    response = method(**list_kwargs)
    items, pagination = _extract_items_from_response(response)
    if mode == "page":
        pagination = {**pagination, "next_page": _error_scan_next(mode, pagination, page or 1)}

    if metadata:
        items = [item for item in items if _metadata_matches(item, metadata)]
        pagination = {**pagination, "filtered_count": len(items)}

    return items, pagination


def _get_observation(langfuse_client: Any, observation_id: str) -> Any:
    """Fetch a single observation via an ``id`` filter on Observations API v2.

    v2 has no single-observation getter. Where v2 is not served, precedence is
    v3 -> v4 legacy_v1 -> top-level shim.
    """
    v2_method = _compat.get_observations_v2_method(langfuse_client)
    if v2_method is not None:
        try:
            rows, _ = _v2_request(
                v2_method,
                cursor=None,
                limit=1,
                fields=V2_FULL_FIELDS,
                filters=[{"type": "string", "column": "id", "operator": "=", "value": observation_id}],
            )
        except Exception as exc:
            if not _route_missing(exc):
                raise
            logger.info(
                f"Observations API v2 not served (HTTP {getattr(exc, 'status_code', None)}); fetching the observation via the v1 route"
            )
        else:
            if rows:
                return rows[0]
            raise RuntimeError(f"ERR_LANGFUSE_OBSERVATION_NOT_FOUND: no observation with id {observation_id}")

    fetcher = _compat.get_observations_single_fetcher(langfuse_client)
    if fetcher is None:
        raise RuntimeError("Unsupported Langfuse client: no observation getter available")
    return fetcher(observation_id)


ERROR_SCAN_MAX_REQUESTS = 50
ERROR_SCAN_PAGE_SIZE = 100
_OBSERVATION_EXPAND_METADATA = "attributes,code.filepath,code.function,code.lineno,exception.type,exception.message,exception.stacktrace"
ERR_ERROR_SCAN_LIMIT = "ERR_LANGFUSE_ERROR_SCAN_LIMIT"


class ErrorScanLimitError(RuntimeError):
    """Raised when the shared error scan exhausts its request cap with more data remaining."""


def _error_scan_list_method(langfuse_client: Any) -> tuple[Callable[..., Any], str]:
    """Select the listing callable for the internal error scan.

    Prefers the cursor-based V2 endpoint (v3 ``api.observations_v_2`` or v4
    ``api.observations``); falls back to the page-based V1 route only when no cursor
    capability exists (or the endpoint answers 404/405). Auth errors, timeouts, and other
    failures propagate — never silently truncated.
    """
    api = getattr(langfuse_client, "api", None)
    if api is not None:
        # v3-style cursor namespace first (absent on v4, where cursor lives on api.observations).
        obs_v2 = getattr(api, "observations_v_2", None)
        cursor_method_v2 = getattr(obs_v2, "get_many", None) if obs_v2 is not None else None
        if cursor_method_v2 is not None and _compat.method_has_param(cursor_method_v2, "cursor") is True:
            return cursor_method_v2, "cursor"

        observations = getattr(api, "observations", None)
        cursor_method = getattr(observations, "get_many", None) if observations is not None else None
        if cursor_method is not None and _compat.method_has_param(cursor_method, "cursor") is True:
            return cursor_method, "cursor"

        legacy = getattr(api, "legacy", None)
        legacy_v1 = getattr(legacy, "observations_v1", None) if legacy is not None else None
        page_method = getattr(legacy_v1, "get_many", None) if legacy_v1 is not None else None
        if page_method is not None and _compat.method_has_param(page_method, "page") is True:
            return page_method, "page"

    page_shim = _compat.get_observations_list_method(langfuse_client)
    if page_shim is None:
        raise RuntimeError("Unsupported Langfuse client: no observation listing method available")
    return page_shim


def _error_scan_page_fallback(langfuse_client: Any, cursor_method: Callable[..., Any]) -> Callable[..., Any] | None:
    """Resolve a confirmed page-mode listing route for cursor->page fallback, or None.

    The cursor method itself may BE the page-capable surface on some SDK shapes, so it is
    excluded from the candidates. Order matches ``get_observations_list_method`` page
    precedence: v3 ``api.observations.get_many`` (page), then v4 ``legacy.observations_v1``.
    """
    api = getattr(langfuse_client, "api", None)
    candidates: list[Callable[..., Any]] = []
    if api is not None:
        observations = getattr(api, "observations", None)
        get_many = getattr(observations, "get_many", None) if observations is not None else None
        if get_many is not None:
            candidates.append(get_many)
        legacy = getattr(api, "legacy", None)
        legacy_v1 = getattr(legacy, "observations_v1", None) if legacy is not None else None
        legacy_get_many = getattr(legacy_v1, "get_many", None) if legacy_v1 is not None else None
        if legacy_get_many is not None:
            candidates.append(legacy_get_many)
    for candidate in candidates:
        if candidate == cursor_method:
            continue
        if _compat.method_has_param(candidate, "page") is True:
            return candidate
    return None


def _error_scan_request(
    method: Callable[..., Any],
    mode: str,
    *,
    from_start_time: datetime | None,
    to_start_time: datetime | None,
    trace_id: str | None,
    cursor_or_page: Any,
) -> tuple[list[Any], dict[str, Any]]:
    """Issue one scan request and normalize the response.

    Requests core/basic/metadata field groups plus metadata expansion of the known
    top-level keys when the endpoint supports ``fields``/``expand_metadata`` (V2).
    """
    kwargs: dict[str, Any] = {}
    if from_start_time is not None:
        kwargs["from_start_time"] = from_start_time
    if to_start_time is not None:
        kwargs["to_start_time"] = to_start_time
    if trace_id is not None:
        kwargs["trace_id"] = trace_id

    if mode == "cursor":
        kwargs["limit"] = ERROR_SCAN_PAGE_SIZE
        kwargs["cursor"] = cursor_or_page
        if _compat.method_has_param(method, "fields") is True:
            kwargs["fields"] = "core,basic,metadata"
        if _compat.method_has_param(method, "expand_metadata") is True:
            kwargs["expand_metadata"] = _OBSERVATION_EXPAND_METADATA
        elif _compat.method_has_param(method, "request_options") is True:
            # SDK 3.11.2's V2 cursor route has fields but no first-class expand_metadata
            # parameter; its transport merges request_options.additional_query_parameters
            # into the query string, so forward expandMetadata explicitly rather than
            # silently scanning with truncated metadata.
            kwargs["request_options"] = {"additional_query_parameters": {"expandMetadata": _OBSERVATION_EXPAND_METADATA}}
    else:
        kwargs["limit"] = ERROR_SCAN_PAGE_SIZE
        kwargs["page"] = cursor_or_page

    # Strict server-side level filter in BOTH modes; observation type omitted (scan all types).
    if _compat.method_has_param(method, "level") is True:
        kwargs["level"] = "ERROR"

    response = method(**{k: v for k, v in kwargs.items() if v is not None})
    return _extract_items_from_response(response)


def _error_scan_next(
    mode: str,
    pagination: dict[str, Any],
    cursor_or_page: Any,
) -> Any | None:
    """Return the next cursor/page token, or None when pagination is exhausted."""
    if mode == "cursor":
        next_cursor = pagination.get("cursor")
        return next_cursor if isinstance(next_cursor, str) and next_cursor else None
    next_page = pagination.get("next_page")
    if isinstance(next_page, int) and next_page > cursor_or_page:
        return next_page
    total_pages = pagination.get("total_pages", pagination.get("totalPages"))
    if isinstance(total_pages, int) and cursor_or_page < total_pages:
        return cursor_or_page + 1
    return None


def _scan_error_observations(
    langfuse_client: Any,
    *,
    from_start_time: datetime | None,
    to_start_time: datetime | None,
    trace_id: str | None = None,
) -> list[dict[str, Any]]:
    """Shared complete scan of ERROR observations across all observation types.

    Walks every page (cursor or page mode) within the frozen ``from_start_time`` /
    ``to_start_time`` window, deduplicates by ``(trace_id, observation_id)`` and returns
    normalized observation dicts for observations whose ``level == "ERROR"`` (validated
    client-side even when the server pre-filters).

    Raises:
        ErrorScanLimitError: when ERROR_SCAN_MAX_REQUESTS requests are exhausted while
            pagination still promises more data. No partial results are returned.
    """
    method, mode = _error_scan_list_method(langfuse_client)

    seen: set[tuple[str | None, str | None]] = set()
    error_observations: list[dict[str, Any]] = []
    cursor_or_page: Any = None if mode == "cursor" else 1

    for _ in range(ERROR_SCAN_MAX_REQUESTS):
        try:
            items, pagination = _error_scan_request(
                method,
                mode,
                from_start_time=from_start_time,
                to_start_time=to_start_time,
                trace_id=trace_id,
                cursor_or_page=cursor_or_page,
            )
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if mode == "cursor" and status in (404, 405):
                # Switch only to a CONFIRMED page-mode route (signature-verified page
                # candidate, resolved independently of the cursor choice so a v3 cursor
                # client can fall back to v3's page route). If none exists, propagate the
                # original error. No repeated cursor fallback.
                page_fallback = _error_scan_page_fallback(langfuse_client, method)
                if page_fallback is not None:
                    method, mode = page_fallback, "page"
                    cursor_or_page = 1
                    continue
            raise

        for item in items:
            obs = _normalize_observation_envelope(_normalize_v2_row(item) if mode == "cursor" else _sdk_object_to_python(item))
            if not isinstance(obs, dict):
                continue
            if mode == "cursor" and _is_virtual_trace_root(obs):
                continue
            if obs.get("level") != "ERROR":
                continue
            identity = (obs.get("trace_id"), obs.get("id"))
            if identity in seen:
                continue
            seen.add(identity)
            error_observations.append(obs)

        next_token = _error_scan_next(mode, pagination, cursor_or_page)
        if next_token is None:
            return error_observations
        cursor_or_page = next_token

    raise ErrorScanLimitError(
        f"{ERR_ERROR_SCAN_LIMIT}: the error scan stopped after {ERROR_SCAN_MAX_REQUESTS} pages of "
        f"{ERROR_SCAN_PAGE_SIZE} observations and more data remains. Narrow the age window or filter "
        "by trace_id and retry."
    )


def _scan_recent_error_observations(langfuse_client: Any, age: int) -> tuple[list[dict[str, Any]], datetime, datetime]:
    """Scan errors using the same frozen lookback window for exception tools."""
    to_timestamp = datetime.now(timezone.utc)
    from_timestamp = to_timestamp - timedelta(minutes=age)
    observations = _scan_error_observations(langfuse_client, from_start_time=from_timestamp, to_start_time=to_timestamp)
    return observations, from_timestamp, to_timestamp


STRING_METADATA_KEYS = frozenset(
    {
        "code.filepath",
        "code.function",
        "exception.type",
        "exception.message",
        "exception.stacktrace",
    }
)
INTEGER_METADATA_KEYS = frozenset({"code.lineno"})


def _metadata_value(observation: dict[str, Any], key: str) -> Any:
    """Read a recorded metadata value; TOP-LEVEL KEY PRESENCE takes precedence over copied span attributes.

    If ``key`` is present in the top-level metadata dict, that location is selected and its
    value validated (a recorded null/empty/incorrectly-typed top-level value yields None —
    it never falls through to attributes). Otherwise the value is read from
    ``metadata.attributes``. String fields (code.filepath/function, exception.type/message/
    stacktrace) accept recorded strings only; code.lineno additionally accepts a recorded
    integer (bool excluded) or its string form. Values are never parsed or stringified.
    Returns None when the selected location is absent or invalid.
    """
    metadata = observation.get("metadata")
    if not isinstance(metadata, dict):
        return None

    def _acceptable(value: Any) -> bool:
        if isinstance(value, str) and value != "":
            return True
        return key in INTEGER_METADATA_KEYS and isinstance(value, int) and not isinstance(value, bool)

    if key in metadata:
        value = metadata.get(key)
        return value if _acceptable(value) else None

    attributes = metadata.get("attributes")
    if isinstance(attributes, dict) and key in attributes:
        nested = attributes.get(key)
        return nested if _acceptable(nested) else None
    return None


def _error_record(observation: dict[str, Any], *, include_filepath: bool = False) -> dict[str, Any]:
    """Build a normalized exception detail record from a scanned ERROR observation.

    Recorded fields only: absent values are null, never invented. Legacy event keys are
    kept (always null) so consumers see no silent key removal.
    """
    record: dict[str, Any] = {
        "observation_id": observation.get("id"),
        "trace_id": observation.get("trace_id"),
        "timestamp": observation.get("start_time"),
        "exception_type": _metadata_value(observation, "exception.type"),
        "exception_message": _metadata_value(observation, "exception.message"),
        "exception_stacktrace": _metadata_value(observation, "exception.stacktrace"),
        "function": _metadata_value(observation, "code.function"),
        "line_number": _metadata_value(observation, "code.lineno"),
        "level": observation.get("level"),
        "observation_type": observation.get("type"),
        "status_message": observation.get("status_message"),
        "event_id": None,
        "event_name": None,
    }
    if include_filepath:
        record["filepath"] = _metadata_value(observation, "code.filepath")
        record["observation_name"] = observation.get("name")
    return record


def _route_decision_metadata_filter(
    *,
    decision_id: str | None = None,
    session_id: str | None = None,
    router_name: str | None = None,
    provider: str | None = None,
    capability_id: str | None = None,
    execution_type: str | None = None,
    callable: bool | None = None,
) -> dict[str, Any]:
    """Build the stable metadata query for generic route-decision observations."""
    filters: dict[str, Any] = {"schema_version": ROUTE_DECISION_SCHEMA_VERSION}
    optional_filters = {
        "decision_id": _normalize_field_default(decision_id),
        "session_id": _normalize_field_default(session_id),
        "router_name": _normalize_field_default(router_name),
        "provider": _normalize_field_default(provider),
        "capability_id": _normalize_field_default(capability_id),
        "execution_type": _normalize_field_default(execution_type),
        "callable": _normalize_field_default(callable),
    }
    filters.update({key: value for key, value in optional_filters.items() if value is not None})
    return filters


def _route_decision_from_observation(observation: Any) -> dict[str, Any]:
    """Return a router-neutral route-decision record from a Langfuse observation."""
    obs = _sdk_object_to_python(observation)
    metadata = obs.get("metadata") or {}

    return {
        "observation_id": obs.get("id"),
        "trace_id": obs.get("trace_id") or obs.get("traceId"),
        "parent_observation_id": obs.get("parent_observation_id") or obs.get("parentObservationId"),
        "name": obs.get("name"),
        "type": obs.get("type"),
        "start_time": obs.get("start_time") or obs.get("startTime"),
        "end_time": obs.get("end_time") or obs.get("endTime"),
        "schema_version": metadata.get("schema_version"),
        "decision_id": metadata.get("decision_id"),
        "session_id": metadata.get("session_id"),
        "router_name": metadata.get("router_name"),
        "router_version": metadata.get("router_version"),
        "policy_version": metadata.get("policy_version"),
        "decision_method": metadata.get("decision_method"),
        "capability_id": metadata.get("capability_id"),
        "provider": metadata.get("provider"),
        "execution_type": metadata.get("execution_type"),
        "callable": metadata.get("callable"),
        "selected_tool": metadata.get("selected_tool"),
        "confidence": metadata.get("confidence"),
        "latency_ms": metadata.get("latency_ms"),
        "candidate_count": metadata.get("candidate_count"),
        "reason_codes": metadata.get("reason_codes"),
        "top_candidates": metadata.get("top_candidates"),
        "feedback_expected": metadata.get("feedback_expected"),
        "metadata": metadata,
    }


def _confidence_value(decision: dict[str, Any]) -> float | None:
    """Return confidence as a float when it is numeric."""
    value = decision.get("confidence")
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _count_by_key(decisions: list[dict[str, Any]], key: str) -> dict[str, int]:
    """Count route decisions by a scalar key, preserving an explicit unknown bucket."""
    counts = Counter(str(decision.get(key) if decision.get(key) is not None else "unknown") for decision in decisions)
    return dict(counts)


def _trace_scores_v3(scores_method: Callable[..., Any], trace_id: str) -> list[Any] | None:
    """Return a trace's scores from Scores API v3, or None when the read fails.

    Best effort: the trace itself is already assembled, so a failed score read leaves the
    ``scores`` key out rather than failing the whole call.
    """
    scores: list[Any] = []
    cursor: str | None = None
    try:
        for _ in range(V2_SCAN_MAX_REQUESTS):
            rows, cursor = _scores_v3_request(
                scores_method, cursor=cursor, limit=SCORES_V3_MAX_LIMIT, fields=SCORES_V3_FIELDS, trace_id=trace_id
            )
            scores.extend(rows)
            if cursor is None:
                return scores
    except Exception as exc:  # the trace is already assembled; scores are an addition
        logger.warning(f"Could not read scores for trace {trace_id} via Scores API v3: {exc}")
        return None
    logger.warning(f"Stopped reading scores for trace {trace_id} after {V2_SCAN_MAX_REQUESTS} requests")
    return None


def _get_trace_v2(langfuse_client: Any, method: Callable[..., Any], trace_id: str, include_observations: bool) -> dict[str, Any]:
    """Rebuild a trace from its Observations API v2 rows.

    One listing by ``trace_id`` supplies every observation (with IO only when observations
    were asked for) plus their costs; without observations, the root's IO and metadata come
    from a second, single-row request. ``total_cost`` sums the observations' costs, and
    ``scores`` comes from Scores API v3 when the SDK has it (4.8.1+).
    """
    rows = _v2_collect(
        method,
        trace_id=trace_id,
        limit=V2_MAX_LIMIT,
        fields=V2_FULL_FIELDS if include_observations else V2_TRACE_COST_FIELDS,
        timeout_seconds=TRACE_GET_TIMEOUT_SECONDS,
    )
    if not rows:
        raise RuntimeError(f"ERR_LANGFUSE_TRACE_NOT_FOUND: no observations found for trace {trace_id}")

    root = _v2_root(rows)
    if not include_observations:
        detail, _ = _v2_request(
            method,
            cursor=None,
            limit=1,
            fields=V2_TRACE_ROOT_FIELDS,
            timeout_seconds=TRACE_GET_TIMEOUT_SECONDS,
            filters=[
                {"type": "string", "column": "id", "operator": "=", "value": root.get("id")},
                {"type": "string", "column": "traceId", "operator": "=", "value": trace_id},
            ],
        )
        if detail and isinstance(detail[0], dict):
            root = {**root, **detail[0]}

    trace = _trace_from_v2_root(root, trace_id=trace_id)
    costs = [cost for cost in (_as_number(row.get("total_cost")) for row in rows) if cost is not None]
    trace["total_cost"] = sum(costs) if costs else None
    if include_observations:
        trace["observations"] = [row for row in rows if not _is_virtual_trace_root(row)]

    scores_method = _compat.get_scores_v3_method(langfuse_client)
    if scores_method is not None:
        scores = _trace_scores_v3(scores_method, trace_id)
        if scores is not None:
            trace["scores"] = scores
    return trace


def _get_trace(langfuse_client: Any, trace_id: str, include_observations: bool) -> Any:
    """Fetch a single trace handling SDK version differences.

    Observations API v2 is tried first (``_get_trace_v2``). The rest of this docstring covers
    the ``GET /traces/{id}`` fallback for servers that do not serve v2.

    The public ``GET /traces/{id}`` endpoint returns every field group by default
    (``core,io,scores,observations,metrics``). For a trace with many observations
    that means pulling each observation together with its full input/output — often
    megabytes — even when the caller only wants an overview. That payload is the
    main cause of read timeouts on this tool.

    The endpoint supports a ``fields`` query param, but the supported SDK floor
    does not expose it as a first-class ``trace.get()`` argument. We pass it through
    ``request_options.additional_query_parameters`` instead: drop the
    ``observations`` field group unless observations were explicitly asked for,
    which skips the expensive per-observation IO entirely. We also raise the
    per-request read timeout via the same request options.

    Falls back to a plain ``get()`` for older SDKs whose ``trace.get()`` predates
    ``request_options`` entirely.
    """
    v2_method = _compat.get_observations_v2_method(langfuse_client)
    if v2_method is not None:
        try:
            return _get_trace_v2(langfuse_client, v2_method, trace_id, include_observations)
        except Exception as exc:
            if not _route_missing(exc):
                raise
            logger.info(
                f"Observations API v2 not served (HTTP {getattr(exc, 'status_code', None)}); fetching the trace via GET /traces/{{id}}"
            )

    if not hasattr(langfuse_client, "api") or not hasattr(langfuse_client.api, "trace"):
        raise RuntimeError("Unsupported Langfuse client: no trace getter available")

    # Note: the endpoint has no "observations without IO" mode — including the
    # observations group always brings their full IO — so we toggle the whole group.
    fields = "core,io,scores,observations,metrics" if include_observations else "core,io,scores,metrics"
    request_options = {
        "additional_query_parameters": {"fields": fields},
        "timeout_in_seconds": TRACE_GET_TIMEOUT_SECONDS,
    }
    trace_get = _legacy_route(langfuse_client, "trace.get")
    try:
        return trace_get(trace_id=trace_id, request_options=request_options)
    except TypeError:
        # Older SDK without request_options support: fall back to a plain get().
        return trace_get(trace_id=trace_id)


def _timestamp_range(traces: list[dict[str, Any]]) -> tuple[Any, Any]:
    """Return the earliest and latest trace timestamps, or ``(None, None)`` when no trace has one."""
    timestamps = sorted((trace["timestamp"] for trace in traces if trace.get("timestamp")), key=_datetime_sort_key)
    return (timestamps[0], timestamps[-1]) if timestamps else (None, None)


def _list_sessions_v2(method: Callable[..., Any], *, limit: int, page: int, from_timestamp: datetime) -> tuple[list[Any], dict[str, Any]]:
    """List sessions by grouping the window's root observations by ``sessionId``.

    v4 has no session object. Rows arrive newest first, so each session's first row gives
    its most recent trace start (``last_trace_at``); sessions are ordered by it. Scanning
    stops once one session past the requested page is seen, and raises at the request cap
    instead of returning an incomplete page.
    """
    filters: list[dict[str, Any]] = [
        {"type": "boolean", "column": "isRootObservation", "operator": "=", "value": True},
        {"type": "datetime", "column": "startTime", "operator": ">=", "value": _v2_timestamp(from_timestamp)},
        # The server rejects a null-type condition without value "" (HTTP 400), despite the SDK docs.
        {"type": "null", "column": "sessionId", "operator": "is not null", "value": ""},
    ]
    wanted = page * limit + 1
    sessions: dict[str, dict[str, Any]] = {}
    cursor: str | None = None
    for _ in range(V2_SCAN_MAX_REQUESTS):
        rows, cursor = _v2_request(method, cursor=cursor, limit=V2_MAX_LIMIT, fields=V2_SESSION_FIELDS, filters=filters)
        for row in rows:
            session_id = row.get("session_id") if isinstance(row, dict) else None
            if not session_id or session_id in sessions:
                continue
            sessions[session_id] = {
                "id": session_id,
                "last_trace_at": row.get("start_time"),
                "user_id": row.get("user_id") or None,
                "environment": row.get("environment"),
                "project_id": row.get("project_id"),
            }
        if len(sessions) >= wanted or cursor is None:
            break
    else:
        raise RuntimeError(
            f"{ERR_V2_SCAN_LIMIT}: stopped after {V2_SCAN_MAX_REQUESTS} requests before reaching page {page}. "
            "Narrow the age window and retry."
        )

    ordered = list(sessions.values())
    start = (page - 1) * limit
    return ordered[start : start + limit], {"next_page": page + 1 if len(ordered) > start + limit else None}


def _list_sessions(
    langfuse_client: Any,
    *,
    limit: int,
    page: int,
    from_timestamp: datetime,
) -> tuple[list[Any], dict[str, Any]]:
    """Fetch sessions via Observations API v2, falling back to ``GET /sessions`` where v2 is not served."""
    v2_method = _compat.get_observations_v2_method(langfuse_client)
    if v2_method is not None:
        try:
            return _list_sessions_v2(v2_method, limit=limit or 50, page=page or 1, from_timestamp=from_timestamp)
        except Exception as exc:
            if not _route_missing(exc):
                raise
            logger.info(f"Observations API v2 not served (HTTP {getattr(exc, 'status_code', None)}); listing sessions via GET /sessions")

    if not hasattr(langfuse_client, "api") or not hasattr(langfuse_client.api, "sessions"):
        raise RuntimeError("Unsupported Langfuse client: no session listing method available")

    list_kwargs: dict[str, Any] = {
        "limit": limit or None,
        "page": page or None,
        "from_timestamp": from_timestamp,
    }
    list_kwargs = {k: v for k, v in list_kwargs.items() if v is not None}

    response = _legacy_route(langfuse_client, "sessions.list")(**list_kwargs)
    return _extract_items_from_response(response)


def truncate_large_strings(
    obj: Any,
    max_length: int = MAX_FIELD_LENGTH,
    max_response_size: int = MAX_RESPONSE_SIZE,
    path: str = "",
    current_size: int = 0,
    truncation_level: int = 0,
) -> tuple[Any, int]:
    """Recursively process an object and truncate large string values with intelligent list handling.

    Args:
        obj: The object to process (dict, list, string, etc.)
        max_length: Maximum length for string values
        max_response_size: Maximum total response size in characters
        path: Current path in the object (for nested objects)
        current_size: Current size of the processed object
        truncation_level: Level of truncation to apply (0=normal, 1=aggressive, 2=minimal)

    Returns:
        Tuple of (processed object, size of processed object)
    """
    # Calculate adjusted max_length based on truncation level
    adjusted_max_length = max_length
    if truncation_level == 1:
        # More aggressive truncation for level 1
        adjusted_max_length = max(50, max_length // 2)
    elif truncation_level == 2:
        # Minimal representation for level 2 (extreme truncation)
        adjusted_max_length = max(20, max_length // 5)

    # Essential strings keep the base limit even at aggressive truncation levels.
    essential_string = isinstance(obj, str) and path.rsplit(".", 1)[-1] in ESSENTIAL_FIELDS
    if current_size > max_response_size * 1.5 and not essential_string and not isinstance(obj, (dict, list)):
        return "[TRUNCATED]", len("[TRUNCATED]")

    # Handle different types
    if isinstance(obj, dict):
        result = {}
        result_size = 2  # Count braces

        # First pass: always process essential fields first
        for key in list(obj.keys()):
            if key in ESSENTIAL_FIELDS:
                processed_value, value_size = truncate_large_strings(
                    obj[key],
                    max_length,
                    max_response_size,
                    f"{path}.{key}" if path else key,
                    current_size + result_size,
                    truncation_level,
                )
                result[key] = processed_value
                result_size += len(str(key)) + 2 + value_size  # key + colon + value size

        # Second pass: process known large fields next
        if truncation_level < 2:  # Skip detailed content at highest truncation level
            for key in list(obj.keys()):
                lower_key = key.lower()
                if lower_key in LOWER_LARGE_FIELDS or any(field in lower_key for field in LOWER_LARGE_FIELDS):
                    if key not in result:  # Skip if already processed
                        value = obj[key]
                        if isinstance(value, str) and len(value) > adjusted_max_length:
                            # For stacktraces, keep first and last few lines
                            if "stack" in key.lower() and "\n" in value:
                                lines = value.split("\n")
                                if len(lines) > 6:
                                    # Keep first 3 and last 3 lines for context
                                    truncated_stack = "\n".join(lines[:3] + ["..."] + lines[-3:])
                                    result[key] = truncated_stack
                                    logger.debug(f"Truncated stack in {path}.{key} from {len(lines)} lines to 7 lines")
                                    result_size += len(str(key)) + 2 + len(truncated_stack)
                                else:
                                    result[key] = value
                                    result_size += len(str(key)) + 2 + len(value)
                            else:
                                # For other large text fields, regular truncation
                                result[key] = value[:adjusted_max_length] + TRUNCATE_SUFFIX
                                logger.debug(f"Truncated field {path}.{key} from {len(value)} to {adjusted_max_length} chars")
                                result_size += len(str(key)) + 2 + adjusted_max_length + len(TRUNCATE_SUFFIX)
                        else:
                            processed_value, value_size = truncate_large_strings(
                                value,
                                max_length,
                                max_response_size,
                                f"{path}.{key}" if path else key,
                                current_size + result_size,
                                truncation_level,
                            )
                            result[key] = processed_value
                            result_size += len(str(key)) + 2 + value_size

        # Final pass: process remaining fields if we have size budget remaining
        remaining_fields = [k for k in obj if k not in result]

        # Skip non-essential fields at highest truncation level
        if truncation_level >= 2 and len(remaining_fields) > 0:
            rows = [
                f"{len(obj[key])} {key}"
                for key in remaining_fields
                if isinstance(obj[key], list) and obj[key] and isinstance(obj[key][0], dict)
            ]
            result["_note"] = f"{len(remaining_fields)} non-essential fields omitted" + (f", including {', '.join(rows)}" if rows else "")
            result_size += len("_note") + 2 + len(result["_note"])
        else:
            for key in remaining_fields:
                # Skip if we're approaching max size and apply more aggressive truncation
                if current_size + result_size > max_response_size * 0.9:
                    # Instead of breaking, increase truncation level for remaining fields
                    next_truncation_level = min(2, truncation_level + 1)
                    if next_truncation_level > truncation_level:
                        result["_truncation_note"] = "Response truncated due to size constraints"
                        result_size += len("_truncation_note") + 2 + len(result["_truncation_note"])

                processed_value, value_size = truncate_large_strings(
                    obj[key],
                    max_length,
                    max_response_size,
                    f"{path}.{key}" if path else key,
                    current_size + result_size,
                    min(2, truncation_level + (1 if current_size + result_size > max_response_size * 0.7 else 0)),
                )
                result[key] = processed_value
                result_size += len(str(key)) + 2 + value_size

        return result, result_size

    elif isinstance(obj, list):
        result = []
        result_size = 2  # Count brackets

        # Special handling for empty lists
        if not obj:
            return [], 2

        # Sample each level before choosing a list-wide strategy. A level-0 sample
        # cannot predict the size after non-essential fields are dropped at level 2.
        target_truncation_level = truncation_level
        while True:
            _, sample_size = truncate_large_strings(
                obj[0], max_length, max_response_size, f"{path}[0]", current_size + result_size, target_truncation_level
            )
            estimated_total_size = sample_size * len(obj)
            if estimated_total_size <= max_response_size * 0.8 or target_truncation_level == 2:
                break
            target_truncation_level += 1

        # If even at max truncation we'd exceed size, we need to limit the number of items
        will_need_item_limit = False
        if target_truncation_level == 2 and estimated_total_size > max_response_size * 0.8:
            will_need_item_limit = True
            max_items = max(5, int(max_response_size * 0.8 / (sample_size or 100)))
        else:
            max_items = len(obj)

        # Process items with appropriate truncation level
        for i, item in enumerate(obj):
            if will_need_item_limit and i >= max_items:
                result.append({"_note": f"List truncated, {len(obj) - i} of {len(obj)} items omitted due to size constraints"})
                result_size += 2 + len(result[-1]["_note"])
                break

            item_truncation_level = target_truncation_level
            # Apply even more aggressive truncation as we approach the limit
            if current_size + result_size > max_response_size * 0.8:
                item_truncation_level = 2

            processed_item, item_size = truncate_large_strings(
                item, max_length, max_response_size, f"{path}[{i}]", current_size + result_size, item_truncation_level
            )
            result.append(processed_item)
            result_size += item_size
            if i < len(obj) - 1:
                result_size += 1  # Count comma

        return result, result_size

    elif isinstance(obj, str):
        # String truncation strategy based on truncation level
        string_limit = max_length if essential_string else adjusted_max_length
        if len(obj) <= string_limit:
            return obj, len(obj)

        # Special handling for stacktraces at normal truncation level
        if truncation_level == 0 and ("stacktrace" in path.lower() or "stack" in path.lower()) and "\n" in obj:
            lines = obj.split("\n")
            if len(lines) > 6:
                # Keep first 3 and last 3 lines for context at normal level
                truncated = "\n".join(lines[:3] + ["..."] + lines[-3:])
                return truncated, len(truncated)

        # Regular string truncation with adjusted max length
        if len(obj) > string_limit:
            truncated = obj[:string_limit] + TRUNCATE_SUFFIX
            return truncated, len(truncated)

        return obj, len(obj)

    else:
        # For other types (int, float, bool, None), return as is
        return obj, len(str(obj))


def process_compact_data(data: Any) -> Any:
    """Process response data to truncate large values while preserving list item counts.

    Args:
        data: The response data to process

    Returns:
        Processed data with large values truncated
    """
    processed_data, size = truncate_large_strings(data, truncation_level=0)
    logger.debug(f"Processed response data: processed size {size} chars")
    return processed_data


def serialize_full_json_string(data: Any) -> str:
    """Serialize data to a full JSON string without truncation.

    Args:
        data: The full data to serialize

    Returns:
        JSON string representation of the data
    """
    try:
        # Use default=str to handle datetime and other non-serializable objects
        return json.dumps(data, default=str)
    except Exception as e:
        logger.error(f"Error serializing to full JSON string: {str(e)}")
        return json.dumps({"error": f"Failed to serialize response: {str(e)}"})


def save_full_data_to_file(data: Any, base_filename_prefix: str, state: "MCPState") -> dict[str, Any]:
    """Save full data to a JSON file in the configured dump directory.

    Args:
        data: The full data to save
        base_filename_prefix: Prefix for the filename (e.g., "trace_123")
        state: MCPState with dump_dir configuration

    Returns:
        Dictionary with status information about the file save operation
    """
    if not state.dump_dir:
        logger.warning("Cannot save full data: dump_dir not configured")
        return {"status": "error", "message": "Dump directory not configured. Use --dump-dir CLI argument.", "file_path": None}

    # Sanitize the filename prefix
    safe_prefix = "".join(c for c in base_filename_prefix if c.isalnum() or c in "_-.")
    if not safe_prefix:
        safe_prefix = "langfuse_data"

    # Generate a unique filename with timestamp
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    filename = f"{safe_prefix}_{timestamp}.json"
    filepath = os.path.join(state.dump_dir, filename)

    try:
        # Ensure the directory exists (extra safety check)
        os.makedirs(state.dump_dir, exist_ok=True)

        # Serialize the data with pretty-printing for better readability
        json_str = json.dumps(data, default=str, indent=2)

        # Never overwrite: a parallel call, maybe for another project, can hold the same timestamp
        with open(filepath, "x", encoding="utf-8") as f:
            f.write(json_str)

        logger.info(f"Full data saved to {filepath}")
        return {"status": "success", "message": "Full data saved successfully.", "file_path": filepath}
    except Exception as e:
        logger.error(f"Error saving full data to file: {str(e)}")
        return {"status": "error", "message": f"Failed to save full data: {str(e)}", "file_path": None}


def process_data_with_mode(
    data: Any,
    output_mode: OUTPUT_MODE_LITERAL | OutputMode,
    base_filename_prefix: str,
    state: "MCPState",
) -> tuple[Any, dict[str, Any] | None]:
    """Process data according to the specified output mode.

    Args:
        data: The raw data to process
        output_mode: The output mode to use
        base_filename_prefix: Prefix for filename when using full_json_file mode
        state: MCPState with configuration

    Returns:
        Tuple of (processed data, optional metadata additions)
    """
    mode = _ensure_output_mode(output_mode)

    if mode == OutputMode.COMPACT:
        compact_data = process_compact_data(data)
        if compact_data == data:
            return compact_data, None
        return compact_data, {
            "truncated": "Compact output shortened or omitted some values. "
            "Use output_mode='full_json_string' or 'full_json_file' to get them in full."
        }

    if mode == OutputMode.FULL_JSON_STRING:
        return serialize_full_json_string(data), None

    if mode == OutputMode.FULL_JSON_FILE:
        # Process a compact version of the data
        compact_data = process_compact_data(data)

        # Save the full data to a file
        save_info = save_full_data_to_file(data, base_filename_prefix, state)

        file_meta = {
            "file_path": save_info.get("file_path"),
            "file_info": save_info,
        }
        if save_info.get("status") == "success" and save_info.get("file_path"):
            file_meta["message"] = "Full response saved to file."

        return compact_data, file_meta

    # Fallback
    logger.warning(f"Unknown output mode: {output_mode}, defaulting to compact mode")
    return process_compact_data(data), None


_MAX_PROJECT_CLIENTS = 32  # Maximum number of per-request Langfuse clients to cache.
# Tool calls run on several threads. The lock also covers client creation, because the SDK's own registry is process-wide.
_project_clients_lock = Lock()


class _BoundedClientCache(LRUCache):
    """LRU cache for Langfuse clients that flushes and shuts down evicted entries.

    When the cache is full and a new client must be inserted, ``cachetools``
    calls :meth:`popitem` to evict the least-recently-used entry before
    inserting the new one.  We override that hook to cleanly close the evicted
    ``Langfuse`` client so file-handles and background threads are not leaked.
    A call that still uses the evicted client can finish.
    """

    def popitem(self) -> tuple[tuple[str, str], "Langfuse"]:
        """Remove the LRU client, flush and shut it down, then return the pair."""
        key, client = super().popitem()
        try:
            _compat.close_sdk_client(client)
            _compat.forget_sdk_client(key[0])
        except Exception as exc:  # pragma: no cover
            logger.warning("Error closing evicted Langfuse client for key=%s…: %s", key[0][:8], exc)
        return key, client


@dataclass
class MCPState:
    """State object passed from lifespan context to tools.

    Contains the Langfuse client instance and various caches used to optimize
    performance when querying and filtering observations and exceptions.
    """

    langfuse_client: Langfuse | None
    host: str = "https://cloud.langfuse.com"
    timeout: int = 30
    # Per-request project clients keyed by (public_key, secret_key); bounded to prevent
    # unbounded growth from arbitrary caller-supplied header pairs.
    project_clients: _BoundedClientCache = field(default_factory=lambda: _BoundedClientCache(maxsize=_MAX_PROJECT_CLIENTS))
    # LRU caches for efficient exception lookup
    observation_cache: LRUCache = field(
        default_factory=lambda: LRUCache(maxsize=100), metadata={"description": "Cache for observations to reduce API calls"}
    )
    file_to_observations_map: LRUCache = field(
        default_factory=lambda: LRUCache(maxsize=100), metadata={"description": "Mapping of file paths to observation IDs"}
    )
    exception_type_map: LRUCache = field(
        default_factory=lambda: LRUCache(maxsize=100), metadata={"description": "Mapping of exception types to observation IDs"}
    )
    exceptions_by_filepath: LRUCache = field(
        default_factory=lambda: LRUCache(maxsize=100), metadata={"description": "Mapping of file paths to exception details"}
    )
    dump_dir: str | None = field(
        default=None, metadata={"description": "Directory to save full JSON dumps when 'output_mode' is 'full_json_file'"}
    )
    default_output_mode: OutputMode = field(
        default=OutputMode.COMPACT,
        metadata={"description": "Default output_mode applied to MCP tool schemas and runtime fallbacks"},
    )


def _parse_basic_auth(header: str) -> tuple[str, str]:
    """Parse an ``Authorization: Basic`` header into ``(public_key, secret_key)``.

    Raises ``ValueError`` on any malformed input so callers fail closed.
    The secret_key never appears in error messages or logs.

    Args:
        header: Raw value of the Authorization HTTP header.

    Returns:
        Tuple of (public_key, secret_key).
    """
    scheme, _, credentials = header.partition(" ")
    if scheme.lower() != "basic":
        raise ValueError("Unsupported Authorization scheme; expected 'Basic'.")
    if not credentials.strip():
        raise ValueError("Authorization header is missing credentials.")
    try:
        decoded = base64.b64decode(credentials.strip().encode()).decode("utf-8")
    except Exception:
        raise ValueError("Authorization credentials are not valid base64.")
    if ":" not in decoded:
        raise ValueError("Authorization credentials must be base64(public_key:secret_key).")
    public_key, secret_key = decoded.split(":", 1)
    if not public_key:
        raise ValueError("public_key in Authorization credentials is empty.")
    if not secret_key:
        raise ValueError("secret_key in Authorization credentials is empty.")
    return public_key, secret_key


def _create_client(public_key: str, secret_key: str, host: str, timeout: int) -> Langfuse:
    """Create a client that sends exactly these credentials and records no traces of its own."""
    init_params = inspect.signature(Langfuse.__init__).parameters
    langfuse_kwargs: dict[str, Any] = {
        "public_key": public_key,
        "secret_key": secret_key,
        "host": host,
        "debug": False,
        # Disable background batching: clients must not accumulate events between MCP tool calls.
        "flush_at": 0,
        "flush_interval": None,
    }
    if "timeout" in init_params:
        langfuse_kwargs["timeout"] = timeout
    if "tracing_enabled" in init_params:
        langfuse_kwargs["tracing_enabled"] = False
    _compat.forget_sdk_client(public_key)
    return Langfuse(**langfuse_kwargs)


def _resolve_client(state: "MCPState", ctx: Context) -> Langfuse:
    """Resolve a Langfuse client from an HTTP Authorization header or fall back to the default.

    Reads ``Authorization: Basic <base64(public_key:secret_key)>`` from the incoming
    HTTP request. If the header is present, it is parsed strictly — any malformed value
    raises ``ValueError`` (fail closed). Only a *missing* header falls back to the
    startup-configured default client.
    """
    request = getattr(ctx.request_context, "request", None)
    if request is not None:
        auth_header = request.headers.get("authorization")
        if auth_header is not None:
            # Raises ValueError on any malformed input — no silent fallback to default.
            public_key, secret_key = _parse_basic_auth(auth_header)
            cache_key = (public_key, secret_key)
            with _project_clients_lock:
                if cache_key not in state.project_clients:
                    logger.info("Creating Langfuse client for public_key=%s…", public_key[:8])
                    state.project_clients[cache_key] = _create_client(public_key, secret_key, state.host, state.timeout)
                return state.project_clients[cache_key]
    if state.langfuse_client is None:
        raise ValueError(
            "No Langfuse credentials. Provide an "
            "'Authorization: Basic <base64(public_key:secret_key)>' header, "
            "or set LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY at startup."
        )
    return state.langfuse_client


class ExceptionCount(BaseModel):
    """Model for error-observation counts grouped by category.

    Represents the count of error-level observations grouped by recorded metadata
    (file path, function name, exception type, observation name, or observation type).
    Used by the find_exceptions tool to return aggregated error data.
    """

    group: str = Field(description="The grouping key (file path, function name, exception type, observation name, or observation type)")
    count: int = Field(description="Number of error-level observations in this group")
    observation_id: str | None = Field(description="Representative observation ID for this group")
    trace_id: str | None = Field(description="Representative trace ID for this group")


def validate_age(age: int) -> int:
    """Validate that age is positive and within the configured maximum.

    Args:
        age: Age in minutes to validate

    Returns:
        The validated age if it passes validation

    Raises:
        ValueError: If age is not positive or exceeds the configured maximum
    """
    if age <= 0:
        raise ValueError("Age must be positive")
    if age > MAX_AGE_MINUTES:
        raise ValueError(f"Age cannot be more than {MAX_AGE_MINUTES} minutes")
    logger.debug(f"Age validated: {age} minutes")
    return age


ValidatedAge = Annotated[int, AfterValidator(validate_age)]
"""Type for validated age values within the configured maximum lookback window."""


def clear_caches(state: MCPState) -> None:
    """Clear all in-memory caches."""
    state.observation_cache.clear()
    state.file_to_observations_map.clear()
    state.exception_type_map.clear()
    state.exceptions_by_filepath.clear()

    # Also clear the LRU cache
    _get_cached_observation.cache_clear()

    logger.debug("All caches cleared")


@lru_cache(maxsize=1000)
def _get_cached_observation(langfuse_client: Langfuse, observation_id: str) -> Any:
    """Cache observation details to avoid duplicate API calls."""
    try:
        observation = _get_observation(langfuse_client, observation_id)
        return _sdk_object_to_python(observation)
    except Exception as e:
        logger.warning(f"Error fetching observation {observation_id}: {str(e)}")
        return None


def _embed_observations_in_traces(langfuse_client: Langfuse, traces: list[Any]) -> None:
    """Fetch and embed full observation objects into traces.

    This replaces the observation IDs list with a list of the actual observation objects.

    Args:
        langfuse_client: Langfuse client to use for fetching observations
        traces: List of trace objects to process
    """
    if not traces:
        return

    # Process each trace
    for trace in traces:
        if not isinstance(trace, dict) or "observations" not in trace:
            continue

        observation_refs = trace["observations"]
        if not isinstance(observation_refs, list):
            continue

        # Skip if there are no observations
        if not observation_refs:
            continue

        # If we already have hydrated observation objects, normalize them and continue
        first_ref = observation_refs[0]
        if not isinstance(first_ref, str):
            trace["observations"] = [_sdk_object_to_python(obs) for obs in observation_refs]
            continue

        # Fetch each observation when only IDs are provided
        full_observations = []
        for obs_id in observation_refs:
            try:
                obs = _get_observation(langfuse_client, obs_id)
                obs_data = _sdk_object_to_python(obs)
                full_observations.append(obs_data)
                logger.debug(f"Fetched observation {obs_id} for trace {trace.get('id', 'unknown')}")
            except Exception as e:
                logger.warning(f"Error fetching observation {obs_id}: {str(e)}")
                full_observations.append({"id": obs_id, "fetch_error": str(e)})

        trace["observations"] = full_observations
        logger.debug(f"Embedded {len(full_observations)} observations in trace {trace.get('id', 'unknown')}")


@_normalize_tool_fields
def fetch_traces(
    ctx: Context,
    age: ValidatedAge = Field(..., description="Minutes ago to start looking (e.g., 1440 for 24 hours)", gt=0, le=MAX_AGE_MINUTES),
    name: str | None = Field(None, description="Name of the trace to filter by"),
    user_id: str | None = Field(None, description="User ID to filter traces by"),
    session_id: str | None = Field(None, description="Session ID to filter traces by"),
    metadata: dict[str, Any] | None = Field(None, description="Metadata fields to filter by"),
    page: int = Field(1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, description="Maximum number of traces to return per page"),
    tags: str | None = Field(None, description="Tag or comma-separated list of tags to filter traces by"),
    include_observations: bool = Field(
        False,
        description=(
            "If True, fetch and include the full observation objects instead of just IDs. "
            "Use this when you need access to system prompts, model parameters, or other details stored "
            "within observations. Significantly increases response time but provides complete data."
        ),
    ),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format: 'compact' (default) returns summarized JSON, "
            "'full_json_string' returns complete raw JSON as string, "
            "'full_json_file' saves complete data to file and returns summary with path."
        ),
    ),
) -> ResponseDict | str:
    """Find traces based on filters. All filter parameters are optional.

    On Observations API v2, each trace is built from its root observation; traces without a root observation do not appear.
    """
    age = validate_age(age)

    state = cast(MCPState, ctx.request_context.lifespan_context)

    # Calculate timestamps from age
    from_timestamp = datetime.now(timezone.utc) - timedelta(minutes=age)

    try:
        # Process tags if it's a comma-separated string
        tags_list = None
        if tags:
            if "," in tags:
                tags_list = [tag.strip() for tag in tags.split(",") if tag.strip()]
            else:
                tags_list = [tags]

        # Use the resource-style API when available (Langfuse v3) with fallback to v2 helpers
        trace_items, pagination = _list_traces(
            _resolve_client(state, ctx),
            limit=limit,
            page=page,
            include_observations=include_observations,
            tags=tags_list,
            from_timestamp=from_timestamp,
            name=name,
            user_id=user_id,
            session_id=session_id,
            metadata=metadata,
        )

        # Convert response to a serializable format
        raw_traces = [_sdk_object_to_python(trace) for trace in trace_items]

        # If include_observations is True, fetch and embed the full observation objects
        if include_observations and raw_traces:
            logger.info(f"Fetching full observation details for {sum(len(t.get('observations', [])) for t in raw_traces)} observations")
            _embed_observations_in_traces(_resolve_client(state, ctx), raw_traces)

        # Process based on output mode
        mode = _ensure_output_mode(output_mode)
        base_filename_prefix = "traces"
        processed_data, file_meta = process_data_with_mode(raw_traces, mode, base_filename_prefix, state)

        logger.info(f"Found {len(raw_traces)} traces, returning with output_mode={mode}, include_observations={include_observations}")

        # Return data in the standard response format
        if mode == OutputMode.FULL_JSON_STRING:
            return processed_data

        metadata_block = {
            "item_count": len(raw_traces),
            "file_path": None,
            "file_info": None,
        }
        if pagination.get("next_page") is not None:
            metadata_block["next_page"] = pagination["next_page"]
        if pagination.get("total") is not None:
            metadata_block["total"] = pagination["total"]
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_data, "metadata": metadata_block}
    except Exception:
        logger.exception("Error in fetch_traces")
        raise


@_normalize_tool_fields
def fetch_trace(
    ctx: Context,
    trace_id: str = Field(..., description="The ID of the trace to fetch (unique identifier string)"),
    include_observations: bool = Field(
        False,
        description=(
            "If True, fetch and include the full observation objects. "
            "If False, the observations field group is dropped entirely to avoid the expensive "
            "per-observation IO that dominates large-trace payloads. "
            "Use True when you need access to system prompts, model parameters, or other details stored "
            "within observations. Significantly increases response time but provides complete data. "
            "Pairs well with output_mode='full_json_file' for complete dumps."
        ),
    ),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Get a single trace by ID with full details.

    On Observations API v2, a trace is built from its root observation; a trace with no observations is not found.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        trace_id: The ID of the trace to fetch (unique identifier string)
        include_observations: If True, fetch and include the full observation objects. If False, the
            observations field group is dropped entirely to avoid expensive per-observation IO.
            Use True when you need access to system prompts, model parameters, or other details stored
            within observations. Significantly increases response time but provides complete data.
        output_mode: Controls the output format and detail level

    Returns:
        One of the following based on output_mode:
        - For 'compact' and 'full_json_file': A response dictionary with the structure:
          {
              "data": Single trace object,
              "metadata": {
                  "file_path": Path to saved file (only for full_json_file mode),
                  "file_info": File save details (only for full_json_file mode)
              }
          }
        - For 'full_json_string': A string containing the full JSON response

    Usage Tips:
        - For quick browsing: use include_observations=False with output_mode="compact"
        - For observations in a small result: use include_observations=True with output_mode="compact"; metadata.truncated tells you
          when it dropped or shortened values
        - For complete data dumps: use include_observations=True with output_mode="full_json_file"
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        # Use the resource-style API when available
        trace = _get_trace(_resolve_client(state, ctx), trace_id, include_observations)

        # Convert response to a serializable format
        raw_trace = _sdk_object_to_python(trace)

        if not isinstance(raw_trace, dict):
            logger.debug("Trace response normalized into dictionary structure")
            raw_trace = _sdk_object_to_python({"trace": raw_trace})

        # If include_observations is True and the API did not hydrate them, fetch and embed
        if include_observations and raw_trace:
            embedded = raw_trace.get("observations", []) if isinstance(raw_trace, dict) else []
            if embedded and isinstance(embedded[0], str):
                logger.info(f"Fetching full observation details for {len(embedded)} observations")
                _embed_observations_in_traces(_resolve_client(state, ctx), [raw_trace])

        # Process based on output mode
        mode = _ensure_output_mode(output_mode)
        base_filename_prefix = f"trace_{trace_id}"
        processed_data, file_meta = process_data_with_mode(raw_trace, mode, base_filename_prefix, state)

        logger.info(f"Retrieved trace {trace_id}, returning with output_mode={mode}, include_observations={include_observations}")

        # Return data in the standard response format
        if mode == OutputMode.FULL_JSON_STRING:
            return processed_data

        metadata_block = {
            "file_path": None,
            "file_info": None,
        }
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_data, "metadata": metadata_block}
    except Exception:
        logger.exception(f"Error fetching trace {trace_id}")
        raise


@_normalize_tool_fields
def fetch_observations(
    ctx: Context,
    type: OBSERVATION_TYPE_LITERAL | None = Field(
        None,
        description=(
            "The observation type to filter by (SPAN, GENERATION, EVENT, AGENT, TOOL, CHAIN, RETRIEVER, EVALUATOR, EMBEDDING or GUARDRAIL)"
        ),
    ),
    age: ValidatedAge = Field(..., description="Minutes ago to start looking (e.g., 1440 for 24 hours)", gt=0, le=MAX_AGE_MINUTES),
    name: str | None = Field(None, description="Optional name filter (string pattern to match)"),
    user_id: str | None = Field(None, description="Optional user ID filter (exact match)"),
    trace_id: str | None = Field(None, description="Optional trace ID filter (exact match)"),
    parent_observation_id: str | None = Field(None, description="Optional parent observation ID filter (exact match)"),
    page: int = Field(1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, description="Maximum number of observations to return per page"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Get observations filtered by type and other criteria.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        type: The observation type to filter by (SPAN, GENERATION, EVENT, AGENT, TOOL, CHAIN, RETRIEVER, EVALUATOR, EMBEDDING or GUARDRAIL)
        age: Minutes ago to start looking (e.g., 1440 for 24 hours)
        name: Optional name filter (string pattern to match)
        user_id: Optional user ID filter (exact match)
        trace_id: Optional trace ID filter (exact match)
        parent_observation_id: Optional parent observation ID filter (exact match)
        page: Page number for pagination (starts at 1)
        limit: Maximum number of observations to return per page
        output_mode: Controls the output format and detail level

    Returns:
        Based on output_mode:
        - compact: List of summarized observation objects
        - full_json_string: String containing the full JSON response
        - full_json_file: List of summarized observation objects with file save info
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    age = validate_age(age)

    # Calculate timestamps from age
    from_start_time = datetime.now(timezone.utc) - timedelta(minutes=age)
    metadata = None  # Metadata filtering not currently exposed for this tool

    try:
        observation_items, pagination = _list_observations(
            _resolve_client(state, ctx),
            limit=limit,
            page=page,
            from_start_time=from_start_time,
            to_start_time=None,
            obs_type=type,
            name=name,
            user_id=user_id,
            trace_id=trace_id,
            parent_observation_id=parent_observation_id,
            metadata=metadata,
        )

        # Convert response to a serializable format
        raw_observations = [_sdk_object_to_python(obs) for obs in observation_items]

        # Process based on output mode
        mode = _ensure_output_mode(output_mode)
        base_filename_prefix = f"observations_{type or 'all'}"
        processed_data, file_meta = process_data_with_mode(raw_observations, mode, base_filename_prefix, state)

        logger.info(f"Found {len(raw_observations)} observations, returning with output_mode={mode}")

        # Return data in the standard response format
        if mode == OutputMode.FULL_JSON_STRING:
            return processed_data

        metadata_block = {
            "item_count": len(raw_observations),
            "file_path": None,
            "file_info": None,
        }
        if pagination.get("next_page") is not None:
            metadata_block["next_page"] = pagination["next_page"]
        if pagination.get("total") is not None:
            metadata_block["total"] = pagination["total"]
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_data, "metadata": metadata_block}
    except Exception:
        logger.exception("Error fetching observations")
        raise


@_normalize_tool_fields
def fetch_observation(
    ctx: Context,
    observation_id: str = Field(..., description="The ID of the observation to fetch (unique identifier string)"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Get a single observation by ID.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        observation_id: The ID of the observation to fetch (unique identifier string)
        output_mode: Controls the output format and detail level

    Returns:
        Based on output_mode:
        - compact: Summarized observation object
        - full_json_string: String containing the full JSON response
        - full_json_file: Summarized observation object with file save info
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        # Use the resource-style API when available
        observation = _get_observation(_resolve_client(state, ctx), observation_id)

        # Convert response to a serializable format
        raw_observation = _sdk_object_to_python(observation)

        # Process based on output mode
        base_filename_prefix = f"observation_{observation_id}"
        mode = _ensure_output_mode(output_mode)
        processed_data, file_meta = process_data_with_mode(raw_observation, mode, base_filename_prefix, state)

        logger.info(f"Retrieved observation {observation_id}, returning with output_mode={mode}")

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_data

        metadata_block = {"file_path": None, "file_info": None}
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_data, "metadata": metadata_block}
    except Exception:
        logger.exception(f"Error fetching observation {observation_id}")
        raise


def _list_route_decision_records(
    langfuse_client: Any,
    *,
    age: int,
    trace_id: str | None,
    decision_id: str | None,
    session_id: str | None,
    router_name: str | None,
    provider: str | None,
    capability_id: str | None,
    execution_type: str | None,
    callable: bool | None,
    page: int,
    limit: int | None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """List generic route-decision observations using only the stable metadata contract."""
    age = validate_age(age)
    page = _normalize_field_default(page) or 1
    limit = _normalize_field_default(limit)
    trace_id = _normalize_field_default(trace_id)

    metadata_filter = _route_decision_metadata_filter(
        decision_id=decision_id,
        session_id=session_id,
        router_name=router_name,
        provider=provider,
        capability_id=capability_id,
        execution_type=execution_type,
        callable=callable,
    )
    from_start_time = datetime.now(timezone.utc) - timedelta(minutes=age)
    observation_items, pagination = _list_observations(
        langfuse_client,
        limit=limit,
        page=page,
        from_start_time=from_start_time,
        to_start_time=None,
        obs_type="SPAN",
        name=None,
        user_id=None,
        trace_id=trace_id,
        parent_observation_id=None,
        metadata=metadata_filter,
        expand_metadata=_ROUTE_DECISION_METADATA_KEYS,
    )
    return [_route_decision_from_observation(obs) for obs in observation_items], pagination, metadata_filter


@_normalize_tool_fields
def find_route_decisions(
    ctx: Context,
    age: ValidatedAge = Field(MAX_AGE_MINUTES, description=AGE_LOOKBACK_DESCRIPTION, gt=0, le=MAX_AGE_MINUTES),
    trace_id: str | None = Field(None, description="Optional Langfuse trace ID filter"),
    session_id: str | None = Field(None, description="Optional route-decision metadata session_id filter"),
    decision_id: str | None = Field(None, description="Optional route-decision metadata decision_id filter"),
    router_name: str | None = Field(None, description="Optional route-decision metadata router_name filter"),
    provider: str | None = Field(None, description="Optional route-decision metadata provider filter"),
    capability_id: str | None = Field(None, description="Optional route-decision metadata capability_id filter"),
    page: int = Field(1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, description="Maximum number of route decisions to return per page"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Find generic agent route decisions emitted as Langfuse SPAN observations.

    This tool is router-neutral. It only treats observations with
    metadata.schema_version == "mcp.route_decision.v1" as route decisions, and
    it filters on fields inside observation metadata rather than display output.
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        decisions, pagination, metadata_filter = _list_route_decision_records(
            _resolve_client(state, ctx),
            age=age,
            trace_id=trace_id,
            decision_id=decision_id,
            session_id=session_id,
            router_name=router_name,
            provider=provider,
            capability_id=capability_id,
            execution_type=None,
            callable=None,
            page=page,
            limit=limit,
        )

        mode = _ensure_output_mode(output_mode)
        processed_data, file_meta = process_data_with_mode(decisions, mode, "route_decisions", state)
        logger.info(f"Found {len(decisions)} route decisions, returning with output_mode={mode}")

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_data

        metadata_block: dict[str, Any] = {
            "item_count": len(decisions),
            "schema_version": ROUTE_DECISION_SCHEMA_VERSION,
            "metadata_filter": metadata_filter,
            "file_path": None,
            "file_info": None,
        }
        if pagination.get("next_page") is not None:
            metadata_block["next_page"] = pagination["next_page"]
        if pagination.get("total") is not None:
            metadata_block["total"] = pagination["total"]
        if pagination.get("filtered_count") is not None:
            metadata_block["filtered_count"] = pagination["filtered_count"]
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_data, "metadata": metadata_block}
    except Exception:
        logger.exception("Error finding route decisions")
        raise


@_normalize_tool_fields
def get_route_decision(
    ctx: Context,
    decision_id: str = Field(..., description="Route-decision metadata decision_id to fetch"),
    age: ValidatedAge = Field(MAX_AGE_MINUTES, description=AGE_LOOKBACK_DESCRIPTION, gt=0, le=MAX_AGE_MINUTES),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Fetch one route decision by metadata decision_id."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    normalized_decision_id = _normalize_field_default(decision_id)

    try:
        # The v1 route filters metadata after paging, so a page without a match does not mean "not found".
        for page in range(1, V2_PAGE_WALK_MAX + 1):
            decisions, pagination, metadata_filter = _list_route_decision_records(
                _resolve_client(state, ctx),
                age=age,
                trace_id=None,
                decision_id=normalized_decision_id,
                session_id=None,
                router_name=None,
                provider=None,
                capability_id=None,
                execution_type=None,
                callable=None,
                page=page,
                limit=None,
            )
            if decisions or pagination.get("next_page") is None:
                break
        else:
            raise RuntimeError(f"{ERR_V2_PAGE_LIMIT}: not found in {V2_PAGE_WALK_MAX} pages and more remain. Narrow age and retry.")
        result = decisions[0] if decisions else None

        mode = _ensure_output_mode(output_mode)
        processed_data, file_meta = process_data_with_mode(result, mode, f"route_decision_{normalized_decision_id}", state)
        if mode == OutputMode.FULL_JSON_STRING:
            return processed_data

        metadata_block: dict[str, Any] = {
            "found": result is not None,
            "decision_id": normalized_decision_id,
            "schema_version": ROUTE_DECISION_SCHEMA_VERSION,
            "metadata_filter": metadata_filter,
            "file_path": None,
            "file_info": None,
        }
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_data, "metadata": metadata_block}
    except Exception:
        logger.exception(f"Error fetching route decision {normalized_decision_id}")
        raise


@_normalize_tool_fields
def summarize_route_decisions(
    ctx: Context,
    age: ValidatedAge = Field(MAX_AGE_MINUTES, description=AGE_LOOKBACK_DESCRIPTION, gt=0, le=MAX_AGE_MINUTES),
    trace_id: str | None = Field(None, description="Optional Langfuse trace ID filter"),
    session_id: str | None = Field(None, description="Optional route-decision metadata session_id filter"),
    router_name: str | None = Field(None, description="Optional route-decision metadata router_name filter"),
    provider: str | None = Field(None, description="Optional route-decision metadata provider filter"),
    capability_id: str | None = Field(None, description="Optional route-decision metadata capability_id filter"),
    max_confidence: float = Field(0.5, description="Confidence threshold used for low-confidence counts", ge=0.0, le=1.0),
    page: int = Field(1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(200, description="Maximum number of route decisions to summarize from the current page"),
) -> ResponseDict:
    """Summarize generic route decisions for a trace, session, router, provider, or capability."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    normalized_threshold = _normalize_field_default(max_confidence)
    if normalized_threshold is None:
        normalized_threshold = 0.5

    try:
        decisions, pagination, metadata_filter = _list_route_decision_records(
            _resolve_client(state, ctx),
            age=age,
            trace_id=trace_id,
            decision_id=None,
            session_id=session_id,
            router_name=router_name,
            provider=provider,
            capability_id=capability_id,
            execution_type=None,
            callable=None,
            page=page,
            limit=limit,
        )
        confidences = [value for value in (_confidence_value(decision) for decision in decisions) if value is not None]
        low_confidence_count = sum(1 for value in confidences if value <= normalized_threshold)
        uncallable_count = sum(1 for decision in decisions if decision.get("callable") is False)
        sample_decisions = [
            {
                "decision_id": decision.get("decision_id"),
                "trace_id": decision.get("trace_id"),
                "router_name": decision.get("router_name"),
                "provider": decision.get("provider"),
                "capability_id": decision.get("capability_id"),
                "callable": decision.get("callable"),
                "confidence": decision.get("confidence"),
            }
            for decision in decisions[:10]
        ]

        confidence_summary = {
            "count": len(confidences),
            "min": min(confidences) if confidences else None,
            "max": max(confidences) if confidences else None,
            "avg": (sum(confidences) / len(confidences)) if confidences else None,
        }
        result = {
            "schema_version": ROUTE_DECISION_SCHEMA_VERSION,
            "total_decisions": len(decisions),
            "router_counts": _count_by_key(decisions, "router_name"),
            "provider_counts": _count_by_key(decisions, "provider"),
            "capability_counts": _count_by_key(decisions, "capability_id"),
            "execution_type_counts": _count_by_key(decisions, "execution_type"),
            "callable_counts": _count_by_key(decisions, "callable"),
            "confidence": confidence_summary,
            "low_confidence_count": low_confidence_count,
            "uncallable_count": uncallable_count,
            "sample_decisions": sample_decisions,
        }

        metadata_block: dict[str, Any] = {
            "item_count": len(decisions),
            "schema_version": ROUTE_DECISION_SCHEMA_VERSION,
            "metadata_filter": metadata_filter,
            "max_confidence": normalized_threshold,
        }
        if pagination.get("total") is not None:
            metadata_block["total"] = pagination["total"]
        if pagination.get("next_page") is not None:
            metadata_block["next_page"] = pagination["next_page"]
        if pagination.get("filtered_count") is not None:
            metadata_block["filtered_count"] = pagination["filtered_count"]

        return {"data": result, "metadata": metadata_block}
    except Exception:
        logger.exception("Error summarizing route decisions")
        raise


@_normalize_tool_fields
def find_low_confidence_route_decisions(
    ctx: Context,
    age: ValidatedAge = Field(MAX_AGE_MINUTES, description=AGE_LOOKBACK_DESCRIPTION, gt=0, le=MAX_AGE_MINUTES),
    trace_id: str | None = Field(None, description="Optional Langfuse trace ID filter"),
    session_id: str | None = Field(None, description="Optional route-decision metadata session_id filter"),
    router_name: str | None = Field(None, description="Optional route-decision metadata router_name filter"),
    provider: str | None = Field(None, description="Optional route-decision metadata provider filter"),
    capability_id: str | None = Field(None, description="Optional route-decision metadata capability_id filter"),
    max_confidence: float = Field(0.5, description="Return route decisions with confidence at or below this value", ge=0.0, le=1.0),
    include_uncallable: bool = Field(True, description="Also return decisions with metadata callable=false"),
    page: int = Field(1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, description="Maximum number of matching route decisions to return"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Find route decisions that are low-confidence or explicitly uncallable."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    normalized_threshold = _normalize_field_default(max_confidence)
    if normalized_threshold is None:
        normalized_threshold = 0.5
    normalized_include_uncallable = bool(_normalize_field_default(include_uncallable))

    try:
        decisions, pagination, metadata_filter = _list_route_decision_records(
            _resolve_client(state, ctx),
            age=age,
            trace_id=trace_id,
            decision_id=None,
            session_id=session_id,
            router_name=router_name,
            provider=provider,
            capability_id=capability_id,
            execution_type=None,
            callable=None,
            page=page,
            limit=limit,
        )
        filtered_decisions = []
        for decision in decisions:
            confidence = _confidence_value(decision)
            is_low_confidence = confidence is not None and confidence <= normalized_threshold
            is_uncallable = normalized_include_uncallable and decision.get("callable") is False
            if is_low_confidence or is_uncallable:
                filtered_decisions.append(decision)

        mode = _ensure_output_mode(output_mode)
        processed_data, file_meta = process_data_with_mode(filtered_decisions, mode, "low_confidence_route_decisions", state)
        if mode == OutputMode.FULL_JSON_STRING:
            return processed_data

        metadata_block: dict[str, Any] = {
            "item_count": len(filtered_decisions),
            "candidate_count": len(decisions),
            "schema_version": ROUTE_DECISION_SCHEMA_VERSION,
            "metadata_filter": metadata_filter,
            "max_confidence": normalized_threshold,
            "include_uncallable": normalized_include_uncallable,
            "file_path": None,
            "file_info": None,
        }
        if pagination.get("total") is not None:
            metadata_block["total"] = pagination["total"]
        if pagination.get("next_page") is not None:
            metadata_block["next_page"] = pagination["next_page"]
        if pagination.get("filtered_count") is not None:
            metadata_block["filtered_count"] = pagination["filtered_count"]
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_data, "metadata": metadata_block}
    except Exception:
        logger.exception("Error finding low-confidence route decisions")
        raise


@_normalize_tool_fields
def fetch_sessions(
    ctx: Context,
    age: ValidatedAge = Field(..., description="Minutes ago to start looking (e.g., 1440 for 24 hours)", gt=0, le=MAX_AGE_MINUTES),
    page: int = Field(1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, description="Maximum number of sessions to return per page"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Get a list of sessions in the current project.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        age: Minutes ago to start looking (e.g., 1440 for 24 hours)
        page: Page number for pagination (starts at 1)
        limit: Maximum number of sessions to return per page
        output_mode: Controls the output format and detail level

    Returns:
        Based on output_mode:
        - compact: List of summarized session objects
        - full_json_string: String containing the full JSON response
        - full_json_file: List of summarized session objects with file save info
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    age = validate_age(age)

    # Calculate timestamps from age
    from_timestamp = datetime.now(timezone.utc) - timedelta(minutes=age)

    try:
        session_items, pagination = _list_sessions(
            _resolve_client(state, ctx),
            limit=limit,
            page=page,
            from_timestamp=from_timestamp,
        )

        # Convert response to a serializable format
        raw_sessions = [_sdk_object_to_python(session) for session in session_items]

        # Process based on output mode
        base_filename_prefix = "sessions"
        mode = _ensure_output_mode(output_mode)
        sessions_payload, file_meta = process_data_with_mode(raw_sessions, mode, base_filename_prefix, state)

        logger.info(f"Found {len(raw_sessions)} sessions, returning with output_mode={mode}")

        if mode == OutputMode.FULL_JSON_STRING:
            return sessions_payload

        metadata_block = {"item_count": len(raw_sessions), "file_path": None, "file_info": None}
        if pagination.get("next_page") is not None:
            metadata_block["next_page"] = pagination["next_page"]
        if pagination.get("total") is not None:
            metadata_block["total"] = pagination["total"]
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": sessions_payload, "metadata": metadata_block}
    except Exception:
        logger.exception("Error fetching sessions")
        raise


@_normalize_tool_fields
def get_session_details(
    ctx: Context,
    session_id: str = Field(..., description="The ID of the session to retrieve (unique identifier string)"),
    include_observations: bool = Field(
        False,
        description=(
            "If True, fetch and include the full observation objects instead of just IDs. "
            "Use this when you need access to system prompts, model parameters, or other details stored "
            "within observations. Significantly increases response time. Covers only the newest "
            f"{SESSION_OBSERVATION_TRACES} traces; metadata.observations_omitted counts the others, which fetch_trace reads."
        ),
    ),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Get detailed information about a specific session.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        session_id: The ID of the session to retrieve (unique identifier string)
        include_observations: If True, fetch and include the full observation objects instead of just IDs.
            Use this when you need access to system prompts, model parameters, or other details stored
            within observations. Significantly increases response time.
        output_mode: Controls the output format and detail level

    Returns:
        Based on output_mode:
        - compact: Summarized session details object
        - full_json_string: String containing the full JSON response
        - full_json_file: Summarized session details object with file save info

    Usage Tips:
        - For quick browsing: use include_observations=False with output_mode="compact"
        - For observations in a small result: use include_observations=True with output_mode="compact"; metadata.truncated tells you
          when it dropped or shortened values
        - For a full dump: use include_observations=True with output_mode="full_json_file". Observations cover only the newest
          100 traces; the others are marked observations_omitted, and fetch_trace reads theirs
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        # Fetch traces with this session ID
        trace_items, _ = _list_traces(
            _resolve_client(state, ctx),
            limit=None,
            page=1,
            include_observations=include_observations,
            tags=None,
            from_timestamp=None,
            name=None,
            user_id=None,
            session_id=session_id,
            metadata=None,
        )

        # If no traces were found, return an empty dict
        mode = _ensure_output_mode(output_mode)

        if not trace_items:
            logger.info(f"No session found with ID: {session_id}")
            empty_session = {"id": session_id, "traces": [], "trace_count": 0, "found": False}
            processed_session, file_meta = process_data_with_mode(empty_session, mode, f"session_{session_id}", state)
            if mode == OutputMode.FULL_JSON_STRING:
                return processed_session

            metadata_block = {"item_count": 0, "file_path": None, "file_info": None}
            if file_meta:
                metadata_block.update(file_meta)
            return {"data": processed_session, "metadata": metadata_block}

        # Convert traces to a serializable format
        raw_traces = [_sdk_object_to_python(trace) for trace in trace_items]

        # If include_observations is True, fetch and embed the full observation objects
        if include_observations and raw_traces:
            total_observations = sum(len(t.get("observations", [])) for t in raw_traces)
            if total_observations > 0:
                logger.info(f"Fetching full observation details for {total_observations} observations across {len(raw_traces)} traces")
                _embed_observations_in_traces(_resolve_client(state, ctx), raw_traces)

        first_timestamp, last_timestamp = _timestamp_range(raw_traces)

        # Create a session object with all traces that have this session ID
        session = {
            "id": session_id,
            "traces": raw_traces,
            "trace_count": len(raw_traces),
            "first_timestamp": first_timestamp,
            "last_timestamp": last_timestamp,
            "user_id": raw_traces[0].get("user_id") if raw_traces else None,
            "found": True,
        }

        # Process the final session object based on output mode
        result, file_meta = process_data_with_mode(session, mode, f"session_{session_id}", state)

        logger.info(
            f"Found session {session_id} with {len(raw_traces)} traces, returning with output_mode={mode}, "
            f"include_observations={include_observations}"
        )
        if mode == OutputMode.FULL_JSON_STRING:
            return result

        metadata_block = {"item_count": 1, "file_path": None, "file_info": None, **_observations_omitted_metadata(raw_traces)}
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": result, "metadata": metadata_block}
    except Exception:
        logger.exception(f"Error getting session {session_id}")
        raise


@_normalize_tool_fields
def get_user_sessions(
    ctx: Context,
    user_id: str = Field(..., description="The ID of the user to retrieve sessions for"),
    age: ValidatedAge = Field(..., description="Minutes ago to start looking (e.g., 1440 for 24 hours)", gt=0, le=MAX_AGE_MINUTES),
    include_observations: bool = Field(
        False,
        description=(
            "If True, fetch and include the full observation objects instead of just IDs. "
            "Use this when you need access to system prompts, model parameters, or other details stored "
            "within observations. Significantly increases response time. Covers only the newest "
            f"{SESSION_OBSERVATION_TRACES} traces; metadata.observations_omitted counts the others, which fetch_trace reads."
        ),
    ),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Get sessions for a user within a time range.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        user_id: The ID of the user to retrieve sessions for (unique identifier string)
        age: Minutes ago to start looking (e.g., 1440 for 24 hours)
        include_observations: If True, fetch and include the full observation objects instead of just IDs.
            Use this when you need access to system prompts, model parameters, or other details stored
            within observations. Significantly increases response time.
        output_mode: Controls the output format and detail level

    Returns:
        Based on output_mode:
        - compact: List of summarized session objects
        - full_json_string: String containing the full JSON response
        - full_json_file: List of summarized session objects with file save info

    Usage Tips:
        - For quick browsing: use include_observations=False with output_mode="compact"
        - For observations in a small result: use include_observations=True with output_mode="compact"; metadata.truncated tells you
          when it dropped or shortened values
        - For a full dump: use include_observations=True with output_mode="full_json_file". Observations cover only the newest
          100 traces; the others are marked observations_omitted, and fetch_trace reads theirs
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    age = validate_age(age)

    # Calculate timestamp from age
    from_timestamp = datetime.now(timezone.utc) - timedelta(minutes=age)

    try:
        mode = _ensure_output_mode(output_mode)

        # Fetch traces for this user
        trace_items, _ = _list_traces(
            _resolve_client(state, ctx),
            limit=None,
            page=1,
            include_observations=include_observations,
            tags=None,
            from_timestamp=from_timestamp,
            name=None,
            user_id=user_id,
            session_id=None,
            metadata=None,
        )

        # Convert traces to a serializable format
        raw_traces = [_sdk_object_to_python(trace) for trace in trace_items]

        # If include_observations is True, fetch and embed the full observation objects
        if include_observations and raw_traces:
            total_observations = sum(len(t.get("observations", [])) for t in raw_traces)
            if total_observations > 0:
                logger.info(f"Fetching full observation details for {total_observations} observations across {len(raw_traces)} traces")
                _embed_observations_in_traces(_resolve_client(state, ctx), raw_traces)

        # Group traces by session_id
        sessions_dict: dict[str, dict[str, Any]] = {}
        for trace in raw_traces:
            session_id = trace.get("session_id")
            if not session_id:
                continue

            if session_id not in sessions_dict:
                sessions_dict[session_id] = {
                    "id": session_id,
                    "traces": [],
                    "user_id": user_id,
                }

            # Add trace to this session
            sessions_dict[session_id]["traces"].append(trace)

        # Convert to list and add trace counts
        sessions = list(sessions_dict.values())
        for session in sessions:
            session["trace_count"] = len(session["traces"])
            session["first_timestamp"], session["last_timestamp"] = _timestamp_range(session["traces"])

        # Sort sessions by most recent last_timestamp
        sessions.sort(key=lambda x: _datetime_sort_key(x.get("last_timestamp")), reverse=True)

        processed_sessions, file_meta = process_data_with_mode(sessions, mode, f"user_{user_id}_sessions", state)

        logger.info(
            f"Found {len(sessions)} sessions for user {user_id}, returning with output_mode={mode}, "
            f"include_observations={include_observations}"
        )

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_sessions

        metadata_block = {
            "item_count": len(sessions),
            "file_path": None,
            "file_info": None,
            **_observations_omitted_metadata([trace for session in sessions for trace in session["traces"]]),
        }
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_sessions, "metadata": metadata_block}
    except Exception:
        logger.exception(f"Error getting sessions for user {user_id}")
        raise


@_normalize_tool_fields
def find_exceptions(
    ctx: Context,
    age: ValidatedAge = Field(..., description=AGE_LOOKBACK_DESCRIPTION, gt=0, le=MAX_AGE_MINUTES),
    group_by: Literal["file", "function", "type", "name", "observation_type"] = Field(
        "file",
        description=(
            "How to group errors - 'file' groups by recorded code.filepath metadata, 'function' by "
            "code.function, 'type' by recorded exception.type, 'name' by observation name, or "
            "'observation_type' by observation type. Missing recorded metadata groups as 'unknown'."
        ),
    ),
) -> ResponseDict:
    """Get error-level observations grouped by file path, function, type, name, or observation type.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        age: Number of minutes to look back; capped by the configured maximum
        group_by: How to group errors - "file" groups by recorded code.filepath, "function" by code.function,
                  "type" by recorded exception.type, "name" by observation name, or "observation_type" by
                  observation type

    Returns:
        List of error-observation counts grouped by the specified category. A group entry carries a
        representative observation_id and trace_id. Counts describe error-level observations, NOT
        individual exception events (which the standard observation listing does not expose).
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    age = validate_age(age)

    try:
        error_observations, _, _ = _scan_recent_error_observations(_resolve_client(state, ctx), age)

        # Process observations to find and group errors by recorded metadata
        exception_groups: Counter = Counter()
        representative: dict[str, dict[str, str | None]] = {}

        for observation in error_observations:
            if group_by == "file":
                group_key = _metadata_value(observation, "code.filepath") or "unknown"
            elif group_by == "function":
                group_key = _metadata_value(observation, "code.function") or "unknown"
            elif group_by == "type":
                group_key = _metadata_value(observation, "exception.type") or "unknown"
            elif group_by == "name":
                group_key = observation.get("name") or "unknown"
            elif group_by == "observation_type":
                group_key = observation.get("type") or "unknown"
            else:
                group_key = "unknown"

            exception_groups[group_key] += 1
            representative.setdefault(
                group_key,
                {"observation_id": observation.get("id"), "trace_id": observation.get("trace_id")},
            )

        # Convert counter to list of ExceptionCount objects (top 50 after the full scan)
        results = [
            ExceptionCount(
                group=group,
                count=count,
                observation_id=representative[group]["observation_id"],
                trace_id=representative[group]["trace_id"],
            )
            for group, count in exception_groups.most_common(50)
        ]

        data = [item.model_dump() for item in results]
        metadata_block = {
            "item_count": len(data),
            "count_basis": "error_level_observations",
            "observation_count": len(error_observations),
        }

        logger.info(f"Found {len(data)} error groups across {len(error_observations)} error-level observations")
        return {"data": data, "metadata": metadata_block}
    except Exception:
        logger.exception("Error finding exceptions")
        raise


@_normalize_tool_fields
def find_exceptions_in_file(
    ctx: Context,
    filepath: str = Field(..., description="Path to the file to search for exceptions (full path including extension)"),
    age: ValidatedAge = Field(..., description=AGE_LOOKBACK_DESCRIPTION, gt=0, le=MAX_AGE_MINUTES),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Get detailed error info for a specific file (recorded code.filepath match).

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        filepath: Path to the file as recorded in Langfuse metadata (code.filepath)
        age: Number of minutes to look back; capped by the configured maximum
        output_mode: Controls the output format and detail level

    Returns:
        Based on output_mode:
        - compact: List of summarized error records (top 10 newest after the full scan)
        - full_json_string: String containing the full JSON response
        - full_json_file: List of summarized error records with file save info
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    age = validate_age(age)

    # Calculate from_timestamp based on age
    from_timestamp = datetime.now(timezone.utc) - timedelta(minutes=age)
    to_timestamp = datetime.now(timezone.utc)

    try:
        error_observations = _scan_error_observations(
            _resolve_client(state, ctx),
            from_start_time=from_timestamp,
            to_start_time=to_timestamp,
        )

        # Process observations to find errors in the specified file (recorded-path match only,
        # via the shared recorded-value lookup so attributes.code.filepath groups are reachable)
        exceptions = []

        for observation in error_observations:
            recorded_filepath = _metadata_value(observation, "code.filepath")
            if recorded_filepath != filepath:
                continue

            exceptions.append(_error_record(observation))

        # Sort exceptions by timestamp (newest first); presentation limit applied after the full scan
        exceptions.sort(key=lambda x: _datetime_sort_key(x.get("timestamp")), reverse=True)

        # Only take the top 10 exceptions
        top_exceptions = exceptions[:10]

        mode = _ensure_output_mode(output_mode)
        base_filename_prefix = f"exceptions_{os.path.basename(filepath)}"
        processed_exceptions, file_meta = process_data_with_mode(top_exceptions, mode, base_filename_prefix, state)

        logger.info(f"Found {len(exceptions)} exceptions in file {filepath}, returning with output_mode={mode}")

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_exceptions

        metadata_block = {
            "file_path": filepath,
            "item_count": len(top_exceptions),
            "file_info": None,
        }
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_exceptions, "metadata": metadata_block}
    except Exception:
        logger.exception(f"Error finding exceptions in file {filepath}")
        raise


@_normalize_tool_fields
def get_exception_details(
    ctx: Context,
    trace_id: str = Field(..., description="The ID of the trace to analyze for exceptions (unique identifier string)"),
    span_id: str | None = Field(None, description="Optional span ID to filter by specific span (unique identifier string)"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Get detailed error info for a trace/observation.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        trace_id: The ID of the trace to analyze for errors (unique identifier string)
        span_id: Optional observation ID to filter by (applies across all observation types)
        output_mode: Controls the output format and detail level

    Returns:
        Based on output_mode:
        - compact: List of summarized error records
        - full_json_string: String containing the full JSON response
        - full_json_file: List of summarized error records with file save info
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        mode = _ensure_output_mode(output_mode)

        # No trace preflight: legacy trace reads can 404 on self-hosted server v4 while the
        # observations listing stays available. The scan itself proves which observations exist.
        # Frozen upper bound per invocation; no lower bound (see README snapshot disclaimer).
        to_start_time = datetime.now(tz=timezone.utc)
        error_observations = _scan_error_observations(
            _resolve_client(state, ctx),
            from_start_time=None,
            to_start_time=to_start_time,
            trace_id=trace_id,
        )

        if not error_observations:
            logger.warning(f"No ERROR observations found for trace: {trace_id}")
            empty_payload, file_meta = process_data_with_mode([], mode, f"exceptions_trace_{trace_id}", state)
            if mode == OutputMode.FULL_JSON_STRING:
                return empty_payload
            metadata_block = {"item_count": 0, "file_path": None, "file_info": None}
            if file_meta:
                metadata_block.update(file_meta)
            return {"data": empty_payload, "metadata": metadata_block}

        # Filter observations if span_id is provided (observation-ID filter, all types)
        if span_id:
            filtered_observations = [obs for obs in error_observations if obs.get("id") == span_id]
        else:
            filtered_observations = error_observations

        # Build normalized exception detail records (recorded fields only)
        exceptions = [_error_record(observation, include_filepath=True) for observation in filtered_observations]

        # Sort exceptions by timestamp (newest first)
        exceptions.sort(key=lambda x: _datetime_sort_key(x.get("timestamp")), reverse=True)

        base_filename_prefix = f"exceptions_trace_{trace_id}"
        if span_id:
            base_filename_prefix += f"_span_{span_id}"
        processed_exceptions, file_meta = process_data_with_mode(exceptions, mode, base_filename_prefix, state)

        logger.info(f"Found {len(exceptions)} exceptions in trace {trace_id}, returning with output_mode={mode}")

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_exceptions

        metadata_block = {
            "item_count": len(exceptions),
            "file_path": None,
            "file_info": None,
        }
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_exceptions, "metadata": metadata_block}
    except Exception:
        logger.exception(f"Error getting exception details for trace {trace_id}")
        raise


@_normalize_tool_fields
def get_error_count(
    ctx: Context,
    age: ValidatedAge = Field(..., description=AGE_LOOKBACK_DESCRIPTION, gt=0, le=MAX_AGE_MINUTES),
) -> ResponseDict:
    """Get number of traces with error-level observations in last N minutes.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        age: Number of minutes to look back; capped by the configured maximum

    Returns:
        Dictionary with error statistics: trace_count (distinct traces), observation_count
        (error-level observations), and exception_count (the same error-observation total
        as find_exceptions, not a count of individual exception events; see metadata.note).
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    age = validate_age(age)

    try:
        error_observations, from_timestamp, to_timestamp = _scan_recent_error_observations(_resolve_client(state, ctx), age)

        # Count distinct traces and error-level observations
        trace_ids_with_errors = {obs.get("trace_id") for obs in error_observations if obs.get("trace_id")}

        result = {
            "age_minutes": age,
            "from_timestamp": from_timestamp.isoformat(),
            "to_timestamp": to_timestamp.isoformat(),
            "trace_count": len(trace_ids_with_errors),
            "observation_count": len(error_observations),
            "exception_count": len(error_observations),
        }

        logger.info(f"Found {len(error_observations)} error-level observations across {len(trace_ids_with_errors)} traces")
        return {
            "data": result,
            "metadata": {
                "file_path": None,
                "file_info": None,
                "count_basis": "error_level_observations",
                "note": (
                    "exception_count counts error-level observations on the same basis as find_exceptions, not individual exception events"
                ),
            },
        }
    except Exception:
        logger.exception(f"Error getting error count for the last {age} minutes")
        raise


@_normalize_tool_fields
def get_data_schema(ctx: Context, dummy: str = "") -> str:
    """Get schema of trace, span and event objects.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        dummy: Unused parameter for API compatibility (can be left empty)

    Returns:
        String containing the detailed schema definitions for traces, spans, events,
        and other core Langfuse data structures
    """
    # Remove the unused state variable assignment
    # state = cast(MCPState, ctx.request_context.lifespan_context)

    # Use the dataclasses and models from Langfuse to generate a schema
    schema = """
# Langfuse Data Schema

## Trace Schema
A trace represents a complete request-response flow.

```
{
  "id": "string",             // Unique identifier
  "name": "string",           // Name of the trace
  "user_id": "string",        // Optional user identifier
  "session_id": "string",     // Optional session identifier
  "timestamp": "datetime",    // When the trace was created
  "metadata": "object",       // Optional JSON metadata
  "tags": ["string"],         // Optional array of tag strings
  "release": "string",        // Optional release version
  "version": "string",        // Optional user-specified version
  "observations": [           // Array of observation objects
    {
      // Observation fields (see below)
    }
  ]
}
```

## Observation Schema
An observation can be a span, generation, or event within a trace.

```
{
  "id": "string",                 // Unique identifier
  "trace_id": "string",           // Parent trace id
  "parent_observation_id": "string", // Optional parent observation id
  "name": "string",               // Name of the observation
  "start_time": "datetime",       // When the observation started
  "end_time": "datetime",         // When the observation ended (for spans/generations)
  "type": "string",               // Type: SPAN, GENERATION, EVENT, AGENT, TOOL, CHAIN, RETRIEVER, EVALUATOR, EMBEDDING, GUARDRAIL
  "level": "string",              // Log level: DEBUG, DEFAULT, WARNING, ERROR
  "status_message": "string",     // Optional status message
  "metadata": "object",           // Optional JSON metadata
  "input": "any",                 // Optional input data
  "output": "any",                // Optional output data
  "version": "string",            // Optional version
  
  // Generation-specific fields
  "model": "string",              // LLM model name (for generations)
  "model_parameters": "object",   // Model parameters (for generations)
  "usage": "object"               // Token usage (for generations)
}
```

## EVENT observations
There is no separate nested event object: an EVENT is itself an observation
(see Observation Schema, `type: "EVENT"`). Observations may carry optional
RECORDED error details — never invented by this server:

- Top-level `metadata` keys take precedence over copies under
  `metadata.attributes` for: `exception.type`, `exception.message`,
  `exception.stacktrace`, `code.filepath`, `code.function`, `code.lineno`.
- A value is reported only when actually recorded; absent fields are null
  (no parsing of status_message or other text to infer them).

## Score Schema
Scores are evaluations attached to traces or observations.

```
{
  "id": "string",             // Unique identifier
  "name": "string",           // Score name 
  "value": "number or string", // Score value (numeric or categorical)
  "data_type": "string",      // NUMERIC, BOOLEAN, or CATEGORICAL
  "trace_id": "string",       // Associated trace
  "observation_id": "string", // Optional associated observation
  "timestamp": "datetime",    // When the score was created
  "comment": "string"         // Optional comment
}
```
"""

    return schema


# =============================================================================
# Prompt Management Tools
# =============================================================================


@_normalize_tool_fields
def get_prompt(
    ctx: Context,
    name: str = Field(..., description="The name of the prompt to fetch"),
    label: str | None = Field(
        None,
        description="Label to fetch (e.g., 'production', 'staging'). Mutually exclusive with version.",
    ),
    version: int | None = Field(
        None,
        description="Specific version number to fetch. Mutually exclusive with label.",
    ),
) -> ResponseDict:
    """Fetch a specific prompt by name with resolved dependencies.

    Retrieves a prompt from Langfuse with all dependency tags resolved. Uses the SDK's
    built-in caching for optimal performance.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        name: The name of the prompt to fetch
        label: Optional label to fetch (e.g., 'production'). Cannot be used with version.
        version: Optional specific version number. Cannot be used with label.

    Returns:
        A dictionary containing the prompt details:
        - id: Unique prompt identifier
        - name: Prompt name
        - version: Version number
        - type: 'text' or 'chat'
        - prompt: The prompt content (string for text, list for chat)
        - labels: List of labels assigned to this version
        - tags: List of tags
        - config: Model configuration (temperature, model, etc.)

    Raises:
        ValueError: If both label and version are specified
        LookupError: If prompt not found
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    if label and version:
        raise ValueError("Cannot specify both label and version - they are mutually exclusive")

    try:
        # Use SDK's get_prompt for caching benefits
        kwargs: dict[str, Any] = {"name": name}
        if label:
            kwargs["label"] = label
        if version:
            kwargs["version"] = version

        prompt = _resolve_client(state, ctx).get_prompt(**kwargs)

        if prompt is None:
            label_msg = f" with label '{label}'" if label else ""
            version_msg = f" with version {version}" if version else ""
            raise LookupError(f"Prompt '{name}' not found{label_msg}{version_msg}")

        # Extract prompt content based on type
        prompt_content: Any
        prompt_type = getattr(prompt, "type", None)
        if isinstance(prompt_type, str):
            prompt_type = prompt_type.lower()
        else:
            prompt_type = None

        if hasattr(prompt, "prompt"):
            prompt_content = prompt.prompt
            if prompt_type is None:
                prompt_type = "chat" if isinstance(prompt_content, list) else "text"
        elif hasattr(prompt, "messages"):
            prompt_content = getattr(prompt, "messages")
            if prompt_type is None:
                prompt_type = "chat"
        else:
            prompt_content = str(prompt)
            prompt_type = prompt_type or "unknown"

        # Build response
        result = {
            "name": name,
            "version": getattr(prompt, "version", None),
            "type": prompt_type or "unknown",
            "prompt": prompt_content,
            "labels": getattr(prompt, "labels", []),
            "tags": getattr(prompt, "tags", []),
            "config": getattr(prompt, "config", {}),
        }
        prompt_id = getattr(prompt, "id", None)
        if prompt_id is None and isinstance(prompt, dict):
            prompt_id = prompt.get("id")
        if prompt_id is not None:
            result["id"] = prompt_id

        logger.info(f"Retrieved prompt '{name}' (version={result['version']}, type={prompt_type})")
        return {"data": result, "metadata": {"found": True}}

    except Exception as e:
        logger.error(f"Error fetching prompt '{name}': {e}")
        raise


@_normalize_tool_fields
def get_prompt_unresolved(
    ctx: Context,
    name: str = Field(..., description="The name of the prompt to fetch"),
    label: str | None = Field(
        None,
        description="Label to fetch (e.g., 'production', 'staging'). Mutually exclusive with version.",
    ),
    version: int | None = Field(
        None,
        description="Specific version number to fetch. Mutually exclusive with label.",
    ),
) -> ResponseDict:
    """Fetch a specific prompt by name WITHOUT resolving dependencies.

    Returns raw prompt content with dependency tags intact (e.g., @@@langfusePrompt:name=xxx@@@) when
    the SDK supports resolve=false. Otherwise returns the resolved prompt and marks metadata.resolved=True.
    Useful for analyzing prompt composition and debugging dependency chains.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        name: The name of the prompt to fetch
        label: Optional label to fetch. Cannot be used with version.
        version: Optional specific version number. Cannot be used with label.

    Returns:
        A dictionary containing the raw prompt details with dependency tags preserved.

    Raises:
        ValueError: If both label and version are specified
        LookupError: If prompt not found
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    if label and version:
        raise ValueError("Cannot specify both label and version - they are mutually exclusive")

    try:
        # Use API directly to get unresolved prompt
        api_kwargs: dict[str, Any] = {}
        if label:
            api_kwargs["label"] = label
        if version:
            api_kwargs["version"] = version

        # Access the prompts API directly.
        if not hasattr(_resolve_client(state, ctx), "api") or not hasattr(_resolve_client(state, ctx).api, "prompts"):
            raise RuntimeError("Langfuse SDK does not expose prompts.get; upgrade the SDK to use this tool.")
        if not hasattr(_resolve_client(state, ctx).api.prompts, "get"):
            raise RuntimeError("Langfuse SDK does not expose prompts.get; upgrade the SDK to use this tool.")
        supports_resolve = _prompts_get_supports_resolve(_resolve_client(state, ctx).api.prompts)
        try:
            if supports_resolve:
                prompt_response = _prompts_get(_resolve_client(state, ctx).api.prompts, name=name, resolve=False, **api_kwargs)
            else:
                prompt_response = _prompts_get(_resolve_client(state, ctx).api.prompts, name=name, **api_kwargs)
        except TypeError as e:
            msg = str(e)
            if "resolve" in msg or "unexpected keyword" in msg:
                logger.error("Langfuse SDK does not support resolve=false for prompts.get; cannot fetch unresolved prompt")
                raise RuntimeError("Langfuse SDK does not support resolve=false for prompts.get; upgrade the SDK to use this tool.") from e
            raise

        if prompt_response is None:
            label_msg = f" with label '{label}'" if label else ""
            version_msg = f" with version {version}" if version else ""
            raise LookupError(f"Prompt '{name}' not found{label_msg}{version_msg}")

        # Convert to dict
        raw_prompt = _sdk_object_to_python(prompt_response)

        resolved = not supports_resolve
        if resolved:
            logger.warning("Prompt resolve=false is not supported by the SDK; returning resolved prompt content.")

        logger.info(f"Retrieved prompt '{name}' (version={raw_prompt.get('version')}, resolved={resolved})")
        return {"data": raw_prompt, "metadata": {"found": True, "resolved": resolved}}

    except Exception as e:
        logger.error(f"Error fetching unresolved prompt '{name}': {e}")
        raise


@_normalize_tool_fields
def list_prompts(
    ctx: Context,
    name: str | None = Field(None, description="Filter by exact prompt name"),
    label: str | None = Field(None, description="Filter by label (e.g., 'production', 'staging')"),
    tag: str | None = Field(None, description="Filter by tag"),
    page: int = Field(1, ge=1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, ge=1, le=100, description="Items per page (max 100)"),
) -> ResponseDict:
    """List and filter prompts in the project.

    Returns metadata about prompts including versions, labels, tags, and last updated time.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        name: Optional filter by exact prompt name
        label: Optional filter by label on any version
        tag: Optional filter by tag
        page: Page number for pagination (starts at 1)
        limit: Maximum items per page (max 100)

    Returns:
        A dictionary containing:
        - data: List of prompt metadata objects
        - metadata: Pagination info (page, limit, total)
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        # Build API kwargs
        api_kwargs: dict[str, Any] = {
            "page": page,
            "limit": limit,
        }
        if name:
            api_kwargs["name"] = name
        if label:
            api_kwargs["label"] = label
        if tag:
            api_kwargs["tag"] = tag

        # Call prompts list API
        response = _resolve_client(state, ctx).api.prompts.list(**api_kwargs)

        # Extract items and pagination
        items, pagination = _extract_items_from_response(response)
        raw_prompts = [_sdk_object_to_python(p) for p in items]

        # Simplify each prompt to metadata
        prompt_list = []
        for p in raw_prompts:
            prompt_list.append(
                {
                    "name": p.get("name"),
                    "type": p.get("type"),
                    "versions": p.get("versions", []),
                    "labels": p.get("labels", []),
                    "tags": p.get("tags", []),
                    "lastUpdatedAt": p.get("lastUpdatedAt") or p.get("last_updated_at") or p.get("updatedAt"),
                    # An empty config is a value of its own, so only None falls through
                    "lastConfig": next((p[key] for key in ("lastConfig", "last_config", "config") if p.get(key) is not None), None),
                }
            )

        logger.info(f"Listed {len(prompt_list)} prompts (page={page}, limit={limit})")

        return {
            "data": prompt_list,
            "metadata": {
                "page": page,
                "limit": limit,
                "item_count": len(prompt_list),
                "total": pagination.get("total"),
            },
        }

    except Exception as e:
        logger.error(f"Error listing prompts: {e}")
        raise


@_normalize_tool_fields
def create_text_prompt(
    ctx: Context,
    name: str = Field(..., description="The name of the prompt to create"),
    prompt: str = Field(..., description="Prompt text content (supports {{variables}})"),
    labels: list[str] | None = Field(None, description="Labels to assign (e.g., ['production', 'staging'])"),
    config: dict[str, Any] | None = Field(None, description="Optional JSON config (e.g., {model: 'gpt-4', temperature: 0.7})"),
    tags: list[str] | None = Field(None, description="Optional tags for organization (e.g., ['experimental', 'v2'])"),
    commit_message: str | None = Field(None, description="Optional commit message describing the changes"),
) -> ResponseDict:
    """Create a new text prompt version in Langfuse.

    Prompts are immutable; creating a new version is the only way to update prompt content.
    Labels are unique across versions - assigning a label here will move it from other versions.
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        labels = _normalize_field_default(labels)
        tags = _normalize_field_default(tags)
        config = _normalize_field_default(config)
        commit_message = _normalize_field_default(commit_message)

        if labels is not None and not isinstance(labels, list):
            raise ValueError("labels must be a list of strings")
        if labels is not None and not all(isinstance(label, str) for label in labels):
            raise ValueError("labels must be a list of strings")
        if labels is not None and not all(isinstance(label, str) for label in labels):
            raise ValueError("labels must be a list of strings")
        if tags is not None and not isinstance(tags, list):
            raise ValueError("tags must be a list of strings")
        if tags is not None and not all(isinstance(tag, str) for tag in tags):
            raise ValueError("tags must be a list of strings")
        if config is not None and not isinstance(config, dict):
            raise ValueError("config must be a JSON object")
        if commit_message is not None and not isinstance(commit_message, str):
            raise ValueError("commit_message must be a string")

        create_kwargs: dict[str, Any] = {
            "name": name,
            "prompt": prompt,
            "labels": labels or [],
            "tags": tags,
            "type": "text",
            "config": config or {},
        }
        if commit_message is not None:
            create_kwargs["commit_message"] = commit_message

        created_prompt = _resolve_client(state, ctx).create_prompt(**create_kwargs)

        result = {
            "name": getattr(created_prompt, "name", name),
            "version": getattr(created_prompt, "version", None),
            "type": "text",
            "prompt": getattr(created_prompt, "prompt", prompt),
            "labels": getattr(created_prompt, "labels", labels or []),
            "tags": getattr(created_prompt, "tags", tags or []),
            "config": getattr(created_prompt, "config", config or {}),
        }
        if hasattr(created_prompt, "commit_message"):
            result["commit_message"] = getattr(created_prompt, "commit_message", commit_message)
        if hasattr(created_prompt, "id"):
            result["id"] = getattr(created_prompt, "id")

        logger.info(f"Created text prompt '{result['name']}' (version={result['version']})")
        return {"data": result, "metadata": {"created": True}}

    except Exception as e:
        logger.error(f"Error creating text prompt '{name}': {e}")
        raise


@_normalize_tool_fields
def create_chat_prompt(
    ctx: Context,
    name: str = Field(..., description="The name of the prompt to create"),
    prompt: list[dict[str, Any]] = Field(
        ..., description="Chat messages in the format [{role: 'system'|'user'|'assistant', content: '...'}]"
    ),
    labels: list[str] | None = Field(None, description="Labels to assign (e.g., ['production', 'staging'])"),
    config: dict[str, Any] | None = Field(None, description="Optional JSON config (e.g., {model: 'gpt-4', temperature: 0.7})"),
    tags: list[str] | None = Field(None, description="Optional tags for organization (e.g., ['experimental', 'v2'])"),
    commit_message: str | None = Field(None, description="Optional commit message describing the changes"),
) -> ResponseDict:
    """Create a new chat prompt version in Langfuse.

    Chat prompts are arrays of role/content messages. Prompts are immutable; create a new
    version to update content. Labels are unique across versions.
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        labels = _normalize_field_default(labels)
        tags = _normalize_field_default(tags)
        config = _normalize_field_default(config)
        commit_message = _normalize_field_default(commit_message)

        if labels is not None and not isinstance(labels, list):
            raise ValueError("labels must be a list of strings")
        if labels is not None and not all(isinstance(label, str) for label in labels):
            raise ValueError("labels must be a list of strings")
        if tags is not None and not isinstance(tags, list):
            raise ValueError("tags must be a list of strings")
        if tags is not None and not all(isinstance(tag, str) for tag in tags):
            raise ValueError("tags must be a list of strings")
        if config is not None and not isinstance(config, dict):
            raise ValueError("config must be a JSON object")
        if commit_message is not None and not isinstance(commit_message, str):
            raise ValueError("commit_message must be a string")

        create_kwargs: dict[str, Any] = {
            "name": name,
            "prompt": prompt,
            "labels": labels or [],
            "tags": tags,
            "type": "chat",
            "config": config or {},
        }
        if commit_message is not None:
            create_kwargs["commit_message"] = commit_message

        created_prompt = _resolve_client(state, ctx).create_prompt(**create_kwargs)

        prompt_content = None
        if hasattr(created_prompt, "prompt"):
            prompt_content = getattr(created_prompt, "prompt")
        elif hasattr(created_prompt, "messages"):
            prompt_content = getattr(created_prompt, "messages")

        result = {
            "name": getattr(created_prompt, "name", name),
            "version": getattr(created_prompt, "version", None),
            "type": "chat",
            "prompt": prompt_content if prompt_content is not None else prompt,
            "labels": getattr(created_prompt, "labels", labels or []),
            "tags": getattr(created_prompt, "tags", tags or []),
            "config": getattr(created_prompt, "config", config or {}),
        }
        if hasattr(created_prompt, "commit_message"):
            result["commit_message"] = getattr(created_prompt, "commit_message", commit_message)
        if hasattr(created_prompt, "id"):
            result["id"] = getattr(created_prompt, "id")

        logger.info(f"Created chat prompt '{result['name']}' (version={result['version']})")
        return {"data": result, "metadata": {"created": True}}

    except Exception as e:
        logger.error(f"Error creating chat prompt '{name}': {e}")
        raise


@_normalize_tool_fields
def update_prompt_labels(
    ctx: Context,
    name: str = Field(..., description="The name of the prompt to update"),
    version: int = Field(..., ge=1, description="The prompt version to update"),
    labels: list[str] = Field(
        ...,
        description=(
            "Labels to add to this version (can be empty to add none). Existing labels are preserved; labels are unique across versions."
        ),
    ),
) -> ResponseDict:
    """Update labels for a specific prompt version.

    This is the only supported mutation for existing prompts. Provided labels are added
    to the version (existing labels are preserved). Labels are unique across versions,
    and the 'latest' label is managed by Langfuse.
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        if labels is not None and not isinstance(labels, list):
            raise ValueError("labels must be a list of strings")
        labels_list = list(labels or [])

        def _merge_labels(existing: list[str], additions: list[str]) -> list[str]:
            return list(dict.fromkeys([*additions, *existing]))

        def _get_existing_labels() -> list[str]:
            try:
                if hasattr(_resolve_client(state, ctx), "get_prompt"):
                    prompt_obj = _resolve_client(state, ctx).get_prompt(name=name, version=version)
                elif hasattr(_resolve_client(state, ctx), "api") and hasattr(_resolve_client(state, ctx).api, "prompts"):
                    prompt_obj = _prompts_get(_resolve_client(state, ctx).api.prompts, name=name, version=version)
                else:
                    prompt_obj = None
            except Exception as exc:
                logger.warning(f"Unable to fetch existing labels for prompt '{name}' version {version}: {exc}")
                prompt_obj = None

            if prompt_obj is None:
                return []

            if isinstance(prompt_obj, dict):
                existing = prompt_obj.get("labels") or []
            else:
                existing = getattr(prompt_obj, "labels", []) or []
            return list(existing)

        def _try_update(update_fn: Any) -> Any | None:
            try:
                return update_fn(name=name, version=version, new_labels=labels_list)
            except TypeError:
                pass
            try:
                return update_fn(name=name, version=version, newLabels=labels_list)
            except TypeError:
                pass
            merged = _merge_labels(_get_existing_labels(), labels_list)
            try:
                return update_fn(name=name, version=version, labels=merged)
            except TypeError:
                return None

        updated_prompt = None
        if hasattr(_resolve_client(state, ctx), "update_prompt"):
            updated_prompt = _try_update(_resolve_client(state, ctx).update_prompt)
        elif hasattr(_resolve_client(state, ctx), "api"):
            api = _resolve_client(state, ctx).api
            for attr in ("prompt_version", "promptVersion", "prompt_versions", "promptVersions"):
                if not hasattr(api, attr):
                    continue
                updater = getattr(api, attr)
                if not hasattr(updater, "update"):
                    continue
                updated_prompt = _try_update(updater.update)
                if updated_prompt is not None:
                    break

        if updated_prompt is None:
            raise RuntimeError("Langfuse SDK does not expose a prompt label update method; upgrade the SDK to use this tool.")

        result = {
            "name": getattr(updated_prompt, "name", name),
            "version": getattr(updated_prompt, "version", version),
            "labels": getattr(updated_prompt, "labels", labels),
        }
        if hasattr(updated_prompt, "id"):
            result["id"] = getattr(updated_prompt, "id")

        logger.info(f"Updated labels for prompt '{result['name']}' (version={result['version']})")
        return {"data": result, "metadata": {"updated": True}}

    except Exception as e:
        logger.error(f"Error updating labels for prompt '{name}' (version={version}): {e}")
        raise


# ─────────────────────────────────────────────────────────────────────────────
# Dataset Tools
# ─────────────────────────────────────────────────────────────────────────────


@_normalize_tool_fields
def list_datasets(
    ctx: Context,
    page: int = Field(1, ge=1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, ge=1, le=100, description="Items per page (max 100)"),
) -> ResponseDict:
    """List all datasets in the project with pagination.

    Returns metadata about datasets including name, description, item count, and timestamps.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        page: Page number for pagination (starts at 1)
        limit: Maximum items per page (max 100)

    Returns:
        A dictionary containing:
        - data: List of dataset metadata objects
        - metadata: Pagination info (page, limit, total)
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        # Normalize pagination fields that may be FieldInfo when called directly
        page = _normalize_field_default(page) or 1
        limit = _normalize_field_default(limit) or 50

        response = _resolve_client(state, ctx).api.datasets.list(page=page, limit=limit)

        items, pagination = _extract_items_from_response(response)
        raw_datasets = [_sdk_object_to_python(d) for d in items]

        dataset_list = []
        for d in raw_datasets:
            dataset_list.append(
                {
                    "id": d.get("id"),
                    "name": d.get("name"),
                    "description": d.get("description"),
                    "metadata": d.get("metadata"),
                    "projectId": d.get("projectId") or d.get("project_id"),
                    "createdAt": d.get("createdAt") or d.get("created_at"),
                    "updatedAt": d.get("updatedAt") or d.get("updated_at"),
                }
            )

        logger.info(f"Listed {len(dataset_list)} datasets (page={page}, limit={limit})")

        return {
            "data": dataset_list,
            "metadata": {
                "page": page,
                "limit": limit,
                "item_count": len(dataset_list),
                "total": pagination.get("total"),
            },
        }

    except Exception as e:
        logger.error(f"Error listing datasets: {e}")
        raise


@_normalize_tool_fields
def get_dataset(
    ctx: Context,
    name: str = Field(..., description="The name of the dataset to fetch"),
) -> ResponseDict:
    """Get a specific dataset by name.

    Retrieves dataset details including metadata and item count.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        name: The name of the dataset to fetch

    Returns:
        A dictionary containing dataset details:
        - id: Unique dataset identifier
        - name: Dataset name
        - description: Dataset description
        - metadata: Custom metadata
        - items: List of dataset items (if included by the API)
        - runs: List of dataset runs (if included by the API)
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        dataset = _resolve_client(state, ctx).api.datasets.get(dataset_name=name)

        if dataset is None:
            raise LookupError(f"Dataset '{name}' not found")

        result = _sdk_object_to_python(dataset)

        logger.info(f"Fetched dataset '{name}'")

        return {
            "data": result,
            "metadata": {"name": name},
        }

    except Exception as e:
        logger.error(f"Error fetching dataset '{name}': {e}")
        raise


@_normalize_tool_fields
def list_dataset_items(
    ctx: Context,
    dataset_name: str = Field(..., description="The name of the dataset to list items from"),
    source_trace_id: str | None = Field(None, description="Filter by source trace ID"),
    source_observation_id: str | None = Field(None, description="Filter by source observation ID"),
    page: int = Field(1, ge=1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, ge=1, le=100, description="Items per page (max 100)"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description="Output format: 'compact' truncates, 'full_json_string' returns full data, 'full_json_file' writes to file",
    ),
) -> ResponseDict | str:
    """List items in a dataset with pagination and optional filtering.

    Returns dataset items with their input, expected output, and metadata.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        dataset_name: The name of the dataset to list items from
        source_trace_id: Optional filter by source trace ID
        source_observation_id: Optional filter by source observation ID
        page: Page number for pagination (starts at 1)
        limit: Maximum items per page (max 100)
        output_mode: How to format the response data

    Returns:
        A dictionary containing:
        - data: List of dataset item objects
        - metadata: Pagination info (page, limit, total, dataset_name)
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        # Normalize optional fields that may be FieldInfo when called directly
        source_trace_id = _normalize_field_default(source_trace_id)
        source_observation_id = _normalize_field_default(source_observation_id)
        page = _normalize_field_default(page) or 1
        limit = _normalize_field_default(limit) or 50

        api_kwargs: dict[str, Any] = {
            "dataset_name": dataset_name,
            "page": page,
            "limit": limit,
        }
        if source_trace_id:
            api_kwargs["source_trace_id"] = source_trace_id
        if source_observation_id:
            api_kwargs["source_observation_id"] = source_observation_id

        response = _resolve_client(state, ctx).api.dataset_items.list(**api_kwargs)

        items, pagination = _extract_items_from_response(response)
        raw_items = [_sdk_object_to_python(item) for item in items]

        mode = _ensure_output_mode(output_mode)
        processed_items, file_meta = process_data_with_mode(raw_items, mode, f"dataset_items_{dataset_name}", state)

        logger.info(f"Listed {len(raw_items)} items from dataset '{dataset_name}' (page={page}, limit={limit})")

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_items

        metadata_block = {
            "dataset_name": dataset_name,
            "page": page,
            "limit": limit,
            "item_count": len(raw_items),
            "total": pagination.get("total"),
            "output_mode": mode.value,
        }
        if file_meta:
            metadata_block.update(file_meta)

        return {
            "data": processed_items,
            "metadata": metadata_block,
        }

    except Exception as e:
        logger.error(f"Error listing items from dataset '{dataset_name}': {e}")
        raise


@_normalize_tool_fields
def get_dataset_item(
    ctx: Context,
    item_id: str = Field(..., description="The ID of the dataset item to fetch"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description="Output format: 'compact' truncates, 'full_json_string' returns full data, 'full_json_file' writes to file",
    ),
) -> ResponseDict | str:
    """Get a specific dataset item by ID.

    Retrieves the full dataset item including input, expected output, metadata, and linked traces.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        item_id: The ID of the dataset item to fetch
        output_mode: How to format the response data

    Returns:
        A dictionary containing the dataset item details:
        - id: Unique item identifier
        - datasetId: Parent dataset ID
        - input: Input data for the item
        - expectedOutput: Expected output data
        - metadata: Custom metadata
        - sourceTraceId: Linked trace ID (if any)
        - sourceObservationId: Linked observation ID (if any)
        - status: Item status (ACTIVE or ARCHIVED)
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        item = _resolve_client(state, ctx).api.dataset_items.get(id=item_id)

        if item is None:
            raise LookupError(f"Dataset item '{item_id}' not found")

        result = _sdk_object_to_python(item)

        mode = _ensure_output_mode(output_mode)
        processed_result, file_meta = process_data_with_mode(result, mode, f"dataset_item_{item_id}", state)

        logger.info(f"Fetched dataset item '{item_id}'")

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_result

        metadata_block = {"item_id": item_id, "output_mode": mode.value}
        if file_meta:
            metadata_block.update(file_meta)

        return {
            "data": processed_result,
            "metadata": metadata_block,
        }

    except Exception as e:
        logger.error(f"Error fetching dataset item '{item_id}': {e}")
        raise


@_normalize_tool_fields
def create_dataset(
    ctx: Context,
    name: str = Field(..., description="Name for the new dataset (must be unique in project)"),
    description: str | None = Field(None, description="Optional description of the dataset"),
    metadata: dict[str, Any] | None = Field(None, description="Optional custom metadata as key-value pairs"),
) -> ResponseDict:
    """Create a new dataset in the project.

    Datasets are used to store evaluation test cases with input/expected output pairs.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        name: Name for the new dataset (must be unique)
        description: Optional description
        metadata: Optional custom metadata

    Returns:
        A dictionary containing the created dataset details:
        - id: Unique dataset identifier
        - name: Dataset name
        - description: Dataset description
        - metadata: Custom metadata
        - createdAt: Creation timestamp
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        # Normalize optional fields that may be FieldInfo when called directly
        description = _normalize_field_default(description)
        metadata = _normalize_field_default(metadata)

        kwargs: dict[str, Any] = {"name": name}
        if description is not None:
            kwargs["description"] = description
        if metadata is not None:
            kwargs["metadata"] = metadata

        # Both supported SDKs (v3 ≥3.11.2, v4 ≥4.0.0) expose the top-level
        # ``Langfuse.create_dataset`` shortcut, so we don't ship a v3/v4 fallback
        # for ``api.datasets.create`` that would never run in practice.
        if not hasattr(_resolve_client(state, ctx), "create_dataset"):
            raise RuntimeError("Unsupported Langfuse client: missing top-level create_dataset() shortcut")
        dataset = _resolve_client(state, ctx).create_dataset(**kwargs)

        result = _sdk_object_to_python(dataset)

        logger.info(f"Created dataset '{name}'")

        return {
            "data": result,
            "metadata": {"created": True, "name": name},
        }

    except Exception as e:
        logger.error(f"Error creating dataset '{name}': {e}")
        raise


@_normalize_tool_fields
def create_dataset_item(
    ctx: Context,
    dataset_name: str = Field(..., description="Name of the dataset to add the item to"),
    input: Any = Field(None, description="Input data for the dataset item (any JSON-serializable value)"),
    expected_output: Any = Field(None, description="Expected output data for evaluation (any JSON-serializable value)"),
    metadata: dict[str, Any] | None = Field(None, description="Optional custom metadata as key-value pairs"),
    source_trace_id: str | None = Field(None, description="Optional trace ID to link this item to"),
    source_observation_id: str | None = Field(None, description="Optional observation ID to link this item to"),
    item_id: str | None = Field(None, description="Optional custom ID for the item (for upsert behavior)"),
    status: Literal["ACTIVE", "ARCHIVED"] | None = Field(None, description="Item status (default: ACTIVE)"),
) -> ResponseDict:
    """Create a new item in a dataset, or update if item_id already exists.

    Dataset items store input/expected output pairs for evaluation. If item_id is provided
    and already exists, the item will be updated (upsert behavior).

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        dataset_name: Name of the target dataset
        input: Input data for the item
        expected_output: Expected output for evaluation
        metadata: Optional custom metadata
        source_trace_id: Optional linked trace ID
        source_observation_id: Optional linked observation ID
        item_id: Optional custom ID (enables upsert)
        status: Item status (ACTIVE or ARCHIVED)

    Returns:
        A dictionary containing the created/updated item details
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        # Normalize optional fields that may be FieldInfo when called directly
        input = _normalize_field_default(input)
        expected_output = _normalize_field_default(expected_output)
        metadata = _normalize_field_default(metadata)
        source_trace_id = _normalize_field_default(source_trace_id)
        source_observation_id = _normalize_field_default(source_observation_id)
        item_id = _normalize_field_default(item_id)
        status = _normalize_field_default(status)

        kwargs: dict[str, Any] = {"dataset_name": dataset_name}
        if input is not None:
            kwargs["input"] = input
        if expected_output is not None:
            kwargs["expected_output"] = expected_output
        if metadata is not None:
            kwargs["metadata"] = metadata
        if source_trace_id is not None:
            kwargs["source_trace_id"] = source_trace_id
        if source_observation_id is not None:
            kwargs["source_observation_id"] = source_observation_id
        if item_id is not None:
            kwargs["id"] = item_id
        if status is not None:
            kwargs["status"] = status

        # As with create_dataset above, both supported SDKs expose the top-level
        # ``Langfuse.create_dataset_item`` shortcut, so the api-level fallback
        # would never run for any supported client.
        if not hasattr(_resolve_client(state, ctx), "create_dataset_item"):
            raise RuntimeError("Unsupported Langfuse client: missing top-level create_dataset_item() shortcut")
        item = _resolve_client(state, ctx).create_dataset_item(**kwargs)

        result = _sdk_object_to_python(item)

        logger.info(f"Created/updated dataset item in '{dataset_name}' (id={result.get('id')})")

        return {
            "data": result,
            "metadata": {"created": True, "dataset_name": dataset_name, "item_id": result.get("id")},
        }

    except Exception as e:
        logger.error(f"Error creating dataset item in '{dataset_name}': {e}")
        raise


@_normalize_tool_fields
def delete_dataset_item(
    ctx: Context,
    item_id: str = Field(..., description="The ID of the dataset item to delete"),
) -> ResponseDict:
    """Delete a dataset item by ID.

    This is a permanent deletion and cannot be undone.

    Args:
        ctx: Context object containing lifespan context with Langfuse client
        item_id: The ID of the dataset item to delete

    Returns:
        A dictionary confirming the deletion
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        response = _resolve_client(state, ctx).api.dataset_items.delete(id=item_id)

        result = _sdk_object_to_python(response) if response else {}

        logger.info(f"Deleted dataset item '{item_id}'")

        return {
            "data": result,
            "metadata": {"deleted": True, "item_id": item_id},
        }

    except Exception as e:
        logger.error(f"Error deleting dataset item '{item_id}': {e}")
        raise


EXPERIMENTS_EARLIEST_START = datetime(2000, 1, 1, tzinfo=timezone.utc)
EXPERIMENTS_PAGE_LIMIT = 100
TRACE_DELETE_BATCH_LIMIT = 1000
ERR_EXPERIMENTS_SDK_UPGRADE = "ERR_LANGFUSE_EXPERIMENTS_SDK_UPGRADE"
ERR_EXPERIMENTS_READ_UNAVAILABLE = "ERR_LANGFUSE_EXPERIMENTS_READ_UNAVAILABLE"
ERR_RUN_ITEM_CREATE_REMOVED = "ERR_LANGFUSE_RUN_ITEM_CREATE_REMOVED"
ERR_RUN_DELETE_REQUIRES_TRACES = "ERR_LANGFUSE_RUN_DELETE_REQUIRES_TRACES"
ERR_EXPERIMENT_ITEM_SCOPE = "ERR_LANGFUSE_EXPERIMENT_ITEM_SCOPE"


def _experiment_start(dataset: Any) -> datetime:
    """Use the dataset creation time, or 2000-01-01 UTC when it is unavailable."""
    row = _sdk_object_to_python(dataset)
    created_at = row.get("created_at") if isinstance(row, dict) else None
    return _coerce_optional_datetime(created_at, "dataset.created_at") or EXPERIMENTS_EARLIEST_START


def _dataset_for_id(client: Any, dataset_id: str) -> Any | None:
    """Find dataset metadata by ID through the SDK's page-based dataset listing."""
    for page in range(1, V2_SCAN_MAX_REQUESTS + 1):
        response = client.api.datasets.list(page=page, limit=EXPERIMENTS_PAGE_LIMIT)
        rows, _ = _extract_items_from_response(response)
        for row in rows:
            item = _sdk_object_to_python(row)
            if isinstance(item, dict) and item.get("id") == dataset_id:
                return item
        if len(rows) < EXPERIMENTS_PAGE_LIMIT:
            return None
    raise RuntimeError(f"{ERR_V2_SCAN_LIMIT}: dataset lookup exceeded {V2_SCAN_MAX_REQUESTS} pages")


def _experiment_by_name(
    method: Callable[..., Any],
    *,
    dataset_id: str,
    run_name: str,
    from_start_time: datetime,
    fields: str = "core,metadata,scores",
) -> dict[str, Any] | None:
    """Find one experiment within a dataset without accepting an ambiguous name."""
    rows = _v2_collect(
        method,
        limit=EXPERIMENTS_PAGE_LIMIT,
        fields=fields,
        dataset_id=dataset_id,
        name=run_name if "," not in run_name else None,
        from_start_time=from_start_time,
    )
    matches = [row for row in rows if isinstance(row, dict) and row.get("dataset_id") == dataset_id and row.get("name") == run_name]
    if len(matches) > 1:
        raise RuntimeError(f"Multiple experiments named '{run_name}' exist in dataset '{dataset_id}'")
    return matches[0] if matches else None


def _experiment_item_as_run_item(row: dict[str, Any]) -> dict[str, Any]:
    """Keep new experiment-item fields and add equivalent legacy run-item keys."""
    item = dict(row)
    for old, new in (
        ("dataset_id", "experiment_dataset_id"),
        ("dataset_item_id", "experiment_item_id"),
        ("dataset_run_id", "experiment_id"),
        ("dataset_run_name", "experiment_name"),
        ("run_name", "experiment_name"),
        ("run_description", "experiment_description"),
        ("dataset_version", "experiment_item_version"),
    ):
        if new in row:
            item[old] = row[new]
    return item


def _check_experiment_item_scope(items: list[Any], *, experiment_id: str, dataset_id: str) -> None:
    """Reject missing or foreign item ownership before using a server-filtered result."""
    for item in items:
        if (
            not isinstance(item, dict)
            or item.get("experiment_id") != experiment_id
            or (item.get("experiment_dataset_id") is not None and item["experiment_dataset_id"] != dataset_id)
        ):
            raise RuntimeError(f"{ERR_EXPERIMENT_ITEM_SCOPE}: experiment item does not belong to the requested run and dataset")


def _legacy_experiment_read_error(exc: Exception, *, has_probe: bool) -> None:
    """Explain a missing legacy read route without claiming it succeeded."""
    if _route_missing(exc):
        if has_probe:
            raise RuntimeError(
                f"{ERR_EXPERIMENTS_READ_UNAVAILABLE}: server serves neither experiments nor legacy dataset-run reads"
            ) from exc
        raise RuntimeError(f"{ERR_EXPERIMENTS_SDK_UPGRADE}: upgrade langfuse to >=4.13.1 for experiment reads") from exc
    raise exc


@_normalize_tool_fields
def list_dataset_runs(
    ctx: Context,
    dataset_name: str = Field(..., description="The name of the dataset to list runs from"),
    page: int = Field(1, ge=1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, ge=1, le=100, description="Items per page (max 100)"),
) -> ResponseDict:
    """List runs for a dataset by dataset name."""
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        page = _normalize_field_default(page) or 1
        limit = _normalize_field_default(limit) or 50

        client = _resolve_client(state, ctx)
        methods = _compat.get_experiments_methods(client)
        if methods is not None:
            dataset = client.api.datasets.get(dataset_name)
            if not dataset:
                raise LookupError(f"Dataset '{dataset_name}' not found")
            dataset_row = _sdk_object_to_python(dataset)
            try:
                runs, cursor = _v2_page(
                    methods[0],
                    page=page,
                    limit=limit,
                    fields="core,metadata,scores",
                    dataset_id=dataset_row["id"],
                    from_start_time=_experiment_start(dataset_row),
                )
            except Exception as exc:
                if not _route_missing(exc):
                    raise
            else:
                return {
                    "data": [{**row, "dataset_name": dataset_name} for row in runs],
                    "metadata": {
                        "dataset_name": dataset_name,
                        "page": page,
                        "limit": limit,
                        "item_count": len(runs),
                        "total": None,
                        "next_page": page + 1 if cursor else None,
                    },
                }

        try:
            response = _legacy_route(client, "datasets.get_runs")(dataset_name, page=page, limit=limit)
        except Exception as exc:
            _legacy_experiment_read_error(exc, has_probe=methods is not None)
        items, pagination = _extract_items_from_response(response)
        runs = [_sdk_object_to_python(item) for item in items]

        logger.info(f"Listed {len(runs)} dataset runs for '{dataset_name}' (page={page}, limit={limit})")

        return {
            "data": runs,
            "metadata": {
                "dataset_name": dataset_name,
                "page": page,
                "limit": limit,
                "item_count": len(runs),
                "total": pagination.get("total"),
            },
        }
    except Exception as e:
        logger.error(f"Error listing dataset runs for '{dataset_name}': {e}")
        raise


@_normalize_tool_fields
def get_dataset_run(
    ctx: Context,
    dataset_name: str = Field(..., description="The name of the dataset that owns the run"),
    run_name: str = Field(..., description="The dataset run name to fetch"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description="Output format: 'compact' truncates, 'full_json_string' returns full data, 'full_json_file' writes to file",
    ),
) -> ResponseDict | str:
    """Get a dataset run, including any run items returned by the SDK."""
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        client = _resolve_client(state, ctx)
        methods = _compat.get_experiments_methods(client)
        result: Any = None
        legacy_needed = methods is None
        if methods is not None:
            dataset = client.api.datasets.get(dataset_name)
            if not dataset:
                raise LookupError(f"Dataset '{dataset_name}' not found")
            dataset_row = _sdk_object_to_python(dataset)
            start = _experiment_start(dataset_row)
            try:
                run = _experiment_by_name(methods[0], dataset_id=dataset_row["id"], run_name=run_name, from_start_time=start)
                if run is not None:
                    items = _v2_collect(
                        methods[1],
                        limit=EXPERIMENTS_PAGE_LIMIT,
                        fields="core,dataset,io,metadata,itemMetadata,experimentMetadata,scores",
                        experiment_id=run["id"],
                        from_start_time=start,
                    )
                    _check_experiment_item_scope(items, experiment_id=run["id"], dataset_id=dataset_row["id"])
                    run_items = [_experiment_item_as_run_item(item) for item in items]
                    result = {**run, "dataset_name": dataset_name, "dataset_run_items": run_items, "items": run_items}
            except Exception as exc:
                if not _route_missing(exc):
                    raise
                legacy_needed = True
        if legacy_needed:
            try:
                result = _sdk_object_to_python(_legacy_route(client, "datasets.get_run")(dataset_name, run_name))
            except Exception as exc:
                _legacy_experiment_read_error(exc, has_probe=methods is not None)
        if not result:
            raise LookupError(f"Dataset run '{run_name}' not found in dataset '{dataset_name}'")

        mode = _ensure_output_mode(output_mode)
        processed_result, file_meta = process_data_with_mode(result, mode, f"dataset_run_{dataset_name}_{run_name}", state)

        logger.info(f"Fetched dataset run '{run_name}' from '{dataset_name}'")

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_result

        metadata_block = {"dataset_name": dataset_name, "run_name": run_name, "output_mode": mode.value}
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_result, "metadata": metadata_block}
    except Exception as e:
        logger.error(f"Error fetching dataset run '{run_name}' from '{dataset_name}': {e}")
        raise


@_normalize_tool_fields
def list_dataset_run_items(
    ctx: Context,
    dataset_id: str = Field(..., description="Dataset ID that owns the run items"),
    run_name: str = Field(..., description="Dataset run name to list items from"),
    page: int = Field(1, ge=1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, ge=1, le=100, description="Items per page (max 100)"),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description="Output format: 'compact' truncates, 'full_json_string' returns full data, 'full_json_file' writes to file",
    ),
) -> ResponseDict | str:
    """List dataset run items by dataset ID and run name."""
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        page = _normalize_field_default(page) or 1
        limit = _normalize_field_default(limit) or 50

        client = _resolve_client(state, ctx)
        methods = _compat.get_experiments_methods(client)
        legacy_needed = methods is None
        if methods is not None:
            dataset = _dataset_for_id(client, dataset_id)
            try:
                start = _experiment_start(dataset)
                run = _experiment_by_name(methods[0], dataset_id=dataset_id, run_name=run_name, from_start_time=start, fields="core")
                if run is None:
                    rows, cursor = [], None
                else:
                    rows, cursor = _v2_page(
                        methods[1],
                        page=page,
                        limit=limit,
                        fields="core,dataset,io,metadata,itemMetadata,experimentMetadata,scores",
                        experiment_id=run["id"],
                        from_start_time=start,
                    )
                    _check_experiment_item_scope(rows, experiment_id=run["id"], dataset_id=dataset_id)
            except Exception as exc:
                if not _route_missing(exc):
                    raise
                legacy_needed = True
            else:
                raw_items = [_experiment_item_as_run_item(row) for row in rows]
                pagination = {"total": None, "next_page": page + 1 if cursor else None}
        if legacy_needed:
            try:
                response = _legacy_route(client, "dataset_run_items.list")(dataset_id=dataset_id, run_name=run_name, page=page, limit=limit)
            except Exception as exc:
                _legacy_experiment_read_error(exc, has_probe=methods is not None)
            items, pagination = _extract_items_from_response(response)
            raw_items = [_sdk_object_to_python(item) for item in items]

        mode = _ensure_output_mode(output_mode)
        processed_items, file_meta = process_data_with_mode(raw_items, mode, f"dataset_run_items_{dataset_id}_{run_name}", state)

        logger.info(f"Listed {len(raw_items)} dataset run items for dataset '{dataset_id}' run '{run_name}'")

        if mode == OutputMode.FULL_JSON_STRING:
            return processed_items

        metadata_block = {
            "dataset_id": dataset_id,
            "run_name": run_name,
            "page": page,
            "limit": limit,
            "item_count": len(raw_items),
            "total": pagination.get("total"),
            "output_mode": mode.value,
        }
        if pagination.get("next_page") is not None:
            metadata_block["next_page"] = pagination["next_page"]
        if file_meta:
            metadata_block.update(file_meta)

        return {"data": processed_items, "metadata": metadata_block}
    except Exception as e:
        logger.error(f"Error listing dataset run items for dataset '{dataset_id}' run '{run_name}': {e}")
        raise


@_normalize_tool_fields
def create_dataset_run_item(
    ctx: Context,
    run_name: str = Field(..., description="Dataset run name to append this item to"),
    dataset_item_id: str = Field(..., description="Dataset item ID to include in the run"),
    run_description: str | None = Field(None, description="Optional run description"),
    metadata: dict[str, Any] | None = Field(None, description="Optional run-item metadata"),
    observation_id: str | None = Field(None, description="Optional observation ID linked to this run item"),
    trace_id: str | None = Field(None, description="Optional trace ID linked to this run item"),
) -> ResponseDict:
    """Create a dataset run item and flush the ingestion write.

    If this legacy API is gone, use the SDK experiment runner or OTel ingestion; neither can link an existing trace through this API.
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        run_description = _normalize_field_default(run_description)
        metadata = _normalize_field_default(metadata)
        observation_id = _normalize_field_default(observation_id)
        trace_id = _normalize_field_default(trace_id)

        body_kwargs: dict[str, Any] = {
            "run_name": run_name,
            "dataset_item_id": dataset_item_id,
        }
        if run_description is not None:
            body_kwargs["run_description"] = run_description
        if metadata is not None:
            body_kwargs["metadata"] = metadata
        if observation_id is not None:
            body_kwargs["observation_id"] = observation_id
        if trace_id is not None:
            body_kwargs["trace_id"] = trace_id

        client = _resolve_client(state, ctx)
        try:
            response = _compat.call_with_request_or_kwargs(
                _legacy_route(client, "dataset_run_items.create"),
                lambda: _build_create_dataset_run_item_request(**body_kwargs),
                **body_kwargs,
            )
        except Exception as exc:
            if _route_missing(exc):
                raise RuntimeError(
                    f"{ERR_RUN_ITEM_CREATE_REMOVED}: Langfuse removed the API that links an existing trace to a run; "
                    "use the SDK experiment runner or OTel ingestion"
                ) from exc
            raise
        if hasattr(client, "flush"):
            client.flush()

        result = _sdk_object_to_python(response) if response is not None else _sdk_object_to_python(body_kwargs)

        logger.info(f"Submitted dataset run item for run '{run_name}' dataset_item_id='{dataset_item_id}'")

        return {
            "data": result,
            "metadata": {
                "submitted": True,
                "run_name": run_name,
                "dataset_item_id": dataset_item_id,
                "submitted_fields": sorted(body_kwargs.keys()),
            },
        }
    except Exception as e:
        logger.error(f"Error creating dataset run item for run '{run_name}' item '{dataset_item_id}': {e}")
        raise


def _build_create_dataset_run_item_request(**kwargs: Any) -> Any:
    """Construct the v3 ``CreateDatasetRunItemRequest`` body for dataset-run item writes."""
    return _compat.resolve_request_model(
        "dataset_run_items",
        "create_dataset_run_item_request",
        "CreateDatasetRunItemRequest",
    )(**kwargs)


@_normalize_tool_fields
def delete_dataset_run(
    ctx: Context,
    dataset_name: str = Field(..., description="The name of the dataset that owns the run"),
    run_name: str = Field(..., description="The dataset run name to delete"),
    delete_traces: bool = Field(False, description="Allow trace deletion when the legacy run-delete route is unavailable"),
) -> ResponseDict:
    """Delete a run through the legacy route, or explicitly delete its traces after removal.

    Trace deletion also removes observations and related scores. Set delete_traces=True to allow this broader replacement.
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    try:
        client = _resolve_client(state, ctx)
        delete_traces = _normalize_field_default(delete_traces)
        if delete_traces is None:
            delete_traces = False
        if not isinstance(delete_traces, bool):
            raise TypeError("delete_traces must be a boolean")
        try:
            response = _legacy_route(client, "datasets.delete_run")(dataset_name, run_name)
        except Exception as exc:
            if not _route_missing(exc):
                raise
        else:
            logger.info(f"Deleted dataset run '{run_name}' from '{dataset_name}' through the legacy route")
            return {
                "data": _sdk_object_to_python(response) if response else {},
                "metadata": {"deleted": True, "dataset_name": dataset_name, "run_name": run_name},
            }

        if not delete_traces:
            raise RuntimeError(
                f"{ERR_RUN_DELETE_REQUIRES_TRACES}: the replacement deletes the run's traces, observations and scores; "
                "pass delete_traces=True to allow it"
            )
        methods = _compat.get_experiments_methods(client)
        if methods is None:
            raise RuntimeError(f"{ERR_EXPERIMENTS_SDK_UPGRADE}: upgrade langfuse to >=4.13.1 for experiment reads")
        delete_multiple = getattr(client.api.trace, "delete_multiple", None)
        if not callable(delete_multiple):
            raise RuntimeError("Langfuse SDK has no trace.delete_multiple method")

        dataset = client.api.datasets.get(dataset_name)
        if not dataset:
            raise LookupError(f"Dataset '{dataset_name}' not found")
        dataset_row = _sdk_object_to_python(dataset)
        start = _experiment_start(dataset_row)
        run = _experiment_by_name(methods[0], dataset_id=dataset_row["id"], run_name=run_name, from_start_time=start, fields="core")
        if run is None:
            raise LookupError(f"Dataset run '{run_name}' not found in dataset '{dataset_name}'")
        items = _v2_collect(methods[1], limit=EXPERIMENTS_PAGE_LIMIT, fields="core", experiment_id=run["id"], from_start_time=start)
        _check_experiment_item_scope(items, experiment_id=run["id"], dataset_id=dataset_row["id"])
        trace_ids = list(dict.fromkeys(row["trace_id"] for row in items if isinstance(row, dict) and row.get("trace_id")))
        deleted_count = 0
        for offset in range(0, len(trace_ids), TRACE_DELETE_BATCH_LIMIT):
            batch = trace_ids[offset : offset + TRACE_DELETE_BATCH_LIMIT]
            try:
                delete_multiple(trace_ids=batch)
            except Exception as exc:
                raise RuntimeError(f"Trace deletion stopped after {deleted_count} of {len(trace_ids)} trace IDs") from exc
            deleted_count += len(batch)
        return {
            "data": {"success": bool(trace_ids)},
            "metadata": {
                "deleted": bool(trace_ids),
                "dataset_name": dataset_name,
                "run_name": run_name,
                "deleted_trace_count": deleted_count,
            },
        }
    except Exception as e:
        logger.error(f"Error deleting dataset run '{run_name}' from '{dataset_name}': {e}")
        raise


# ─────────────────────────────────────────────────────────────────────────────
# Annotation Queue Tools
# ─────────────────────────────────────────────────────────────────────────────


@_normalize_tool_fields
def list_annotation_queues(
    ctx: Context,
    page: int = Field(1, ge=1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, ge=1, le=100, description="Items per page (max 100)"),
) -> ResponseDict:
    """List annotation queues with pagination."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        page = _normalize_field_default(page) or 1
        limit = _normalize_field_default(limit) or 50

        response = _resolve_client(state, ctx).api.annotation_queues.list_queues(page=page, limit=limit)
        items, pagination = _extract_items_from_response(response)
        queues = [_sdk_object_to_python(item) for item in items]
        logger.info(f"Listed {len(queues)} annotation queues (page={page}, limit={limit})")
        return {
            "data": queues,
            "metadata": {"page": page, "limit": limit, "item_count": len(queues), "total": pagination.get("total")},
        }
    except Exception as e:
        logger.error(f"Error listing annotation queues: {e}")
        raise


@_normalize_tool_fields
def create_annotation_queue(
    ctx: Context,
    name: str = Field(..., description="Unique queue name"),
    description: str | None = Field(None, description="Optional queue description"),
    score_config_ids: list[str] | None = Field(None, description="Optional score config IDs attached to this queue"),
) -> ResponseDict:
    """Create an annotation queue."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        description = _normalize_field_default(description)
        # Both v3 (CreateAnnotationQueueRequest) and v4 (api.annotation_queues.create_queue)
        # treat score_config_ids as a required list — passing None triggers a Pydantic
        # validation error. Coerce omissions to [] so the MCP-level "optional" semantics
        # don't leak through to the SDK call.
        score_config_ids = _normalize_field_default(score_config_ids) or []

        method = _resolve_client(state, ctx).api.annotation_queues.create_queue
        queue = _compat.call_with_request_or_kwargs(
            method,
            lambda: _build_create_annotation_queue_request(name=name, description=description, score_config_ids=score_config_ids),
            name=name,
            description=description,
            score_config_ids=score_config_ids,
        )
        result = _sdk_object_to_python(queue)
        logger.info(f"Created annotation queue '{name}' (id={result.get('id')})")
        return {"data": result, "metadata": {"created": True, "queue_id": result.get("id"), "name": name}}
    except Exception as e:
        logger.error(f"Error creating annotation queue '{name}': {e}")
        raise


@_normalize_tool_fields
def get_annotation_queue(
    ctx: Context,
    queue_id: str = Field(..., description="Annotation queue ID"),
) -> ResponseDict:
    """Get a single annotation queue by ID."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        queue = _resolve_client(state, ctx).api.annotation_queues.get_queue(queue_id=queue_id)
        result = _sdk_object_to_python(queue)
        if not result:
            raise LookupError(f"Annotation queue '{queue_id}' not found")
        logger.info(f"Fetched annotation queue '{queue_id}'")
        return {"data": result, "metadata": {"queue_id": queue_id}}
    except Exception as e:
        logger.error(f"Error fetching annotation queue '{queue_id}': {e}")
        raise


@_normalize_tool_fields
def list_annotation_queue_items(
    ctx: Context,
    queue_id: str = Field(..., description="Annotation queue ID"),
    page: int = Field(1, ge=1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, ge=1, le=100, description="Items per page (max 100)"),
) -> ResponseDict:
    """List items in an annotation queue."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        page = _normalize_field_default(page) or 1
        limit = _normalize_field_default(limit) or 50

        response = _resolve_client(state, ctx).api.annotation_queues.list_queue_items(queue_id=queue_id, page=page, limit=limit)
        items, pagination = _extract_items_from_response(response)
        queue_items = [_sdk_object_to_python(item) for item in items]
        logger.info(f"Listed {len(queue_items)} items from annotation queue '{queue_id}'")
        return {
            "data": queue_items,
            "metadata": {
                "queue_id": queue_id,
                "page": page,
                "limit": limit,
                "item_count": len(queue_items),
                "total": pagination.get("total"),
            },
        }
    except Exception as e:
        logger.error(f"Error listing items for annotation queue '{queue_id}': {e}")
        raise


@_normalize_tool_fields
def get_annotation_queue_item(
    ctx: Context,
    queue_id: str = Field(..., description="Annotation queue ID"),
    item_id: str = Field(..., description="Annotation queue item ID"),
) -> ResponseDict:
    """Get a specific annotation queue item by queue and item ID."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        item = _resolve_client(state, ctx).api.annotation_queues.get_queue_item(queue_id=queue_id, item_id=item_id)
        result = _sdk_object_to_python(item)
        if not result:
            raise LookupError(f"Annotation queue item '{item_id}' not found in queue '{queue_id}'")
        logger.info(f"Fetched annotation queue item '{item_id}' from queue '{queue_id}'")
        return {"data": result, "metadata": {"queue_id": queue_id, "item_id": item_id}}
    except Exception as e:
        logger.error(f"Error fetching annotation queue item '{item_id}' from queue '{queue_id}': {e}")
        raise


@_normalize_tool_fields
def create_annotation_queue_item(
    ctx: Context,
    queue_id: str = Field(..., description="Annotation queue ID"),
    object_id: str = Field(..., description="Object ID to enqueue"),
    object_type: str = Field(..., description="Object type, for example TRACE or OBSERVATION"),
    status: str | None = Field(None, description="Optional status"),
) -> ResponseDict:
    """Create an annotation queue item."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        status = _normalize_field_default(status)
        body_kwargs: dict[str, Any] = {"object_id": object_id, "object_type": object_type}
        if status is not None:
            body_kwargs["status"] = status

        method = _resolve_client(state, ctx).api.annotation_queues.create_queue_item
        item = _compat.call_with_request_or_kwargs(
            method,
            lambda: _build_create_annotation_queue_item_request(**body_kwargs),
            path_kwargs={"queue_id": queue_id},
            **body_kwargs,
        )
        result = _sdk_object_to_python(item)
        logger.info(f"Created annotation queue item '{result.get('id')}' in queue '{queue_id}'")
        return {"data": result, "metadata": {"created": True, "queue_id": queue_id, "item_id": result.get("id")}}
    except Exception as e:
        logger.error(f"Error creating annotation queue item in queue '{queue_id}': {e}")
        raise


@_normalize_tool_fields
def update_annotation_queue_item(
    ctx: Context,
    queue_id: str = Field(..., description="Annotation queue ID"),
    item_id: str = Field(..., description="Annotation queue item ID"),
    status: str = Field(..., description="New status value"),
) -> ResponseDict:
    """Update the status of an annotation queue item."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        method = _resolve_client(state, ctx).api.annotation_queues.update_queue_item
        item = _compat.call_with_request_or_kwargs(
            method,
            lambda: _build_update_annotation_queue_item_request(status=status),
            path_kwargs={"queue_id": queue_id, "item_id": item_id},
            status=status,
        )
        result = _sdk_object_to_python(item)
        logger.info(f"Updated annotation queue item '{item_id}' in queue '{queue_id}'")
        return {"data": result, "metadata": {"updated": True, "queue_id": queue_id, "item_id": item_id}}
    except Exception as e:
        logger.error(f"Error updating annotation queue item '{item_id}' in queue '{queue_id}': {e}")
        raise


@_normalize_tool_fields
def delete_annotation_queue_item(
    ctx: Context,
    queue_id: str = Field(..., description="Annotation queue ID"),
    item_id: str = Field(..., description="Annotation queue item ID"),
) -> ResponseDict:
    """Delete an annotation queue item."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        response = _resolve_client(state, ctx).api.annotation_queues.delete_queue_item(queue_id=queue_id, item_id=item_id)
        result = _sdk_object_to_python(response) if response else {}
        logger.info(f"Deleted annotation queue item '{item_id}' in queue '{queue_id}'")
        return {"data": result, "metadata": {"deleted": True, "queue_id": queue_id, "item_id": item_id}}
    except Exception as e:
        logger.error(f"Error deleting annotation queue item '{item_id}' in queue '{queue_id}': {e}")
        raise


def _build_create_annotation_queue_request(*, name: str, description: str | None, score_config_ids: list[str] | None) -> Any:
    """Construct the v3 ``CreateAnnotationQueueRequest`` body for queue create writes."""
    return _compat.resolve_request_model(
        "annotation_queues",
        "create_annotation_queue_request",
        "CreateAnnotationQueueRequest",
    )(name=name, description=description, score_config_ids=score_config_ids)


def _build_create_annotation_queue_item_request(**kwargs: Any) -> Any:
    """Construct the v3 ``CreateAnnotationQueueItemRequest`` body for queue-item create writes."""
    return _compat.resolve_request_model(
        "annotation_queues",
        "create_annotation_queue_item_request",
        "CreateAnnotationQueueItemRequest",
    )(**kwargs)


def _build_update_annotation_queue_item_request(*, status: str) -> Any:
    """Construct the v3 ``UpdateAnnotationQueueItemRequest`` body for queue-item update writes."""
    return _compat.resolve_request_model(
        "annotation_queues",
        "update_annotation_queue_item_request",
        "UpdateAnnotationQueueItemRequest",
    )(status=status)


def _build_annotation_queue_assignment_request(user_id: str) -> Any:
    """Construct the v3 ``AnnotationQueueAssignmentRequest`` body for assignment writes."""
    return _compat.resolve_request_model(
        "annotation_queues",
        "annotation_queue_assignment_request",
        "AnnotationQueueAssignmentRequest",
    )(user_id=user_id)


@_normalize_tool_fields
def create_annotation_queue_assignment(
    ctx: Context,
    queue_id: str = Field(..., description="Annotation queue ID"),
    user_id: str = Field(..., description="User ID to assign"),
) -> ResponseDict:
    """Assign a user to an annotation queue."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        method = _resolve_client(state, ctx).api.annotation_queues.create_queue_assignment
        response = _compat.call_with_request_or_kwargs(
            method,
            lambda: _build_annotation_queue_assignment_request(user_id),
            path_kwargs={"queue_id": queue_id},
            user_id=user_id,
        )
        result = _sdk_object_to_python(response) if response else {}
        logger.info(f"Assigned user '{user_id}' to annotation queue '{queue_id}'")
        return {"data": result, "metadata": {"created": True, "queue_id": queue_id, "user_id": user_id}}
    except Exception as e:
        logger.error(f"Error creating assignment for user '{user_id}' in queue '{queue_id}': {e}")
        raise


@_normalize_tool_fields
def delete_annotation_queue_assignment(
    ctx: Context,
    queue_id: str = Field(..., description="Annotation queue ID"),
    user_id: str = Field(..., description="User ID to unassign"),
) -> ResponseDict:
    """Unassign a user from an annotation queue."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        method = _resolve_client(state, ctx).api.annotation_queues.delete_queue_assignment
        response = _compat.call_with_request_or_kwargs(
            method,
            lambda: _build_annotation_queue_assignment_request(user_id),
            path_kwargs={"queue_id": queue_id},
            user_id=user_id,
        )
        result = _sdk_object_to_python(response) if response else {}
        logger.info(f"Removed user '{user_id}' assignment from annotation queue '{queue_id}'")
        return {"data": result, "metadata": {"deleted": True, "queue_id": queue_id, "user_id": user_id}}
    except Exception as e:
        logger.error(f"Error deleting assignment for user '{user_id}' in queue '{queue_id}': {e}")
        raise


# ─────────────────────────────────────────────────────────────────────────────
# Score V2 Tools
# ─────────────────────────────────────────────────────────────────────────────

# Langfuse Cloud removes GET /v2/scores (and /v2/scores/{id}) on 2026-11-16; the score tools read
# GET /v3/scores through ``scores_v3.get_many_v3`` (SDK 4.8.1+) and keep the v2 route only where
# v3 is not served or for the filters v3 dropped (user_id, trace_tags).
SCORES_V3_FIELDS = "details,subject,annotation"
ERR_SCORES_V2_ONLY_FILTER = "ERR_LANGFUSE_SCORES_V2_ONLY_FILTER"
ERR_SCORES_V2_REMOVED = "ERR_LANGFUSE_SCORES_V2_REMOVED"


def _scores_v2_removed_error(exc: Exception) -> RuntimeError:
    """Build the upgrade error for a 404/405 on GET /v2/scores with no Scores API v3 available.

    Fires only when both are true: the installed SDK exposes no ``api.scores_v3`` (added in
    langfuse SDK 4.8.1) and the server no longer serves GET /v2/scores (Langfuse Cloud removes
    it on 2026-11-16). Neither symptom alone is actionable by upgrading the package -- both
    together mean the SDK build predates the only route this server still answers.
    """
    return RuntimeError(
        f"{ERR_SCORES_V2_REMOVED}: GET /v2/scores is not served by this Langfuse instance, and this SDK build has "
        "no Scores API v3 client (scores_v3 needs langfuse>=4.8.1). Upgrade the 'langfuse' package to >=4.8.1 to "
        "restore score reads."
    )


def _score_v3_row(item: Any) -> Any:
    """Return a Scores API v3 row in the v2 score shape.

    v3 replaces the flat trace/observation/session ids with a ``subject`` object and folds
    ``string_value`` into one ``value`` typed by ``data_type``. The ids are copied back out of
    ``subject`` (which is kept), and string values are also returned as ``string_value``.
    """
    row = _normalize_v2_row(item)
    if not isinstance(row, dict):
        return row
    subject = row.get("subject")
    if isinstance(subject, dict):
        subject_id = subject.get("id")
        kind = subject.get("kind")
        if kind == "trace":
            row.setdefault("trace_id", subject_id)
        elif kind == "observation":
            row.setdefault("observation_id", subject_id)
            row.setdefault("trace_id", subject.get("trace_id", subject.get("traceId")))
        elif kind == "session":
            row.setdefault("session_id", subject_id)
        elif kind == "experiment":
            row.setdefault("experiment_id", subject_id)
    if isinstance(row.get("value"), str):
        row.setdefault("string_value", row["value"])
    return row


def _scores_v3_request(
    method: Callable[..., Any], *, cursor: str | None, limit: int, fields: str | None, **filters: Any
) -> tuple[list[Any], str | None]:
    """Issue one Scores API v3 request and return ``(rows in the v2 shape, next cursor)``."""
    kwargs: dict[str, Any] = {key: value for key, value in filters.items() if value is not None}
    kwargs["limit"] = limit
    if cursor:
        kwargs["cursor"] = cursor
    if fields:
        kwargs["fields"] = fields
    items, pagination = _extract_items_from_response(method(**kwargs))
    next_cursor = pagination.get("cursor")
    return [_score_v3_row(item) for item in items], next_cursor if isinstance(next_cursor, str) and next_cursor else None


def _scores_v3_value_filter(
    operator: str | None, value: float, data_type: str | None
) -> tuple[dict[str, Any], Callable[[Any], bool] | None]:
    """Map the v2 ``operator``/``value`` pair to Scores API v3 filters and an optional row filter.

    v3 has exact ``value`` matches and inclusive ``value_min``/``value_max`` bounds, each needing
    one ``data_type`` (bounds only NUMERIC). Strict ``>``/``<`` use the inclusive bound and drop
    the boundary value client-side; ``!=`` has no v3 form.
    """
    op = (operator or "=").strip()
    if op == "=":
        dtype = data_type or "NUMERIC"
        text = ("true" if value else "false") if dtype.upper() == "BOOLEAN" else str(value)
        return {"value": text, "data_type": dtype}, None
    if op in (">=", ">", "<=", "<"):
        if data_type and data_type.upper() != "NUMERIC":
            raise ValueError(f"operator {op!r} needs data_type NUMERIC on Scores API v3, got {data_type!r}")
        bound = "value_min" if op.startswith(">") else "value_max"
        keep: Callable[[Any], bool] | None = (lambda row: _as_number(row.get("value")) != value) if op in (">", "<") else None
        return {bound: value, "data_type": "NUMERIC"}, keep
    raise ValueError(f"operator {op!r} has no Scores API v3 equivalent; use =, >, >=, < or <=")


def _list_scores_v3(
    method: Callable[..., Any], *, page: int, limit: int, filters: dict[str, Any], keep: Callable[[Any], bool] | None
) -> tuple[list[Any], str | None]:
    """Return one 1-based page of scores, walking the v3 cursor (skipped pages carry core fields only)."""
    if page > V2_PAGE_WALK_MAX:
        raise RuntimeError(
            f"{ERR_V2_PAGE_LIMIT}: page {page} is past the cursor-walk cap of {V2_PAGE_WALK_MAX}. Narrow the filters and retry."
        )
    cursor: str | None = None
    for _ in range(page - 1):
        _, cursor = _scores_v3_request(method, cursor=cursor, limit=limit, fields=None, **filters)
        if cursor is None:
            return [], None
    rows, cursor = _scores_v3_request(method, cursor=cursor, limit=limit, fields=SCORES_V3_FIELDS, **filters)
    return ([row for row in rows if keep(row)] if keep else rows), cursor


@_normalize_tool_fields
def list_scores_v2(
    ctx: Context,
    page: int = Field(1, ge=1, description="Page number for pagination (starts at 1)"),
    limit: int = Field(50, ge=1, le=100, description="Items per page (max 100)"),
    user_id: str | None = Field(
        None,
        description="Optional user ID filter (Scores API v3 has none: uses GET /v2/scores, which Langfuse Cloud removes on 2026-11-16)",
    ),
    name: str | None = Field(None, description="Optional score name filter"),
    from_timestamp: str | None = Field(None, description="Optional ISO8601 timestamp lower bound"),
    to_timestamp: str | None = Field(None, description="Optional ISO8601 timestamp upper bound"),
    environment: str | None = Field(None, description="Optional environment filter"),
    source: str | None = Field(None, description="Optional score source filter"),
    operator: str | None = Field(None, description="Optional comparison for value: =, >, >=, < or <= (default =)"),
    value: float | None = Field(None, description="Optional numeric score value filter"),
    score_ids: str | None = Field(None, description="Optional comma-separated score IDs"),
    config_id: str | None = Field(None, description="Optional score config ID"),
    session_id: str | None = Field(None, description="Optional session ID (not together with trace_id)"),
    trace_id: str | None = Field(None, description="Optional trace ID"),
    queue_id: str | None = Field(None, description="Optional annotation queue ID"),
    data_type: str | None = Field(None, description="Optional score data type"),
    trace_tags: str | None = Field(
        None,
        description=(
            "Optional comma-separated trace tags (Scores API v3 has none: uses GET /v2/scores, which Langfuse Cloud removes on 2026-11-16)"
        ),
    ),
) -> ResponseDict:
    """List scores via Scores API v3 with optional filters (GET /v2/scores where v3 is not served).

    With operator ``=`` and a value, v3 defaults an omitted data_type to NUMERIC; pass BOOLEAN for boolean scores.
    Strict ``>``/``<`` can return fewer than limit rows on a page after boundary rows are dropped; next_page shows whether more rows exist.
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        page = _normalize_field_default(page) or 1
        limit = _normalize_field_default(limit) or 50
        user_id = _normalize_field_default(user_id)
        name = _normalize_field_default(name)
        from_dt = _coerce_optional_datetime(from_timestamp, "from_timestamp")
        to_dt = _coerce_optional_datetime(to_timestamp, "to_timestamp")
        environment = _normalize_field_default(environment)
        source = _normalize_field_default(source)
        operator = _normalize_field_default(operator)
        value = _normalize_field_default(value)
        if value is not None:
            value = float(value)
        score_ids = _normalize_field_default(score_ids)
        config_id = _normalize_field_default(config_id)
        session_id = _normalize_field_default(session_id)
        trace_id = _normalize_field_default(trace_id)
        queue_id = _normalize_field_default(queue_id)
        data_type = _normalize_field_default(data_type)
        trace_tags = _normalize_field_default(trace_tags)
        client = _resolve_client(state, ctx)

        v3_method = _compat.get_scores_v3_method(client)
        if v3_method is not None and not (user_id or trace_tags):
            if trace_id and session_id:
                raise ValueError("Scores API v3 cannot combine trace_id and session_id; pass one of them")
            v3_filters: dict[str, Any] = {
                "id": score_ids,
                "name": name,
                "source": source,
                "environment": environment,
                "config_id": config_id,
                "queue_id": queue_id,
                "data_type": data_type,
                "trace_id": trace_id,
                "session_id": session_id,
                "from_timestamp": from_dt,
                "to_timestamp": to_dt,
            }
            keep = None
            defaulted_data_type = value is not None and data_type is None and (operator or "=").strip() == "="
            if value is not None:
                value_filters, keep = _scores_v3_value_filter(operator, value, data_type)
                v3_filters.update(value_filters)
            try:
                scores, next_cursor = _list_scores_v3(v3_method, page=page, limit=limit, filters=v3_filters, keep=keep)
            except Exception as exc:
                if not _route_missing(exc):
                    raise
                logger.info(f"Scores API v3 not served (HTTP {getattr(exc, 'status_code', None)}); listing scores via GET /v2/scores")
            else:
                logger.info(f"Listed {len(scores)} scores via Scores API v3 (page={page}, limit={limit})")
                metadata_block: dict[str, Any] = {
                    "page": page,
                    "limit": limit,
                    "item_count": len(scores),
                    "total": None,
                    "next_page": page + 1 if next_cursor else None,
                }
                if defaulted_data_type:
                    metadata_block["data_type"] = v3_filters["data_type"]
                    metadata_block["data_type_hint"] = "Defaulted to NUMERIC; pass data_type=BOOLEAN for boolean scores."
                return {
                    "data": scores,
                    "metadata": metadata_block,
                }

        api_kwargs: dict[str, Any] = {
            "page": page,
            "limit": limit,
            "user_id": user_id,
            "name": name,
            "from_timestamp": from_dt,
            "to_timestamp": to_dt,
            "environment": environment,
            "source": source,
            "operator": operator,
            "value": value,
            "score_ids": score_ids,
            "config_id": config_id,
            "session_id": session_id,
            "trace_id": trace_id,
            "queue_id": queue_id,
            "data_type": data_type,
            "trace_tags": trace_tags,
        }
        api_kwargs = {k: v for k, v in api_kwargs.items() if v is not None}

        scores_namespace = _compat.get_score_namespace(client)
        if scores_namespace is None:
            raise RuntimeError("Unsupported Langfuse client: no scores namespace exposed")
        list_method = _compat.get_score_list_method(scores_namespace)
        if list_method is None:
            if v3_method is not None and (user_id or trace_tags):
                raise RuntimeError(
                    f"{ERR_SCORES_V2_ONLY_FILTER}: user_id and trace_tags need GET /v2/scores, which the installed "
                    "Langfuse SDK no longer exposes (Python SDK 5 removed it; Langfuse Cloud removes the route on "
                    "2026-11-16). Filter by trace_id or session_id instead."
                )
            raise RuntimeError("Unsupported Langfuse client: scores namespace exposes no list method")

        try:
            response = list_method(**api_kwargs)
        except Exception as exc:
            if _route_missing(exc):
                if user_id or trace_tags:
                    raise RuntimeError(
                        f"{ERR_SCORES_V2_ONLY_FILTER}: user_id and trace_tags need GET /v2/scores, which this Langfuse "
                        "server no longer serves (Langfuse Cloud removed it on 2026-11-16). Filter by trace_id or "
                        "session_id instead."
                    ) from exc
                if v3_method is None:
                    raise _scores_v2_removed_error(exc) from exc
            raise
        items, pagination = _extract_items_from_response(response)
        scores = [_sdk_object_to_python(item) for item in items]
        logger.info(f"Listed {len(scores)} scores (page={page}, limit={limit})")
        return {
            "data": scores,
            "metadata": {
                "page": page,
                "limit": limit,
                "item_count": len(scores),
                "total": pagination.get("total"),
            },
        }
    except Exception as e:
        logger.error(f"Error listing scores v2: {e}")
        raise


@_normalize_tool_fields
def get_score_v2(
    ctx: Context,
    score_id: str = Field(..., description="Score ID"),
) -> ResponseDict:
    """Get a score by ID from Scores API v3 (the v2 route where v3 is not served)."""
    state = cast(MCPState, ctx.request_context.lifespan_context)
    try:
        client = _resolve_client(state, ctx)
        v3_method = _compat.get_scores_v3_method(client)
        if v3_method is not None:
            try:
                rows, _ = _scores_v3_request(v3_method, cursor=None, limit=1, fields=SCORES_V3_FIELDS, id=score_id)
            except Exception as exc:
                if not _route_missing(exc):
                    raise
                logger.info(
                    f"Scores API v3 not served (HTTP {getattr(exc, 'status_code', None)}); fetching the score via GET /v2/scores/{{id}}"
                )
            else:
                if not rows:
                    raise LookupError(f"Score '{score_id}' not found")
                logger.info(f"Fetched score '{score_id}' via Scores API v3")
                return {"data": rows[0], "metadata": {"score_id": score_id}}

        scores_namespace = _compat.get_score_namespace(client)
        if scores_namespace is None or not hasattr(scores_namespace, "get_by_id"):
            raise RuntimeError("Unsupported Langfuse client: no get_by_id method on scores namespace")
        try:
            score = scores_namespace.get_by_id(score_id=score_id)
        except Exception as exc:
            if v3_method is None and _route_missing(exc):
                raise _scores_v2_removed_error(exc) from exc
            raise
        result = _sdk_object_to_python(score)
        if not result:
            raise LookupError(f"Score '{score_id}' not found")
        logger.info(f"Fetched score '{score_id}'")
        return {"data": result, "metadata": {"score_id": score_id}}
    except Exception as e:
        logger.error(f"Error fetching score '{score_id}': {e}")
        raise


# =============================================================================
# Metrics Tools
# =============================================================================

METRICS_VIEWS = ("observations", "scores-numeric", "scores-categorical")
METRICS_AGGREGATIONS = ("sum", "avg", "count", "max", "min", "p50", "p75", "p90", "p95", "p99", "histogram")
METRICS_GRANULARITIES = ("auto", "minute", "hour", "day", "week", "month")
# High-cardinality fields rejected as grouping dimensions by the v2 metrics API (must be filters).
METRICS_HIGH_CARDINALITY_DIMENSIONS = {"id", "traceId", "userId", "sessionId", "observationId", "parentObservationId"}
DEFAULT_METRICS_LOOKBACK_MINUTES = 1440  # 24h, used when neither age nor from_timestamp is supplied


_metrics_fallback_log_lock = Lock()
_metrics_fallback_logged = False


def _log_metrics_fallback_once() -> None:
    """Report use of legacy metrics at most once per process."""
    global _metrics_fallback_logged
    with _metrics_fallback_log_lock:
        if not _metrics_fallback_logged:
            _metrics_fallback_logged = True
            logger.info("v2 metrics unavailable; using legacy /api/public/metrics")


@_normalize_tool_fields
def query_metrics(
    ctx: Context,
    view: Literal["observations", "scores-numeric", "scores-categorical"] = Field(
        ...,
        description=(
            "Data view to aggregate over: 'observations' (spans/generations/events — latency, cost, tokens, counts), "
            "'scores-numeric' (numeric/boolean scores), or 'scores-categorical' (categorical scores). "
            "Call get_metrics_schema for the full dimension/measure catalog per view."
        ),
    ),
    metrics: list[dict[str, Any]] = Field(
        ...,
        description=(
            "One or more metrics to compute. Each item is {'measure': <name>, 'aggregation': <fn>}, e.g. "
            "[{'measure': 'totalCost', 'aggregation': 'sum'}, {'measure': 'latency', 'aggregation': 'p95'}]. "
            "Aggregations: sum, avg, count, max, min, p50, p75, p90, p95, p99, histogram."
        ),
    ),
    dimensions: list[str] | None = Field(
        None,
        description=(
            "Optional fields to group results by, e.g. ['providedModelName']. Do NOT use high-cardinality fields "
            "(id, traceId, userId, sessionId) as dimensions — pass them as filters instead."
        ),
    ),
    filters: list[dict[str, Any]] | None = Field(
        None,
        description=(
            "Optional filter objects: {'column','operator','value','type', plus 'key' for metadata/object types}. "
            "Example: [{'column':'userId','operator':'=','value':'u1','type':'string'}]. "
            "See get_metrics_schema for operators and types."
        ),
    ),
    age: int | None = Field(
        None,
        description=(
            "Minutes to look back from now (e.g. 1440 for 24h). Used when from_timestamp is omitted; "
            f"defaults to {DEFAULT_METRICS_LOOKBACK_MINUTES} (24h) when no time range is given."
        ),
        gt=0,
        le=MAX_AGE_MINUTES,
    ),
    from_timestamp: str | None = Field(None, description="ISO-8601 start of the time range. Overrides 'age' when provided."),
    to_timestamp: str | None = Field(None, description="ISO-8601 end of the time range. Defaults to now (UTC)."),
    time_granularity: Literal["auto", "minute", "hour", "day", "week", "month"] | None = Field(
        None,
        description="When set, results are bucketed by this granularity across the time range (time series).",
    ),
    order_by: list[dict[str, Any]] | None = Field(
        None,
        description="Optional ordering: list of {'field': <dimension-or-metric>, 'direction': 'asc'|'desc'}.",
    ),
    output_mode: OUTPUT_MODE_LITERAL = Field(
        "compact",
        description=(
            "Controls the output format and action. "
            "'compact' (default): Returns a summarized JSON object optimized for direct agent consumption. "
            "'full_json_string': Returns the complete, raw JSON data serialized as a string. "
            "'full_json_file': Returns a summarized JSON object AND saves the complete data to a file."
        ),
    ),
) -> ResponseDict | str:
    """Query aggregated metrics (cost, latency, token usage, counts, score values) from Langfuse.

    Wraps the Langfuse v2 metrics endpoint. Use this for analytics questions — "what did
    inference cost in the last 24h grouped by model", "p95 latency per prompt", "score
    distribution by name" — instead of pulling raw observations and aggregating client-side.
    Per-parameter contracts live in the Field descriptions above.

    Notes:
        - The v2 metrics endpoint is Langfuse Cloud-only; self-hosted instances may return 404.
        - Recently-ingested data can lag (OTEL ingestion delay up to ~10 minutes).
        - High-cardinality fields (id, traceId, userId, sessionId) must be filters, not dimensions.
    """
    state = cast(MCPState, ctx.request_context.lifespan_context)

    # Normalize pydantic Field defaults so direct (non-MCP) callers see real values.
    metrics = _normalize_field_default(metrics)
    dimensions = _normalize_field_default(dimensions)
    filters = _normalize_field_default(filters)
    age = _normalize_field_default(age)
    from_timestamp = _normalize_field_default(from_timestamp)
    to_timestamp = _normalize_field_default(to_timestamp)
    time_granularity = _normalize_field_default(time_granularity)
    order_by = _normalize_field_default(order_by)

    if view not in METRICS_VIEWS:
        raise ValueError(f"view must be one of {METRICS_VIEWS}")

    if not metrics or not isinstance(metrics, list):
        raise ValueError("metrics must be a non-empty list of {'measure','aggregation'} objects")
    normalized_metrics: list[dict[str, Any]] = []
    for metric in metrics:
        if not isinstance(metric, dict) or "measure" not in metric or "aggregation" not in metric:
            raise ValueError("each metric must be an object with 'measure' and 'aggregation'")
        aggregation = metric["aggregation"]
        if aggregation not in METRICS_AGGREGATIONS:
            raise ValueError(f"aggregation '{aggregation}' is invalid; must be one of {METRICS_AGGREGATIONS}")
        normalized_metrics.append({"measure": metric["measure"], "aggregation": aggregation})

    dimension_objs: list[dict[str, str]] = []
    if dimensions:
        if not isinstance(dimensions, list) or not all(isinstance(field_name, str) for field_name in dimensions):
            raise ValueError("dimensions must be a list of field-name strings")
        for field_name in dimensions:
            if field_name in METRICS_HIGH_CARDINALITY_DIMENSIONS:
                raise ValueError(f"'{field_name}' is high-cardinality and cannot be a grouping dimension; pass it as a filter instead")
            dimension_objs.append({"field": field_name})

    if filters is not None:
        if not isinstance(filters, list):
            raise ValueError("filters must be a list of filter objects")
        for filter_obj in filters:
            if not isinstance(filter_obj, dict) or not {"column", "operator", "value", "type"} <= filter_obj.keys():
                raise ValueError("each filter must be an object with 'column', 'operator', 'value', 'type' (and optional 'key')")
    if order_by is not None:
        if not isinstance(order_by, list):
            raise ValueError("order_by must be a list of {'field','direction'} objects")
        for order_obj in order_by:
            if not isinstance(order_obj, dict) or "field" not in order_obj or order_obj.get("direction") not in ("asc", "desc"):
                raise ValueError("each order_by item must be an object with 'field' and 'direction' in {'asc','desc'}")
    if time_granularity is not None and time_granularity not in METRICS_GRANULARITIES:
        raise ValueError(f"time_granularity must be one of {METRICS_GRANULARITIES}")

    # Resolve the time range. from/to override age; to_timestamp defaults to now.
    to_dt = _coerce_optional_datetime(to_timestamp, "to_timestamp") or datetime.now(timezone.utc)
    from_dt = _coerce_optional_datetime(from_timestamp, "from_timestamp")
    if from_dt is None:
        lookback = validate_age(age if age is not None else DEFAULT_METRICS_LOOKBACK_MINUTES)
        from_dt = to_dt - timedelta(minutes=lookback)
    if from_dt >= to_dt:
        raise ValueError("from_timestamp must be before to_timestamp")

    query: dict[str, Any] = {
        "view": view,
        "metrics": normalized_metrics,
        "dimensions": dimension_objs,
        "filters": filters or [],
        "fromTimestamp": from_dt.isoformat(),
        "toTimestamp": to_dt.isoformat(),
    }
    if time_granularity:
        query["timeDimension"] = {"granularity": time_granularity}
    if order_by:
        query["orderBy"] = order_by

    client = _resolve_client(state, ctx)
    resolved = _compat.get_metrics_method(client)
    if resolved is None:
        raise RuntimeError("This Langfuse SDK does not expose a metrics endpoint.")
    method, endpoint_mode = resolved
    if endpoint_mode == "legacy":
        _log_metrics_fallback_once()

    query_json = json.dumps(query)
    try:
        raw = method(query=query_json)
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        # v2 metrics is Cloud-only and 404s on self-hosted. The legacy endpoint supports the
        # same three views (traces excluded — but `view` is already restricted to the v2 set),
        # so retry legacy on a v2 404 when it is available rather than failing closed.
        legacy_method = _compat.get_legacy_metrics_method(client) if endpoint_mode == "v2" else None
        if status == 404 and legacy_method is not None:
            _log_metrics_fallback_once()
            raw = legacy_method(query=query_json)
            endpoint_mode = "legacy"
        elif status == 404:
            raise RuntimeError(
                "The Langfuse metrics endpoint returned 404. The v2 metrics API is Langfuse Cloud-only "
                "and no legacy metrics endpoint is available on this SDK/instance."
            ) from exc
        else:
            logger.exception("Error querying metrics")
            raise

    raw_data = _sdk_object_to_python(raw)
    rows = raw_data.get("data") if isinstance(raw_data, dict) else raw_data

    mode = _ensure_output_mode(output_mode)
    processed_data, file_meta = process_data_with_mode(rows, mode, f"metrics_{view}", state)
    logger.info("Queried metrics view=%s metrics=%d via %s endpoint", view, len(normalized_metrics), endpoint_mode)

    if mode == OutputMode.FULL_JSON_STRING:
        return processed_data

    metadata_block: dict[str, Any] = {
        "item_count": len(rows) if isinstance(rows, list) else None,
        "view": view,
        "metrics_endpoint": endpoint_mode,
        "from_timestamp": query["fromTimestamp"],
        "to_timestamp": query["toTimestamp"],
        "file_path": None,
        "file_info": None,
    }
    if file_meta:
        metadata_block.update(file_meta)
    return {"data": processed_data, "metadata": metadata_block}


@_normalize_tool_fields
def get_metrics_schema(ctx: Context, dummy: str = "") -> str:
    """Get the query schema for the metrics API (views, dimensions, measures, aggregations).

    Companion to query_metrics: describes which views exist, the dimensions and measures
    available on each, the supported aggregations/operators, and the query-object shape.
    ``dummy`` is unused and exists only for MCP API compatibility.
    """
    return _METRICS_SCHEMA_MARKDOWN


_METRICS_SCHEMA_MARKDOWN = """
# Langfuse Metrics Query Schema

`query_metrics` aggregates telemetry server-side (v2 metrics endpoint). Pick a `view`, one
or more `metrics`, and optionally `dimensions`, `filters`, and a time range.

## Views

### observations
Observation-level data (spans, generations, events).
- **Dimensions:** environment, type, name, level, version, tags, release, traceName,
  traceRelease, traceVersion, providedModelName, promptName, promptVersion, startTimeMonth
- **Measures:** count, latency, streamingLatency, inputTokens, outputTokens, totalTokens,
  outputTokensPerSecond, tokensPerSecond, inputCost, outputCost, totalCost,
  timeToFirstToken, countScores

### scores-numeric
Numeric and boolean score data.
- **Dimensions:** environment, name, source, dataType, configId, timestampMonth, timestampDay,
  value, traceName, tags, traceRelease, traceVersion, observationName, observationModelName,
  observationPromptName, observationPromptVersion
- **Measures:** count, value

### scores-categorical
Categorical score data (same dimensions as scores-numeric, using `stringValue` instead of `value`).
- **Measures:** count

## Aggregations
sum, avg, count, max, min, p50, p75, p90, p95, p99, histogram

## Time granularities (timeDimension)
auto, minute, hour, day, week, month — `auto` bins into ~50 buckets over the range.

## High-cardinality fields (use as filters, NOT dimensions)
observations: id, traceId, userId, sessionId, parentObservationId
scores: id, traceId, userId, sessionId, observationId

## Filter operators by type
- datetime: >, <, >=, <=
- string: =, contains, does not contain, starts with, ends with
- stringOptions / arrayOptions: any of, none of (arrayOptions also: all of)
- number: =, >, <, >=, <=
- boolean: =, <>
- null: is null, is not null
- stringObject / numberObject: same as string/number, plus a required `key` (e.g. metadata)

## Tool inputs
- `view`: one of the three views above (required)
- `metrics`: list of {measure, aggregation} (required, at least one)
- `dimensions`: list of field names to group by (optional)
- `filters`: list of {column, operator, value, type, [key]} (optional)
- `age` / `from_timestamp` / `to_timestamp`: time range (age is minutes back from now; defaults to 24h)
- `time_granularity`: bucket granularity for time-series output (optional)
- `order_by`: list of {field, direction} (optional)

## Notes
- The v2 metrics endpoint is Langfuse Cloud-only; self-hosted instances may return 404.
- Recently-ingested data can lag (OTEL ingestion delay up to ~10 minutes).
"""


def _report_tool_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Re-raise this server's own errors as ``ToolError``, the only type whose text the MCP SDK sends to the client.

    The builtin types match exactly because subclasses can carry upstream data: a pydantic
    ``ValidationError`` is a ``ValueError`` that quotes the response. The text of an SDK
    ``ApiError`` holds the response headers and body, so only its HTTP status is sent.
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except Exception as exc:
            if type(exc) in (ValueError, TypeError, LookupError, RuntimeError, ErrorScanLimitError, LegacyRouteUnavailableError):
                raise ToolError(str(exc)) from exc
            status = getattr(exc, "status_code", None)
            if status is not None:
                raise ToolError(f"Langfuse API request failed with HTTP status {status}") from exc
            raise

    return wrapper


def app_factory(
    public_key: str | None,
    secret_key: str | None,
    host: str,
    cache_size: int = 100,
    dump_dir: str | None = None,
    enabled_tools: set[str] | None = None,
    timeout: int = 30,
    read_only: bool = False,
    default_output_mode: OutputMode = OutputMode.COMPACT,
) -> MCPServer:
    """Create an MCPServer with Langfuse tools.

    Args:
        public_key: Langfuse public key
        secret_key: Langfuse secret key
        host: Langfuse API host URL
        cache_size: Size of LRU caches
        dump_dir: Directory for full_json_file output mode
        enabled_tools: Tool groups to enable (default: all). Options: traces, observations, routing,
            sessions, exceptions, prompts, datasets, annotation_queues, scores, metrics, schema
        timeout: API request timeout in seconds (default: 30). The Langfuse SDK defaults to 5s which is too aggressive.
        read_only: If True, disable all write operations (create/update/delete tools).
        default_output_mode: Default output_mode exposed in MCP tool schemas.
    """
    if enabled_tools is None:
        enabled_tools = ALL_TOOL_GROUPS
    else:
        enabled_tools = {tool for tool in enabled_tools if tool in TOOL_GROUPS}
        if not enabled_tools:
            enabled_tools = ALL_TOOL_GROUPS

    @asynccontextmanager
    async def lifespan(server: MCPServer) -> AsyncIterator[MCPState]:
        default_client = _create_client(public_key, secret_key, host, timeout) if public_key and secret_key else None

        state = MCPState(
            langfuse_client=default_client,
            host=host,
            timeout=timeout,
            observation_cache=LRUCache(maxsize=cache_size),
            file_to_observations_map=LRUCache(maxsize=cache_size),
            exception_type_map=LRUCache(maxsize=cache_size),
            exceptions_by_filepath=LRUCache(maxsize=cache_size),
            dump_dir=dump_dir,
            default_output_mode=default_output_mode,
        )
        try:
            yield state
        finally:
            logger.info("Cleaning up Langfuse clients")
            all_clients = list(state.project_clients.values())
            if state.langfuse_client is not None:
                all_clients.append(state.langfuse_client)
            for client in all_clients:
                try:
                    client.flush()
                    client.shutdown()
                except Exception as e:
                    logger.warning(f"Error shutting down Langfuse client: {e}")

    mcp = MCPServer("Langfuse MCP Server", lifespan=lifespan)

    # Tool function lookup
    tool_funcs = {
        "fetch_traces": fetch_traces,
        "fetch_trace": fetch_trace,
        "fetch_observations": fetch_observations,
        "fetch_observation": fetch_observation,
        "find_route_decisions": find_route_decisions,
        "get_route_decision": get_route_decision,
        "summarize_route_decisions": summarize_route_decisions,
        "find_low_confidence_route_decisions": find_low_confidence_route_decisions,
        "fetch_sessions": fetch_sessions,
        "get_session_details": get_session_details,
        "get_user_sessions": get_user_sessions,
        "find_exceptions": find_exceptions,
        "find_exceptions_in_file": find_exceptions_in_file,
        "get_exception_details": get_exception_details,
        "get_error_count": get_error_count,
        "get_prompt": get_prompt,
        "get_prompt_unresolved": get_prompt_unresolved,
        "list_prompts": list_prompts,
        "create_text_prompt": create_text_prompt,
        "create_chat_prompt": create_chat_prompt,
        "update_prompt_labels": update_prompt_labels,
        "get_data_schema": get_data_schema,
        # Dataset tools
        "list_datasets": list_datasets,
        "get_dataset": get_dataset,
        "list_dataset_items": list_dataset_items,
        "get_dataset_item": get_dataset_item,
        "create_dataset": create_dataset,
        "create_dataset_item": create_dataset_item,
        "delete_dataset_item": delete_dataset_item,
        # Dataset-run tools: Codex dataset-runs lane. Claude owns final cross-branch merge.
        "list_dataset_runs": list_dataset_runs,
        "get_dataset_run": get_dataset_run,
        "list_dataset_run_items": list_dataset_run_items,
        "create_dataset_run_item": create_dataset_run_item,
        "delete_dataset_run": delete_dataset_run,
        # Annotation queue tools
        "list_annotation_queues": list_annotation_queues,
        "create_annotation_queue": create_annotation_queue,
        "get_annotation_queue": get_annotation_queue,
        "list_annotation_queue_items": list_annotation_queue_items,
        "get_annotation_queue_item": get_annotation_queue_item,
        "create_annotation_queue_item": create_annotation_queue_item,
        "update_annotation_queue_item": update_annotation_queue_item,
        "delete_annotation_queue_item": delete_annotation_queue_item,
        "create_annotation_queue_assignment": create_annotation_queue_assignment,
        "delete_annotation_queue_assignment": delete_annotation_queue_assignment,
        # Score v2 tools
        "list_scores_v2": list_scores_v2,
        "get_score_v2": get_score_v2,
        # Metrics tools
        "query_metrics": query_metrics,
        "get_metrics_schema": get_metrics_schema,
    }

    # Register only enabled tool groups (skip write tools in read-only mode)
    registered = []
    skipped_write = []
    for group in sorted(enabled_tools):
        if group in TOOL_GROUPS:
            for tool_name in TOOL_GROUPS[group]:
                if tool_name in tool_funcs:
                    if read_only and tool_name in WRITE_TOOLS:
                        skipped_write.append(tool_name)
                        continue
                    mcp.tool()(_report_tool_errors(_bind_default_output_mode(tool_funcs[tool_name], default_output_mode)))
                    registered.append(tool_name)

    if read_only and skipped_write:
        logger.info(f"Read-only mode: skipped {len(skipped_write)} write tools: {sorted(skipped_write)}")
    logger.info(f"Registered {len(registered)} tools from groups: {sorted(enabled_tools)}")
    return mcp


def main():
    """Entry point for the langfuse_mcp package."""
    _load_env_file()
    args, env_defaults, profile_overrides = _resolve_args()

    global logger
    logger = configure_logging(args.log_level, args.log_to_console)
    logger.info("=" * 80)
    logger.info(f"Starting Langfuse MCP v{__version__}")
    logger.info(f"Python executable: {sys.executable}")
    logger.info("=" * 80)
    if args.profile:
        logger.info(f"Using profile {args.profile!r}")
    for source in profile_overrides:
        logger.warning(f"{source} overrides the value from profile {args.profile!r}")
    logger.info(
        "Environment defaults loaded: %s",
        {k: ("***" if "key" in k else v) for k, v in env_defaults.items()},
    )

    # Create dump directory if it doesn't exist
    if args.dump_dir:
        try:
            os.makedirs(args.dump_dir, exist_ok=True)
            logger.info(f"Dump directory configured: {args.dump_dir}")
        except (PermissionError, OSError) as e:
            logger.error(f"Failed to create dump directory {args.dump_dir}: {e}")
            args.dump_dir = None

    # Parse enabled tool groups
    if args.tools.lower() == "all":
        enabled_tools = ALL_TOOL_GROUPS
    else:
        enabled_tools = {t.strip().lower() for t in args.tools.split(",") if t.strip()}
        invalid = enabled_tools - ALL_TOOL_GROUPS
        if invalid:
            logger.warning(f"Unknown tool groups ignored: {invalid}. Valid: {ALL_TOOL_GROUPS}")
            enabled_tools = enabled_tools & ALL_TOOL_GROUPS
        if not enabled_tools:
            logger.warning("No valid tool groups provided; defaulting to all tools.")
            enabled_tools = ALL_TOOL_GROUPS

    logger.info(
        f"Starting MCP - host:{args.host} timeout:{args.timeout}s cache:{args.cache_size} "
        f"tools:{sorted(enabled_tools)} read_only:{args.read_only} default_output_mode:{args.default_output_mode}"
    )
    app = app_factory(
        public_key=args.public_key,
        secret_key=args.secret_key,
        host=args.host,
        cache_size=args.cache_size,
        dump_dir=args.dump_dir,
        enabled_tools=enabled_tools,
        timeout=args.timeout,
        read_only=args.read_only,
        default_output_mode=_ensure_output_mode(args.default_output_mode),
    )

    if args.transport == "streamable-http":
        logger.info(f"Starting HTTP transport on {args.bind_host}:{args.port}")
        app.run(transport="streamable-http", host=args.bind_host, port=args.port)
    else:
        app.run(transport="stdio")


if __name__ == "__main__":
    main()
