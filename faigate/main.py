"""fusionAIze Gate – FastAPI application.

OpenAI-compatible /v1/chat/completions proxy that routes requests
through a 3-layer classification engine to the optimal provider.
"""

# ruff: noqa: E501

from __future__ import annotations

import argparse
import asyncio
import html as html_lib
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from base64 import b64encode
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.datastructures import UploadFile

import faigate

from . import __version__
from . import provider_catalog as provider_catalog_module
from .adaptation import AdaptiveRouteState
from .api.anthropic.models import AnthropicBridgeError, parse_anthropic_messages_request
from .breakers import breaker_registry
from .bridges.anthropic import (
    anthropic_request_to_canonical,
    canonical_response_to_anthropic,
    dispatch_anthropic_count_tokens,
    openai_sse_to_anthropic,
)
from .canonical import CanonicalChatRequest, CanonicalChatResponse, CanonicalResponseMessage
from .catalog_resolver import CatalogResolver, ResolverConfig
from .catalog_views import split_catalog_facts
from .config import Config, load_config
from .dashboard import _metadata_catalogs_summary, _metadata_packages_detail
from .dashboard_web import DASHBOARD_HTML
from .hooks import (
    AppliedHooks,
    HookExecutionError,
    RequestHookContext,
    apply_request_hooks,
    get_community_hooks_loaded,
    get_virtual_providers,
)
from .lane_registry import (
    get_provider_lane_binding,
    get_provider_transport_binding,
    get_route_add_recommendations,
)
from .metrics import MetricsStore, calc_cost
from .model_identity import (
    ModelIdentity,
    ModelIdentityResolver,
    catalog_model_identities,
    classify_entry_binding,
    derive_short_name,
)
from .oauth_readiness import oauth_readiness_block
from .provider_availability import (
    record_availability_from_config,
    refresh_local_model_availability,
)
from .provider_catalog import (
    build_provider_catalog_report,
    build_provider_discovery_view,
    build_provider_refresh_guidance,
)
from .provider_catalog_refresh import (
    ProviderCatalogRefresher,
    build_catalog_alert_summary,
    build_catalog_alerts,
    build_catalog_summary,
    due_provider_ids,
)
from .provider_catalog_store import ProviderCatalogStore
from .provider_sources import list_provider_sources
from .log_redaction import install_secret_redaction
from .providers import ProviderBackend, ProviderError, classify_runtime_issue, create_provider_backend
from .reachability import (
    addressability_coverage_holds,
    addressable_provider_names,
    providers_routed_to_themselves,
    static_rule_targets,
    uncovered_addressability_layers,
)
from .router import Router, RoutingDecision
from .updates import (
    UpdateChecker,
    apply_auto_update_guardrails,
    apply_maintenance_window_guardrail,
)

logger = logging.getLogger("faigate")
_SAFE_TOKEN_RE = re.compile(r"[^a-z0-9._-]+")
_DASHBOARD_ASSETS_DIR = Path(__file__).resolve().parent / "assets"

# ── Globals (initialized in lifespan) ──────────────────────────
_config: Config
_providers: dict[str, ProviderBackend] = {}
_router: Router
_metrics: MetricsStore
_update_checker: UpdateChecker
_adaptive_state: AdaptiveRouteState = AdaptiveRouteState()
_provider_catalog_store: ProviderCatalogStore | None = None
_provider_catalog_refresh_task: asyncio.Task[None] | None = None
_metadata_catalog_sync_task: asyncio.Task[None] | None = None
_quota_poll_task: asyncio.Task[None] | None = None


def _provider_catalog_config_path() -> str:
    return str(os.environ.get("FAIGATE_CONFIG_FILE") or "config.yaml")


def _provider_requires_static_api_key(name: str, cfg: dict[str, Any]) -> bool:
    """Return whether one configured provider needs a static API key at startup.

    OAuth-backed routes inject credentials at request time via helper flows, so
    they must not be filtered out just because ``api_key`` is empty in
    ``config.yaml``.
    """

    transport = cfg.get("transport")
    if not isinstance(transport, dict) or "requires_api_key" not in transport:
        transport = get_provider_transport_binding(
            name,
            backend=str(cfg.get("backend", "openai-compat") or "openai-compat"),
            contract=str(cfg.get("contract", "generic") or "generic"),
        )
    return bool(transport.get("requires_api_key", True))


class PayloadTooLargeError(ValueError):
    """Raised when one request or upload exceeds configured size limits.

    Carries an optional ``model_id`` sniffed from the raw body so the 413 can
    report the requested model's cap even though the body was rejected before
    it could be parsed.
    """

    model_id: str | None = None


@dataclass
class _ChatExecutionSuccess:
    """One successful internal chat execution."""

    result: dict[str, Any] | AsyncIterator[bytes]
    provider_name: str
    client_profile: str
    client_tag: str
    decision: RoutingDecision
    model_requested: str
    resolved_mode: str | None
    resolved_shortcut: str | None
    hook_state: AppliedHooks
    trace_id: str | None
    stream: bool
    # Streaming only: called once the stream has finished, with the usage seen
    # on the wire. A streaming completion is an async iterator, so the metrics
    # block in _execute_chat cannot run at dispatch time — success is not known
    # yet and neither are the tokens.
    record_on_finish: Callable[[dict[str, Any] | None, bool, str], None] | None = None


@dataclass
class _ChatExecutionFailure:
    """One structured chat execution failure."""

    status_code: int
    body: dict[str, Any]


def _client_error_response(
    message: str,
    *,
    error_type: str,
    status_code: int,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Return a client-facing JSON error without exposing internal exception details."""
    return JSONResponse(
        {"error": message, "type": error_type},
        status_code=status_code,
        headers=headers,
    )


def _openai_sse_data(payload: dict[str, Any]) -> bytes:
    """Return one OpenAI-style SSE data frame."""
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


def _usage_from_sse_chunk(chunk: bytes) -> dict[str, Any] | None:
    """Return the usage object of one SSE frame, if it carries one.

    Providers put usage on the final frame, and not every provider sends it at
    all. A frame without usage is not a frame with zero usage, so this returns
    ``None`` rather than an empty dict.
    """
    for line in chunk.split(b"\n"):
        if not line.startswith(b"data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            parsed = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            continue
        usage = parsed.get("usage") if isinstance(parsed, dict) else None
        if isinstance(usage, dict) and usage:
            return usage
    return None


async def _safe_openai_sse_stream(
    stream: AsyncIterator[bytes],
    *,
    provider_name: str,
    trace_id: str | None,
    record_on_finish: Callable[[dict[str, Any] | None, bool, str], None] | None = None,
) -> AsyncIterator[bytes]:
    """Keep streaming responses well-formed when the upstream fails mid-turn."""

    usage: dict[str, Any] | None = None
    success = True
    error = ""
    try:
        async for chunk in stream:
            seen = _usage_from_sse_chunk(chunk)
            if seen is not None:
                usage = seen
            yield chunk
    except ProviderError as exc:
        success = False
        error = str(exc.detail or "")[:500]
        logger.warning(
            "Streaming response from %s failed after stream start: %s",
            provider_name,
            exc.detail[:200],
        )
        yield _openai_sse_data(
            {
                "error": {
                    "message": str(exc.detail or "Streaming request failed"),
                    "type": classify_runtime_issue(status=exc.status, detail=exc.detail),
                    "provider": provider_name,
                    "trace_id": trace_id or "",
                }
            }
        )
        yield b"data: [DONE]\n\n"
    except Exception as exc:  # noqa: BLE001 - the branch below re-reports it
        success = False
        error = f"{type(exc).__name__}: {exc}"[:500]
        logger.exception(
            "Streaming response from %s failed unexpectedly after stream start",
            provider_name,
        )
        yield _openai_sse_data(
            {
                "error": {
                    "message": "Streaming request failed unexpectedly",
                    "type": "provider_error",
                    "provider": provider_name,
                    "trace_id": trace_id or "",
                }
            }
        )
        yield b"data: [DONE]\n\n"
    finally:
        # Runs on a clean finish, on an upstream failure, and on a client
        # disconnect (GeneratorExit). A stream that produced nothing is still a
        # request that happened.
        if record_on_finish is not None:
            try:
                record_on_finish(usage, success, error)
            except Exception:  # noqa: BLE001 - accounting must not break the response
                logger.exception("Recording the finished stream for %s failed", provider_name)


def _request_hook_error_response(exc: Exception) -> JSONResponse:
    """Return a sanitized request-hook failure response."""
    logger.warning("Request hook processing failed: %s", exc)
    return _client_error_response(
        "Request hook processing failed",
        error_type="request_hook_error",
        status_code=500,
    )


def _anthropic_error_response(message: str, *, error_type: str, status_code: int) -> JSONResponse:
    """Return an Anthropic-compatible error envelope."""

    return JSONResponse(
        {
            "type": "error",
            "error": {
                "type": error_type,
                "message": message,
            },
        },
        status_code=status_code,
    )


def _anthropic_error_type_for_status(status_code: int, error_type: str) -> str:
    """Map generic gateway/provider failures onto Anthropic-style error types."""

    known_types = {
        "invalid_request_error",
        "authentication_error",
        "permission_error",
        "not_found_error",
        "rate_limit_error",
        "request_too_large",
        "api_error",
        "overloaded_error",
        "not_supported_error",
    }
    if error_type in known_types:
        return error_type
    if status_code == 400:
        return "invalid_request_error"
    if status_code == 401:
        return "authentication_error"
    if status_code == 403:
        return "permission_error"
    if status_code == 404:
        return "not_found_error"
    if status_code == 413:
        return "request_too_large"
    if status_code == 429:
        return "rate_limit_error"
    if status_code in {502, 503, 504}:
        return "overloaded_error"
    return "api_error"


def _anthropic_bridge_response_headers(
    *,
    source: str,
    requested_model: str,
    resolved_model: str | None = None,
    anthropic_version: str | None = None,
    anthropic_beta: str | None = None,
) -> dict[str, str]:
    """Return bounded response headers that make bridge behavior visible."""

    headers = {
        "X-faigate-Bridge-Surface": "anthropic-messages",
        "X-faigate-Bridge-Source": _sanitize_token(source, default="claude-code", max_chars=64),
        "X-faigate-Bridge-Model-Requested": _sanitize_token(
            requested_model,
            default="unknown",
            max_chars=96,
        ),
    }
    if resolved_model and resolved_model != requested_model:
        headers["X-faigate-Bridge-Model-Resolved"] = _sanitize_token(
            resolved_model,
            default="unknown",
            max_chars=96,
        )
    if anthropic_version:
        headers["X-faigate-Bridge-Anthropic-Version"] = _sanitize_token(
            anthropic_version,
            default="unknown",
            max_chars=64,
        )
    if anthropic_beta:
        headers["X-faigate-Bridge-Anthropic-Beta"] = _sanitize_token(
            anthropic_beta,
            default="unknown",
            max_chars=96,
        )
    return headers


def _invalid_request_response(message: str, *, exc: Exception | None = None) -> JSONResponse:
    """Return a sanitized invalid-request response."""
    if exc is not None:
        logger.info("Invalid request rejected: %s", exc)
    return _client_error_response(message, error_type="invalid_request_error", status_code=400)


def _resolve_advertised_input_limit(
    model_id: str | None,
) -> tuple[int | None, bool]:
    """Resolve the input-token limit a 413 may advertise, by evidence level.

    The provider catalog gives every provider the same flat floor cap (262144)
    under ``limits.max_input_tokens``. That floor is a provider-wide placeholder,
    not a per-model truth, and must never leak into an error response as if it
    were a hard boundary. The authoritative per-model cap lives in the curated
    model-caps map and carries an ``evidence.level``; this helper turns that
    fact into one of three outcomes governed by the evidence scale:

    * ``confirmed``     -> the cap is returned unchanged and ``estimate=False``.
    * ``plausible``  -> the cap is returned but flagged ``estimate=True``, so a
      client sees it as a best-effort figure rather than a guarantee.
    * ``unconfirmed`` / missing -> ``(None, ...)``: no hard cap is invented.
      The 413 then either passes the limit through to the provider or falls
      back to the operator-configured *byte* limit, per ``FAIGATE_UNVERIFIED_CAP_MODE``.

    The second tuple element is the "is estimate" flag: ``False`` for a hard
    ``confirmed`` number, ``True`` for a best-effort ``plausible`` number.
    """
    fact = provider_catalog_module.get_model_input_cap_fact(model_id) if model_id else None
    if fact is None:
        return None, False

    views = split_catalog_facts({model_id: fact})
    if model_id in views.enforceable:
        return int(fact["max_input_tokens"]), False
    if model_id in views.advisory:
        return int(fact["max_input_tokens"]), True
    return None, False


def _unverified_cap_mode() -> str:
    """Return how a 413 should behave when a model has no ``confirmed`` input cap.

    Configurable via ``FAIGATE_UNVERIFIED_CAP_MODE``:

    * ``passthrough`` (default) — do not advertise any token limit; let the
      provider enforce its own boundary.
    * ``byte_limit`` — advertise the operator-configured JSON body byte limit
      instead of any invented token number.
    """
    return str(os.environ.get("FAIGATE_UNVERIFIED_CAP_MODE", "passthrough")).strip().lower()


def _payload_too_large_response(
    message: str,
    *,
    exc: Exception | None = None,
    limit: int | None = None,
    model_id: str | None = None,
) -> JSONResponse:
    """Return a sanitized payload-too-large response.

    The concrete threshold exposed in the body and the ``x-faigate-request-limit``
    header is resolved from an evidence-tagged per-model cap, never from the
    provider-wide 262144 placeholder:

    * a hard ``confirmed`` cap is advertised unchanged;
    * a ``plausible`` cap is advertised but marked as an estimate
      (``estimated: true`` in the body, ``~`` prefix on the header);
    * no cap at all is passed through, or reported as the operator byte limit,
      depending on ``FAIGATE_UNVERIFIED_CAP_MODE`` — an invented token number is
      never produced.

    Whenever a ``limit`` is advertised, a ``unit`` field names whether the number
    is ``tokens`` (a per-model input cap) or ``bytes`` (the operator body limit),
    so a client never mistakes one for the other.
    """
    if exc is not None:
        logger.info("Payload rejected as too large: %s", exc)

    body: dict[str, Any] = {
        "error": message,
        "type": "payload_too_large",
    }
    headers: dict[str, str] = {}

    if limit is not None:
        resolved_limit = limit
        estimated = False
        unit = "tokens"
    else:
        resolved_limit, estimated = _resolve_advertised_input_limit(model_id)
        unit = "tokens"
        if resolved_limit is None and _unverified_cap_mode() == "byte_limit":
            config = globals().get("_config")
            security = getattr(config, "security", {}) or {}
            resolved_limit = int(security.get("max_json_body_bytes", 1_048_576))
            estimated = False
            unit = "bytes"

    if resolved_limit is not None:
        body["limit"] = resolved_limit
        body["unit"] = unit
        if estimated:
            body["estimated"] = True
        headers["x-faigate-request-limit"] = f"{'~' if estimated else ''}{resolved_limit}"
    return JSONResponse(body, status_code=413, headers=headers)


def _sanitize_header_value(value: Any, *, max_chars: int | None = None) -> str:
    """Normalize a user-controlled header value to a bounded printable string."""
    text = str(value or "").strip()
    cleaned = "".join(ch for ch in text if ch.isprintable() and ch not in "\r\n")
    if max_chars and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
    return cleaned


def _header_safe(value: Any) -> str:
    """Return a latin-1/ASCII-safe header value (HTTP headers cannot carry arbitrary Unicode)."""
    text = str(value if value is not None else "").replace("\u2192", "->")
    text = "".join(ch if ch.isprintable() or ch == " " else "?" for ch in text)
    return text.encode("ascii", "replace").decode("ascii")


def _sanitize_token(value: Any, *, default: str, max_chars: int | None = None) -> str:
    """Normalize one token-like value for metrics, tracing, and policy surfaces."""
    cleaned = _sanitize_header_value(value, max_chars=max_chars).lower()
    if not cleaned:
        return default
    normalized = _SAFE_TOKEN_RE.sub("-", cleaned).strip("-")
    return normalized or default


def _provider_error_category(status: int, detail: str) -> str:
    """Return a coarse provider-error category without exposing upstream details."""
    if status == 0:
        lowered = detail.lower()
        if "timeout" in lowered:
            return "timeout"
        if "connection error" in lowered:
            return "connection_error"
        return "transport_error"
    if 400 <= status < 500:
        return "upstream_client_error"
    if status >= 500:
        return "upstream_server_error"
    return "provider_error"


def _serialize_provider_attempt_error(
    provider_name: str,
    exc: ProviderError,
    *,
    category_override: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a sanitized provider-attempt failure object for client responses."""
    payload = {
        "provider": provider_name,
        "status": exc.status,
        "category": category_override or _provider_error_category(exc.status, exc.detail),
    }
    if extra:
        payload.update(extra)
    return payload


def _provider_quota_group(provider: Any) -> str:
    """Return the configured shared quota group for one route, if any."""

    return str(getattr(provider, "transport", {}).get("quota_group", "") or "").strip()


async def _refresh_local_worker_probes(force: bool = False) -> None:
    """Refresh local-worker health state when probes are due."""
    timeout_seconds = float(_config.health.get("timeout_seconds", 10))
    check_interval = float(_config.health.get("check_interval_seconds", 300))
    recovery_interval = float(_config.health.get("recovery_check_interval_seconds", 60))

    for provider in _providers.values():
        if provider.contract != "local-worker":
            continue

        interval = recovery_interval if not provider.health.healthy else check_interval
        due = force or provider.health.last_check == 0 or (time.time() - provider.health.last_check) >= interval

        if not due:
            continue

        ok = await provider.probe_health(timeout_seconds=timeout_seconds)
        logger.info(
            "Local worker probe: %s -> %s",
            provider.name,
            "healthy" if ok else "unhealthy",
        )


async def _refresh_provider_source_catalog(*, force: bool = False) -> list[dict[str, Any]]:
    """Refresh provider source snapshots without blocking gateway startup or runtime."""
    if _provider_catalog_store is None:
        return []
    source_refresh_cfg = _config.provider_source_refresh
    if not source_refresh_cfg.get("enabled"):
        return []

    provider_ids = list(source_refresh_cfg.get("providers") or [])
    for source in list_provider_sources(provider_ids):
        _provider_catalog_store.upsert_source(source)

    target_ids = provider_ids if force else due_provider_ids(_provider_catalog_store, provider_ids=provider_ids)
    if not target_ids:
        return []

    refresher = ProviderCatalogRefresher(_provider_catalog_store)
    refresh_results = await asyncio.to_thread(
        refresher.refresh,
        provider_ids=target_ids,
        timeout_seconds=float(source_refresh_cfg.get("timeout_seconds") or 10.0),
    )
    await asyncio.to_thread(
        record_availability_from_config,
        _provider_catalog_store,
        config_path=_provider_catalog_config_path(),
        health_payload={"providers": {item["name"]: item for item in _build_provider_inventory()}},
    )
    await asyncio.to_thread(
        refresh_local_model_availability,
        _provider_catalog_store,
        config_path=_provider_catalog_config_path(),
        provider_ids=target_ids,
        timeout_seconds=float(source_refresh_cfg.get("timeout_seconds") or 10.0),
    )
    ok_count = sum(1 for item in refresh_results if item.ok)
    logger.info(
        "Provider source refresh completed: %s/%s source endpoints succeeded (%s)",
        ok_count,
        len(refresh_results),
        "startup" if force else "scheduled",
    )
    return [
        {
            "provider_id": item.provider_id,
            "endpoint_kind": item.endpoint_kind,
            "ok": item.ok,
            "changes_count": item.changes_count,
            "error": item.error,
        }
        for item in refresh_results
    ]


async def _provider_source_refresh_loop() -> None:
    """Run conservative background source refreshes on a long interval."""
    interval_seconds = int(_config.provider_source_refresh.get("interval_seconds") or 21600)
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            await _refresh_provider_source_catalog(force=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("Provider source catalog scheduled refresh skipped: %s", exc)


def _metadata_resolver_config() -> ResolverConfig:
    metadata_cfg = _config.metadata
    config = ResolverConfig.from_env()
    public_url = str(metadata_cfg.get("public_catalog_url") or "").strip()
    private_url = str(metadata_cfg.get("private_catalog_url") or "").strip()
    refresh_hours = float(metadata_cfg.get("refresh_interval_hours") or 0.0)
    timeout_seconds = float(metadata_cfg.get("timeout_seconds") or config.timeout_seconds)
    return ResolverConfig(
        public_url=public_url or config.public_url,
        private_url=private_url or config.private_url,
        token=config.token,
        refresh_interval_seconds=refresh_hours * 3600,
        timeout_seconds=timeout_seconds,
    )


async def _refresh_metadata_catalog(*, force: bool = False) -> dict[str, Any]:
    """Refresh the curated metadata catalog cache outside the request path.

    When *force* is ``True`` the result includes a before/after change
    comparison produced by :meth:`CatalogResolver.trigger_sync`.
    """
    metadata_cfg = _config.metadata
    if not metadata_cfg.get("enabled", True):
        return {"skipped": True, "reason": "disabled"}
    refresh_hours = float(metadata_cfg.get("refresh_interval_hours") or 0.0)
    if refresh_hours <= 0:
        return {"skipped": True, "reason": "refresh disabled"}

    resolver = CatalogResolver(config=_metadata_resolver_config())
    result = await asyncio.to_thread(
        resolver.trigger_sync if force else resolver.resolve,
    )
    if force:
        # trigger_sync returns the rich dict directly
        provider_count = result["providers_after"]
        logger.info(
            "Metadata catalog refresh completed: source=%s providers=%s changes=%s",
            result["source"],
            provider_count,
            result["changes"]["kind"],
        )
        return result
    # resolve() returns a ResolvedCatalog
    provider_count = len(result.payload.get("providers", {}))
    logger.info(
        "Metadata catalog refresh completed: source=%s providers=%s%s",
        result.source,
        provider_count,
        " force" if force else "",
    )
    return {
        "source": result.source,
        "providers": provider_count,
        "etag": result.etag,
        "notes": result.notes,
    }


async def _metadata_catalog_sync_loop() -> None:
    """Refresh remote metadata catalog on the configured cadence with backoff."""
    refresh_hours = float(_config.metadata.get("refresh_interval_hours") or 0.0)
    interval_seconds = max(int(refresh_hours * 3600), 0)
    if interval_seconds <= 0:
        return
    backoff_steps = [300, 900, 3600]
    failure_count = 0
    while True:
        await asyncio.sleep(interval_seconds if failure_count == 0 else backoff_steps[min(failure_count - 1, 2)])
        try:
            await _refresh_metadata_catalog(force=True)
            failure_count = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            failure_count += 1
            logger.warning("Metadata catalog scheduled refresh failed: %s", exc)


def _collect_routing_headers(request: Request) -> dict[str, str]:
    """Return the request headers that are relevant for routing decisions."""
    prefixes = ("x-openclaw", "x-faigate")
    max_chars = int((_config.security or {}).get("max_header_value_chars", 160))
    return {
        k.lower(): _sanitize_header_value(v, max_chars=max_chars)
        for k, v in request.headers.items()
        if k.lower().startswith(prefixes)
    }


def _collect_anthropic_bridge_headers(request: Request) -> dict[str, str]:
    """Return routing headers plus bridge-specific client/source hints."""

    headers = _collect_routing_headers(request)
    max_chars = int((_config.security or {}).get("max_header_value_chars", 160))
    bridge_source = _sanitize_token(
        request.headers.get("anthropic-client")
        or request.headers.get("x-faigate-client")
        or request.headers.get("x-claude-code-client")
        or "claude-code",
        default="claude-code",
        max_chars=max_chars,
    )
    headers.setdefault("x-faigate-client", bridge_source)
    headers.setdefault("x-faigate-surface", "anthropic-messages")
    for header_name in ("anthropic-version", "anthropic-beta", "user-agent"):
        value = request.headers.get(header_name)
        if value:
            headers[header_name] = _sanitize_header_value(value, max_chars=max_chars)
    return headers


def _anthropic_bridge_surface_enabled() -> bool:
    """Return whether the Anthropic-compatible surface should be exposed."""

    if "_config" not in globals():
        return False
    bridge = _config.anthropic_bridge
    surfaces = _config.api_surfaces
    return bool(bridge.get("enabled", False) and surfaces.get("anthropic_messages", False))


def _resolve_anthropic_requested_model(request: CanonicalChatRequest) -> CanonicalChatRequest:
    """Apply configured Anthropic bridge aliases without changing wire parsing."""

    alias_map = _config.anthropic_bridge.get("model_aliases", {})
    requested_model_raw = str(request.requested_model or "").strip()
    requested_model = str(
        alias_map.get(
            requested_model_raw,
            alias_map.get(
                requested_model_raw.lower(),
                alias_map.get(
                    _normalize_anthropic_model_alias(requested_model_raw),
                    request.requested_model,
                ),
            ),
        )
    )
    if requested_model == request.requested_model:
        return request
    metadata = dict(request.metadata)
    metadata.setdefault("requested_model_original", request.requested_model)
    metadata["requested_model_resolved"] = requested_model
    return CanonicalChatRequest(
        client=request.client,
        surface=request.surface,
        requested_model=requested_model,
        system=request.system,
        messages=list(request.messages),
        tools=list(request.tools),
        stream=request.stream,
        metadata=metadata,
    )


def _normalize_anthropic_model_alias(model_id: str) -> str:
    """Return a stable alias key for Claude-native model ids.

    Claude Code sometimes sends model ids with display-oriented suffixes like
    ``[1m]``. The bridge should treat those as the same model family for alias
    resolution instead of forcing operators to encode every formatting variant.
    """

    normalized = str(model_id or "").strip().lower()
    if not normalized:
        return ""
    normalized = re.sub(r"\[[^\]]+]", "", normalized).strip()
    return normalized


def _collect_operator_context(headers: dict[str, str]) -> tuple[str, str]:
    """Return operator action and client tag hints from request headers."""
    max_chars = int((_config.security or {}).get("max_header_value_chars", 160))
    action = _sanitize_token(
        headers.get("x-faigate-operator-action", "update-check"),
        default="update-check",
        max_chars=max_chars,
    )
    client_tag = _sanitize_token(
        headers.get("x-faigate-client", "operator"),
        default="operator",
        max_chars=max_chars,
    )
    return action, client_tag


def _match_client_profile_rule(match: dict, headers: dict[str, str]) -> bool:
    """Evaluate one client profile match block."""
    if not match:
        return True
    if "all" in match:
        return all(_match_client_profile_rule(item, headers) for item in match["all"])
    if "any" in match:
        return any(_match_client_profile_rule(item, headers) for item in match["any"])
    if "header_present" in match:
        return all(header_name in headers for header_name in match["header_present"])
    if "header_contains" in match:
        for header_name, patterns in match["header_contains"].items():
            header_value = headers.get(header_name, "").lower()
            if any(pattern.lower() in header_value for pattern in patterns):
                return True
        return False
    return False


def _resolve_client_profile(
    config: Config, headers: dict[str, str], profile_override: str | None = None
) -> tuple[str, dict[str, object]]:
    """Resolve the active client profile and its routing hints from request headers."""
    profiles_cfg = config.client_profiles
    default_profile = profiles_cfg.get("default", "generic")
    active_profile = default_profile

    if profile_override and profile_override in profiles_cfg.get("profiles", {}):
        active_profile = profile_override
    elif profile_override:
        logger.warning("Ignoring unknown request hook profile override: %s", profile_override)

    elif profiles_cfg.get("enabled"):
        for rule in profiles_cfg.get("rules", []):
            if _match_client_profile_rule(rule.get("match", {}), headers):
                active_profile = rule["profile"]
                break

    hints = profiles_cfg.get("profiles", {}).get(active_profile, {})
    return active_profile, hints


def _resolve_client_tag(headers: dict[str, str], client_profile: str) -> str:
    """Return a stable client tag for metrics and trace grouping."""
    if headers.get("x-faigate-client"):
        return _sanitize_token(
            headers["x-faigate-client"],
            default=client_profile,
            max_chars=int((_config.security or {}).get("max_header_value_chars", 160)),
        )
    if headers.get("x-openclaw-source"):
        return "openclaw"
    return client_profile


def _merge_select_hints(*selects: dict[str, Any]) -> dict[str, Any]:
    """Merge policy-like hint mappings without losing list/dict values."""
    merged: dict[str, Any] = {
        "allow_providers": [],
        "deny_providers": [],
        "prefer_providers": [],
        "prefer_tiers": [],
        "require_capabilities": [],
        "capability_values": {},
        "routing_mode": "",
    }

    for select in selects:
        if not select:
            continue

        routing_mode = str(select.get("routing_mode", "") or "").strip()
        if routing_mode:
            merged["routing_mode"] = routing_mode

        for key in (
            "allow_providers",
            "deny_providers",
            "prefer_providers",
            "prefer_tiers",
            "require_capabilities",
        ):
            values = select.get(key, [])
            if isinstance(values, str):
                values = [values]
            elif not isinstance(values, list):
                continue
            for value in values:
                if value not in merged[key]:
                    merged[key].append(value)

        raw_capability_values = select.get("capability_values", {})
        if not isinstance(raw_capability_values, dict):
            continue
        for capability, values in raw_capability_values.items():
            normalized_values = values if isinstance(values, list) else [values]
            merged["capability_values"].setdefault(capability, [])
            for value in normalized_values:
                if value not in merged["capability_values"][capability]:
                    merged["capability_values"][capability].append(value)

    return merged


def _find_routing_mode(config: Config, mode_name: str) -> tuple[str, dict[str, Any]] | None:
    """Return one configured routing mode by name or alias."""
    modes_cfg = config.routing_modes
    if not modes_cfg.get("enabled"):
        return None

    normalized = str(mode_name or "").strip().lower()
    if not normalized:
        return None

    for name, spec in modes_cfg.get("modes", {}).items():
        names = [name.lower(), *(alias.lower() for alias in spec.get("aliases", []))]
        if normalized in names:
            return name, spec
    return None


def _find_model_shortcut(config: Config, shortcut_name: str) -> tuple[str, dict[str, Any]] | None:
    """Return one configured model shortcut by name or alias."""
    shortcuts_cfg = config.model_shortcuts
    if not shortcuts_cfg.get("enabled"):
        return None

    normalized = str(shortcut_name or "").strip().lower()
    if not normalized:
        return None

    for name, spec in shortcuts_cfg.get("shortcuts", {}).items():
        names = [name.lower(), *(alias.lower() for alias in spec.get("aliases", []))]
        if normalized in names:
            return name, spec
    return None


def _normalize_model_id(model_id: Any) -> str:
    """Normalize a requested model id for identity and routing resolution.

    The id is lowercased and trimmed. Some clients namespace model ids with the
    gateway name (for example "faigate/openai-codex-5.4-medium"); the "faigate/"
    namespace is stripped before providers, shortcuts, or routing modes resolve.
    """
    normalized = str(model_id or "auto").strip().lower() or "auto"
    if normalized.startswith("faigate/"):
        normalized = normalized.split("/", 1)[1] or "auto"
    return normalized


def _resolve_requested_model(
    config: Config,
    model_requested: str,
    *,
    profile_hints: dict[str, Any] | None = None,
) -> tuple[str, str | None, str | None, str | None, dict[str, Any]]:
    """Resolve virtual modes and shortcuts into provider or routing hints.

    Returns:
      effective_model_requested,
      direct_provider_name,
      resolved_mode_name,
      resolved_shortcut_name,
      merged_mode_hints
    """
    normalized = _normalize_model_id(model_requested)

    if normalized != "auto" and normalized in _providers:
        return normalized, normalized, None, None, {}

    shortcut = _find_model_shortcut(config, normalized)
    if shortcut:
        shortcut_name, shortcut_spec = shortcut
        return (
            shortcut_spec["target"],
            shortcut_spec["target"],
            None,
            shortcut_name,
            {},
        )

    requested_mode = None
    if normalized == "auto":
        profile_mode = str((profile_hints or {}).get("routing_mode", "") or "").strip()
        if profile_mode:
            requested_mode = profile_mode
        else:
            default_mode = str(config.routing_modes.get("default", "auto") or "auto").strip()
            if default_mode != "auto":
                requested_mode = default_mode
    else:
        requested_mode = normalized

    mode = _find_routing_mode(config, requested_mode or "")
    if mode:
        mode_name, mode_spec = mode
        return "auto", None, mode_name, None, dict(mode_spec.get("select", {}))

    return normalized, None, None, None, {}


def _is_known_model_identity(
    model_id: str,
    config: Config,
    *,
    routable_by_name: bool = False,
) -> bool:
    """Return whether a requested model id resolves to a routable identity.

    The routing engine is the single source of truth for what is routable, so the
    check delegates to ``Router.model_requested_is_accepted``: the same call that
    decides whether ``/v1/models`` advertises an id decides whether a request may
    use it. The router is consulted first; a lightweight config-only fallback
    keeps the check honest when no router is installed (for example in tests).

    When a router is installed it is consulted with the *instantiated* backend
    names (``_providers``), not the raw config provider names. A bare provider
    name is a routing target, not a request id: a provider whose backend never
    instantiated (for example an unresolved ``${ENV_VAR}`` key kept it out of
    ``_providers``) is neither accepted nor listed.

    ``routable_by_name`` is retained for callers that already resolved the id
    against a router. It is always superseded by the router query when a router
    is installed, because the router is authoritative.

    The check fails open. If identity resolution cannot be completed — for
    example because an internal knowledge source is unavailable — the id is
    treated as known and a warning is logged, so an internal error never turns a
    potentially valid id into a 404.
    """

    try:
        router = globals().get("_router")
        if router is not None:
            provider_names = frozenset(globals().get("_providers", {}))
            return bool(router.model_requested_is_accepted(model_id, provider_names=provider_names))

        if routable_by_name:
            return True
        normalized = _normalize_model_id(model_id)
        if normalized == "auto":
            return True
        if normalized in _providers:
            return True
        if _find_model_shortcut(config, normalized):
            return True
        if _find_routing_mode(config, normalized):
            return True
        return False
    except Exception as exc:  # pragma: no cover - defensive fail-open guard
        logger.warning("Model identity check failed open for %r: %s", model_id, exc)
        return True


def _build_attempt_order(
    primary_provider: str,
    *,
    required_capabilities: list[str] | None = None,
) -> list[str]:
    """Return the provider attempt order for one routed request."""
    attempt_order = []
    for provider_name in [primary_provider, *_config.fallback_chain]:
        provider = _providers.get(provider_name)
        if not provider or provider_name in attempt_order:
            continue
        if required_capabilities and any(
            not provider.capabilities.get(capability) for capability in required_capabilities
        ):
            continue
        attempt_order.append(provider_name)
    return attempt_order


def _provider_runtime_state_snapshot() -> dict[str, dict[str, Any]]:
    return _adaptive_state.snapshot() if "_adaptive_state" in globals() else {}


def _provider_transport_snapshot(provider: Any) -> dict[str, Any]:
    return dict(getattr(provider, "transport", {}) or {})


def _provider_request_readiness(provider: Any) -> dict[str, Any]:
    runtime_state = _provider_runtime_state_snapshot().get(getattr(provider, "name", ""), {})
    runtime_penalty = int(runtime_state.get("penalty", 0) or 0)
    runtime_issue_type = str(runtime_state.get("last_issue_type") or "")
    runtime_window_state = str(runtime_state.get("window_state") or "clear")
    runtime_cooldown_remaining = int(runtime_state.get("cooldown_remaining_s", 0) or 0)
    runtime_degraded_remaining = int(runtime_state.get("degraded_remaining_s", 0) or 0)
    runtime_recovered_recently = bool(runtime_state.get("recovered_recently"))
    runtime_recovery_remaining = int(runtime_state.get("recovery_remaining_s", 0) or 0)
    runtime_last_recovered_issue = str(runtime_state.get("last_recovered_issue_type") or "")

    if hasattr(provider, "request_readiness"):
        state = dict(provider.request_readiness() or {})
    else:
        ready = bool(getattr(getattr(provider, "health", None), "healthy", True))
        state = {
            "ready": ready,
            "status": "ready" if ready else "degraded",
            "reason": "provider stub does not expose request-readiness details",
            "probe_strategy": "unknown",
        }

    state["runtime_penalty"] = runtime_penalty
    state["runtime_issue_type"] = runtime_issue_type
    state["runtime_cooldown_active"] = False
    state["runtime_window_state"] = runtime_window_state
    state["runtime_cooldown_remaining_s"] = runtime_cooldown_remaining
    state["runtime_degraded_remaining_s"] = runtime_degraded_remaining
    state["runtime_cooldown_until"] = float(runtime_state.get("cooldown_until", 0.0) or 0.0)
    state["runtime_degraded_until"] = float(runtime_state.get("degraded_until", 0.0) or 0.0)
    state["runtime_recovered_recently"] = runtime_recovered_recently
    state["runtime_recovery_remaining_s"] = runtime_recovery_remaining
    state["runtime_last_recovered_issue_type"] = runtime_last_recovered_issue

    # OAuth token health is additive to (and independent of) the api-key check
    # above.  An OAuthBackend exposes a TokenStore; map its persisted token
    # state into a named readiness sub-block so a green readout reflects real
    # token health, not merely the presence of an injected api_key string.
    token_store = getattr(provider, "token_store", None)
    if token_store is not None:
        state["oauth"] = oauth_readiness_block(
            token_store.get(getattr(provider, "name", "")),
        )

    if runtime_window_state == "cooldown" and runtime_issue_type in {
        "auth-invalid",
        "endpoint-mismatch",
        "model-unavailable",
        "quota-exhausted",
        "rate-limited",
    }:
        state["ready"] = False
        state["status"] = runtime_issue_type
        state["reason"] = (
            "route is in runtime cooldown for another "
            f"{runtime_cooldown_remaining}s after recent {runtime_issue_type.replace('-', ' ')} failures"
        )
        state["runtime_cooldown_active"] = True
        state["operator_hint"] = "keep this route out of primary traffic until the cooldown pressure drops"
    elif runtime_window_state == "degraded" and runtime_issue_type and bool(state.get("ready")):
        state["status"] = "ready-degraded"
        state["reason"] = (
            "route is still request-ready but operating under recent "
            f"{runtime_issue_type.replace('-', ' ')} pressure for another {runtime_degraded_remaining}s"
        )
        state["operator_hint"] = "prefer lower-pressure siblings while this route recovers"
    elif runtime_recovered_recently and bool(state.get("ready")):
        state["status"] = "ready-recovered"
        state["reason"] = (
            "route recovered via a recent successful retry after "
            f"{runtime_last_recovered_issue.replace('-', ' ') or 'runtime'} issues "
            f"({runtime_recovery_remaining}s recovery watch left)"
        )
        state["operator_hint"] = "route can carry traffic again; keep it under observation during the recovery window"
    elif runtime_penalty >= 20 and runtime_issue_type in {
        "quota-exhausted",
        "rate-limited",
        "model-unavailable",
    }:
        state["ready"] = False
        state["status"] = runtime_issue_type
        state["reason"] = f"route is in runtime cooldown after recent {runtime_issue_type.replace('-', ' ')} failures"
        state["runtime_cooldown_active"] = True
        state["operator_hint"] = "keep this route out of primary traffic until the cooldown pressure drops"
    elif runtime_penalty >= 12 and runtime_issue_type and bool(state.get("ready")):
        state["status"] = "ready-degraded"
        state["reason"] = (
            f"route is still request-ready but operating under recent {runtime_issue_type.replace('-', ' ')} pressure"
        )
        state["operator_hint"] = "prefer lower-pressure siblings while this route recovers"
    return state


def _mode_eligible_provider_names(
    config: Config | None = None,
    providers: dict[str, Any] | None = None,
) -> set[str]:
    """Return the provider names at least one enabled routing mode could select.

    A routing mode is an address: a client that asks for the mode (or for
    ``auto``, which resolves to the default mode) reaches whichever provider the
    mode's policy selector ranks first. A provider that is eligible in some mode
    is therefore addressable even when no static rule names it — exactly the
    case ``Router._select_policy_provider`` serves.

    Eligibility is decided by the same method the request path uses
    (``Router._provider_matches_policy``) rather than re-derived here, so the
    addressability answer cannot drift from the routing it describes.
    """
    cfg = config if config is not None else _config
    provider_map = providers if providers is not None else _providers
    if cfg is None or not provider_map:
        return set()

    modes = cfg.routing_modes
    if not modes.get("enabled"):
        return set()

    router = Router(cfg)
    ctx = _mode_probe_context(provider_map)
    eligible: set[str] = set()
    for name, provider in provider_map.items():
        provider_cfg = cfg.provider(name)
        if not isinstance(provider_cfg, dict):
            provider_cfg = _provider_config_view(provider)
        for mode in modes.get("modes", {}).values():
            if router._provider_matches_policy(provider_cfg, name, mode.get("select", {}) or {}, ctx):
                eligible.add(name)
                break
    return eligible


def _provider_config_view(provider: Any) -> dict[str, Any]:
    """Return the config-shaped mapping a backend exposes, for policy matching.

    ``_provider_matches_policy`` reads the provider's identity ``name``,
    ``capabilities`` and ``tier`` off this mapping — its allow/deny filters
    match against that ``name``. When a provider is not in the config (a virtual
    provider registered by a community hook) the caller falls back to the
    backend instance, which carries the same fields, so eligibility is still
    answered by the routing method itself.
    """
    return {
        "name": str(getattr(provider, "name", "") or ""),
        "capabilities": dict(getattr(provider, "capabilities", {}) or {}),
        "tier": str(getattr(provider, "tier", "") or ""),
    }


def _mode_probe_context(provider_map: dict[str, Any]) -> Any:
    """Build a request-shaped context for policy eligibility probes.

    Policy matching is dimension-aware (tier, cost, capability, image sizing),
    so it needs a context. Addressability asks the *weakest* question — "could
    any request reach this name" — so the context carries no requirements, which
    makes every provider that a mode's allow/deny/capability filters permit
    eligible.

    ``providers`` holds the **config mapping** per name, not the backend: the
    policy selector reads provider fields off this mapping (see
    ``_provider_config_view``), and handing it backends would leave those reads
    empty so that name-based allow/deny filters silently matched nothing.
    """
    from .router import _RoutingContext as _RouterCtx

    return _RouterCtx(
        system_prompt="",
        last_user_message="",
        full_text="",
        total_tokens=0,
        stable_prefix_tokens=0,
        requested_output_tokens=0,
        total_requested_tokens=0,
        requested_image_outputs=0,
        requested_image_side_px=0,
        requested_image_size="",
        requested_image_policy="",
        required_capability="",
        cache_preference="",
        model_requested="auto",
        has_tools=False,
        client_profile="",
        profile_hints={},
        hook_hints={},
        applied_hooks=[],
        headers={},
        provider_health={},
        provider_runtime_state={},
        providers={
            str(name): (provider if isinstance(provider, dict) else _provider_config_view(provider))
            for name, provider in provider_map.items()
        },
        request_insights={},
    )


def _request_readiness_summary() -> dict[str, Any]:
    statuses: dict[str, int] = {}
    ready = 0
    for provider in _providers.values():
        state = _provider_request_readiness(provider)
        status = str(state.get("status") or "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        if state.get("ready"):
            ready += 1

    total = len(_providers)
    return {
        "providers_total": total,
        "providers_ready": ready,
        "providers_not_ready": max(0, total - ready),
        "statuses": dict(sorted(statuses.items())),
    }


def _runtime_provider_lane_summary(provider_name: str) -> dict[str, Any]:
    provider = _providers.get(provider_name)
    lane = dict(getattr(provider, "lane", {}) or {}) if provider else {}
    return {
        "family": str(lane.get("family") or ""),
        "name": str(lane.get("name") or ""),
        "canonical_model": str(lane.get("canonical_model") or ""),
        "route_type": str(lane.get("route_type") or ""),
        "cluster": str(lane.get("cluster") or ""),
        "benchmark_cluster": str(lane.get("benchmark_cluster") or ""),
        "quality_tier": str(lane.get("quality_tier") or ""),
        "reasoning_strength": str(lane.get("reasoning_strength") or ""),
        "context_strength": str(lane.get("context_strength") or ""),
        "tool_strength": str(lane.get("tool_strength") or ""),
        "same_model_group": str(lane.get("same_model_group") or ""),
        "degrade_to": list(lane.get("degrade_to") or []),
    }


def _attempt_relation_details(selected_provider: str, attempted_provider: str) -> dict[str, Any]:
    selected_lane = _runtime_provider_lane_summary(selected_provider)
    attempted_lane = _runtime_provider_lane_summary(attempted_provider)

    same_model_route = bool(
        selected_lane.get("same_model_group")
        and selected_lane.get("same_model_group") == attempted_lane.get("same_model_group")
    ) or bool(
        selected_lane.get("canonical_model")
        and selected_lane.get("canonical_model") == attempted_lane.get("canonical_model")
    )
    same_cluster = bool(selected_lane.get("cluster") and selected_lane.get("cluster") == attempted_lane.get("cluster"))
    same_benchmark_cluster = bool(
        selected_lane.get("benchmark_cluster")
        and selected_lane.get("benchmark_cluster") == attempted_lane.get("benchmark_cluster")
    )
    preferred_degrade = bool(
        attempted_lane.get("canonical_model")
        and attempted_lane.get("canonical_model") in (selected_lane.get("degrade_to") or [])
    )
    selection_path = "fallback-chain"
    if same_model_route:
        selection_path = "same-lane-route"
    elif same_cluster:
        selection_path = "same-cluster-degrade"
    elif same_benchmark_cluster:
        selection_path = "same-benchmark-degrade"
    elif preferred_degrade:
        selection_path = "preferred-degrade"

    return {
        "same_model_route": same_model_route,
        "same_cluster": same_cluster,
        "same_benchmark_cluster": same_benchmark_cluster,
        "preferred_degrade": preferred_degrade,
        "selection_path": selection_path,
    }


def _decision_metric_fields(decision: RoutingDecision) -> dict[str, Any]:
    details = dict(decision.details or {})
    runtime_state = dict(details.get("route_runtime_state") or {})
    return {
        "canonical_model": str(details.get("canonical_model") or ""),
        "lane_family": str(details.get("lane_family") or ""),
        "route_type": str(details.get("route_type") or ""),
        "lane_cluster": str(details.get("lane_cluster") or ""),
        "selection_path": str(details.get("selection_path") or ""),
        "runtime_window_state": str(runtime_state.get("window_state") or ""),
        "recovered_recently": bool(runtime_state.get("recovered_recently")),
        "last_recovered_issue_type": str(runtime_state.get("last_recovered_issue_type") or ""),
        "decision_details": details,
    }


def _attempt_metric_fields(
    decision: RoutingDecision,
    attempted_provider: str,
    *,
    attempt_order: list[str] | None = None,
) -> dict[str, Any]:
    order = list(attempt_order or [])
    attempt_index = order.index(attempted_provider) + 1 if attempted_provider in order else 1
    actual_lane = _runtime_provider_lane_summary(attempted_provider)
    details = dict(decision.details or {})

    if attempted_provider == decision.provider_name:
        relation = {
            "same_model_route": False,
            "same_cluster": False,
            "same_benchmark_cluster": False,
            "preferred_degrade": False,
            "selection_path": str(details.get("selection_path") or "primary-selected"),
        }
    else:
        relation = _attempt_relation_details(decision.provider_name, attempted_provider)

    details.update(
        {
            "selected_provider": decision.provider_name,
            "attempted_provider": attempted_provider,
            "attempt_index": attempt_index,
            "attempt_count": len(order),
            "actual_lane": actual_lane,
            "actual_canonical_model": str(actual_lane.get("canonical_model") or ""),
            "actual_route_type": str(actual_lane.get("route_type") or ""),
            "actual_lane_cluster": str(actual_lane.get("cluster") or ""),
            "attempt_runtime_state": _provider_runtime_state_snapshot().get(
                attempted_provider,
                {},
            ),
            **relation,
        }
    )

    return {
        "canonical_model": str(actual_lane.get("canonical_model") or details.get("canonical_model") or ""),
        "lane_family": str(actual_lane.get("family") or details.get("lane_family") or ""),
        "route_type": str(actual_lane.get("route_type") or details.get("route_type") or ""),
        "lane_cluster": str(actual_lane.get("cluster") or details.get("lane_cluster") or ""),
        "selection_path": str(relation.get("selection_path") or details.get("selection_path") or ""),
        "runtime_window_state": str((details.get("attempt_runtime_state") or {}).get("window_state") or ""),
        "recovered_recently": bool((details.get("attempt_runtime_state") or {}).get("recovered_recently")),
        "last_recovered_issue_type": str(
            (details.get("attempt_runtime_state") or {}).get("last_recovered_issue_type") or ""
        ),
        "decision_details": details,
    }


def _trace_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    selection_paths: dict[str, int] = {}
    lane_families: dict[str, int] = {}
    runtime_windows: dict[str, int] = {}
    recovered_recently = 0
    for row in rows:
        selection_path = str(row.get("selection_path") or "").strip()
        if selection_path:
            selection_paths[selection_path] = selection_paths.get(selection_path, 0) + 1
        lane_family = str(row.get("lane_family") or "").strip()
        if lane_family:
            lane_families[lane_family] = lane_families.get(lane_family, 0) + 1
        runtime_window = str(row.get("runtime_window_state") or "").strip()
        if runtime_window:
            runtime_windows[runtime_window] = runtime_windows.get(runtime_window, 0) + 1
        if bool(row.get("recovered_recently")):
            recovered_recently += 1
    return {
        "selection_paths": dict(sorted(selection_paths.items())),
        "lane_families": dict(sorted(lane_families.items())),
        "runtime_windows": dict(sorted(runtime_windows.items())),
        "recovered_recently": recovered_recently,
    }


def _alternative_loss_reasons(
    *,
    selected: dict[str, Any],
    alternative: dict[str, Any],
    request_insights: dict[str, Any],
    routing_posture: str,
) -> list[str]:
    reasons: list[str] = []
    selected_cost = float(selected.get("estimated_request_cost_usd") or 0.0)
    alternative_cost = float(alternative.get("estimated_request_cost_usd") or 0.0)
    selected_reasoning = str(selected.get("reasoning_strength") or "")
    alternative_reasoning = str(alternative.get("reasoning_strength") or "")
    selected_quality = str(selected.get("quality_tier") or "")
    alternative_quality = str(alternative.get("quality_tier") or "")
    selected_benchmark = int(selected.get("benchmark_request_score") or 0)
    alternative_benchmark = int(alternative.get("benchmark_request_score") or 0)
    complexity_profile = str(request_insights.get("complexity_profile") or "")
    signal_groups = [str(item) for item in (request_insights.get("signal_groups") or []) if item]

    if alternative_cost > 0 and selected_cost > 0 and alternative_cost <= (selected_cost * 0.6):
        if alternative_benchmark < selected_benchmark:
            reasons.append(
                "Cheaper, but benchmark fit was weaker for "
                + (", ".join(signal_groups) if signal_groups else "the current request")
                + "."
            )
        elif alternative_reasoning and alternative_reasoning != selected_reasoning:
            reasons.append("Cheaper, but reasoning depth was weaker for this request.")
        else:
            reasons.append("Cheaper, but the overall route fit still ranked lower.")

    strength_rank = {"low": 1, "mid": 2, "high": 3, "variable": 2}
    if strength_rank.get(alternative_reasoning, 0) < strength_rank.get(selected_reasoning, 0):
        reasons.append("Reasoning strength was lower than the selected lane.")

    quality_rank = {
        "free": 1,
        "budget": 2,
        "mid": 3,
        "high": 4,
        "premium": 5,
        "variable": 3,
    }
    if quality_rank.get(alternative_quality, 0) < quality_rank.get(selected_quality, 0):
        if routing_posture in {"quality", "balanced", "auto"} or complexity_profile in {
            "medium",
            "high",
        }:
            reasons.append("Quality tier was lower than the chosen lane.")

    if alternative_benchmark < selected_benchmark and signal_groups:
        reasons.append("Benchmark cluster matched fewer request signals than the selected lane.")

    if int(alternative.get("kilo_score") or 0) < int(selected.get("kilo_score") or 0):
        reasons.append("Kilo lane strategy fit was weaker for this request shape.")

    if (
        str(alternative.get("freshness_status") or "") == "stale"
        and str(selected.get("freshness_status") or "") != "stale"
    ):
        reasons.append("Benchmark and cost assumptions were staler.")

    if int(alternative.get("runtime_penalty") or 0) > 0:
        reasons.append("Runtime penalty or cooldown pressure was active.")

    if (
        routing_posture == "quality"
        and str(selected.get("route_type") or "") == "direct"
        and str(alternative.get("route_type") or "") == "aggregator"
    ):
        reasons.append("Quality posture kept the direct route ahead of an aggregator path.")

    if not reasons and alternative.get("reason"):
        reasons.append(str(alternative.get("reason") or ""))
    return reasons


def _build_route_summary(decision: RoutingDecision) -> dict[str, Any]:
    details = dict(decision.details or {})
    request_insights = dict(details.get("request_insights") or {})
    heuristic_match = dict(details.get("heuristic_match") or {})
    rankings = list(details.get("candidate_ranking") or details.get("score_ranking") or [])
    selected_row = next(
        (row for row in rankings if str(row.get("provider") or "") == decision.provider_name),
        {},
    )
    selected = {
        "provider": decision.provider_name,
        "canonical_model": str(details.get("canonical_model") or ""),
        "lane_family": str(details.get("lane_family") or ""),
        "lane_name": str(details.get("lane_name") or ""),
        "route_type": str(details.get("route_type") or ""),
        "lane_cluster": str(details.get("lane_cluster") or ""),
        "benchmark_cluster": str(details.get("benchmark_cluster") or selected_row.get("benchmark_cluster") or ""),
        "quality_tier": str(details.get("quality_tier") or selected_row.get("quality_tier") or ""),
        "reasoning_strength": str(details.get("reasoning_strength") or selected_row.get("reasoning_strength") or ""),
        "benchmark_request_score": int(selected_row.get("benchmark_request_score") or 0),
        "cost_tier": str(details.get("cost_tier") or selected_row.get("cost_tier") or ""),
        "estimated_request_cost_usd": float(selected_row.get("estimated_request_cost_usd") or 0.0),
        "kilo_score": int(selected_row.get("kilo_score") or 0),
        "kilo_mode": str(selected_row.get("kilo_mode") or ""),
        "kilo_reasons": list(selected_row.get("kilo_reasons") or []),
        "freshness_status": str(details.get("freshness_status") or selected_row.get("freshness_status") or ""),
        "review_age_days": int(details.get("review_age_days") or selected_row.get("review_age_days") or -1),
        "selection_path": str(details.get("selection_path") or "primary-selected"),
    }

    why_selected: list[str] = []
    if decision.layer == "direct":
        why_selected.append(decision.reason)
    elif decision.layer == "heuristic":
        why_selected.append(f"Matched heuristic '{decision.rule_name}'.")
    elif decision.layer == "profile":
        why_selected.append(f"Client profile '{details.get('profile_name') or ''}' influenced routing.".strip())
    elif decision.layer == "fallback":
        why_selected.append("No stronger rule matched, so the fallback chain was used.")
    else:
        why_selected.append(decision.reason)

    if heuristic_match.get("matched_keywords"):
        why_selected.append(
            "Matched request keywords: "
            + ", ".join(str(item) for item in heuristic_match.get("matched_keywords") or [])
        )
    if heuristic_match.get("opencode_bias_applied"):
        why_selected.append("Opencode complexity bias promoted a stronger coding lane.")
    if heuristic_match.get("suppressed_for_complexity"):
        why_selected.append("Simple-query routing was suppressed because the request looked riskier.")
    for note in request_insights.get("complexity_reasons") or []:
        why_selected.append(str(note))
    if selected.get("benchmark_cluster") and request_insights.get("signal_groups"):
        why_selected.append(
            f"Benchmark fit favored {selected['benchmark_cluster']} for "
            + ", ".join(str(item) for item in request_insights.get("signal_groups") or [])
            + "."
        )
    if selected.get("estimated_request_cost_usd"):
        why_selected.append(
            "Estimated request cost is about "
            + f"${selected['estimated_request_cost_usd']:.6f}"
            + f" on the {selected.get('cost_tier') or 'current'} cost lane."
        )
    if selected.get("kilo_mode"):
        why_selected.append(f"Kilo frontier fit favored {selected['kilo_mode']} for this request.")
    for note in selected.get("kilo_reasons") or []:
        why_selected.append(str(note))
    if selected.get("freshness_status"):
        freshness_text = str(selected["freshness_status"])
        if selected.get("review_age_days", -1) >= 0:
            freshness_text += f" ({selected['review_age_days']}d since review)"
        why_selected.append(f"Benchmark/cost assumptions are currently {freshness_text}.")
    if selected["canonical_model"]:
        why_selected.append(
            f"Selected canonical lane {selected['canonical_model']} via {selected['route_type'] or 'default'} route."
        )

    alternatives: list[dict[str, Any]] = []
    why_cheaper_lanes_lost: list[str] = []
    selected_score = None
    if rankings:
        for row in rankings:
            if str(row.get("provider") or "") == decision.provider_name:
                selected_score = row.get("score_total")
                break
    for row in rankings:
        provider_name = str(row.get("provider") or "")
        if not provider_name or provider_name == decision.provider_name:
            continue
        reason_bits: list[str] = []
        if selected_score is not None and row.get("score_total") is not None:
            reason_bits.append(f"lower score ({row.get('score_total')} vs {selected_score})")
        if row.get("runtime_penalty"):
            reason_bits.append(f"runtime penalty {row.get('runtime_penalty')}")
        if row.get("route_type") and row.get("route_type") != selected["route_type"]:
            reason_bits.append(f"{row.get('route_type')} route")
        if row.get("benchmark_cluster") and row.get("benchmark_cluster") != selected.get("benchmark_cluster"):
            reason_bits.append(f"weaker benchmark fit ({row.get('benchmark_cluster')})")
        if row.get("estimated_request_cost_usd"):
            reason_bits.append(f"est. ${float(row.get('estimated_request_cost_usd') or 0.0):.6f}")
        if row.get("freshness_status") and row.get("freshness_status") != selected.get("freshness_status"):
            reason_bits.append(f"{row.get('freshness_status')} assumptions")
        alternatives.append(
            {
                "provider": provider_name,
                "canonical_model": str(row.get("canonical_model") or ""),
                "route_type": str(row.get("route_type") or ""),
                "lane_cluster": str(row.get("lane_cluster") or ""),
                "benchmark_cluster": str(row.get("benchmark_cluster") or ""),
                "quality_tier": str(row.get("quality_tier") or ""),
                "reasoning_strength": str(row.get("reasoning_strength") or ""),
                "benchmark_request_score": int(row.get("benchmark_request_score") or 0),
                "cost_tier": str(row.get("cost_tier") or ""),
                "estimated_request_cost_usd": float(row.get("estimated_request_cost_usd") or 0.0),
                "kilo_score": int(row.get("kilo_score") or 0),
                "kilo_mode": str(row.get("kilo_mode") or ""),
                "kilo_reasons": list(row.get("kilo_reasons") or []),
                "freshness_status": str(row.get("freshness_status") or ""),
                "review_age_days": int(row.get("review_age_days") or -1),
                "runtime_penalty": int(row.get("runtime_penalty") or 0),
                "reason": ", ".join(reason_bits) if reason_bits else "ranked below the selected route",
            }
        )
        alternatives[-1]["why_not_selected"] = _alternative_loss_reasons(
            selected=selected,
            alternative=alternatives[-1],
            request_insights=request_insights,
            routing_posture=str(details.get("routing_posture") or ""),
        )
        if float(alternatives[-1].get("estimated_request_cost_usd") or 0.0) > 0 and float(
            alternatives[-1].get("estimated_request_cost_usd") or 0.0
        ) <= max(0.0, float(selected.get("estimated_request_cost_usd") or 0.0) * 0.6):
            why_cheaper_lanes_lost.extend(alternatives[-1]["why_not_selected"])
        if len(alternatives) >= 3:
            break

    next_actions: list[dict[str, Any]] = []
    configured_provider_names = set(getattr(_config, "providers", {}).keys()) if _config else set()
    selected_refresh = build_provider_refresh_guidance(
        [decision.provider_name],
        freshness_overrides={
            decision.provider_name: {
                "freshness_status": selected.get("freshness_status"),
                "review_age_days": selected.get("review_age_days"),
            }
        },
        limit=1,
    )
    if selected_refresh:
        refresh = selected_refresh[0]
        next_actions.append(
            {
                "kind": "refresh-guidance",
                "title": f"Review {decision.provider_name} before leaning on it heavily",
                "detail": refresh.get("reason") or "",
                "path": "Provider Probe or Dashboard -> Provider detail",
                "target": decision.provider_name,
                "refresh_url": refresh.get("refresh_url") or "",
            }
        )

    add_recommendations = get_route_add_recommendations(
        configured_provider_names=configured_provider_names,
        canonical_model=selected["canonical_model"],
        degrade_to=list(details.get("degrade_to") or []),
        family=selected["lane_family"],
    )
    if add_recommendations:
        top_add = add_recommendations[0]
        next_actions.append(
            {
                "kind": "route-add",
                "title": (
                    f"Add {top_add.get('setup_provider_name') or top_add.get('provider_name')} for fuller lane coverage"
                ),
                "detail": str(top_add.get("reason") or ""),
                "path": "Provider Setup -> Guided Route Additions",
                "target": str(top_add.get("provider_name") or ""),
                "strategy": str(top_add.get("strategy") or ""),
            }
        )

    selected_cost = float(selected.get("estimated_request_cost_usd") or 0.0)
    cheaper_alternative = next(
        (
            item
            for item in alternatives
            if float(item.get("estimated_request_cost_usd") or 0.0) > 0
            and (float(item.get("estimated_request_cost_usd") or 0.0) <= max(0.0, selected_cost * 0.6))
        ),
        None,
    )
    if cheaper_alternative and str(details.get("routing_posture") or "") in {
        "balanced",
        "eco",
        "auto",
    }:
        next_actions.append(
            {
                "kind": "cost-review",
                "title": f"Review {cheaper_alternative['provider']} for cheaper default traffic",
                "detail": (
                    "A meaningfully cheaper alternative is already available if this request class "
                    "starts dominating your normal traffic."
                ),
                "path": "Client Scenarios or Client Wizard",
                "target": cheaper_alternative["provider"],
            }
        )

    return {
        "layer": decision.layer,
        "routing_posture": str(details.get("routing_posture") or ""),
        "complexity_profile": str(request_insights.get("complexity_profile") or ""),
        "complexity_score": int(request_insights.get("complexity_score") or 0),
        "signal_groups": list(request_insights.get("signal_groups") or []),
        "matched_signals": list(request_insights.get("matched_signals") or []),
        "complexity_reasons": list(request_insights.get("complexity_reasons") or []),
        "matched_keywords": list(heuristic_match.get("matched_keywords") or []),
        "selected": selected,
        "why_selected": why_selected,
        "why_cheaper_lanes_lost": list(dict.fromkeys(why_cheaper_lanes_lost)),
        "alternatives": alternatives,
        "next_actions": next_actions,
    }


def _decorate_direct_decision(decision: RoutingDecision) -> RoutingDecision:
    provider = _providers.get(decision.provider_name)
    if not provider:
        return decision
    lane = dict(getattr(provider, "lane", {}) or {})
    details = dict(decision.details or {})
    if lane:
        details.setdefault("selected_lane", lane)
        details.setdefault("canonical_model", str(lane.get("canonical_model") or ""))
        details.setdefault("lane_family", str(lane.get("family") or ""))
        details.setdefault("lane_name", str(lane.get("name") or ""))
        details.setdefault("route_type", str(lane.get("route_type") or ""))
        details.setdefault("lane_cluster", str(lane.get("cluster") or ""))
    details.setdefault("route_runtime_state", _provider_runtime_state_snapshot().get(provider.name, {}))
    decision.details = details
    return decision


def _context_window_evidence(provider: Any) -> dict[str, Any] | None:
    """Return the catalog evidence block for a provider's context window, or ``None``.

    The window a display surface prints comes from the catalog, which tags every
    fact with an ``evidence.level``: ``confirmed`` is a sourced fact, while
    ``plausible`` and ``unconfirmed`` are operating assumptions. The backend
    carries that block verbatim from the catalog (``providers.py``); this helper
    relays it unchanged.

    The level is deliberately *not* re-judged here. The catalog owns the facts
    and the evidence scale, and ``catalog_views`` owns the mapping from a level
    to what a consumer may do with it. A second verdict in the display code
    would be a second truth, free to drift from the first.

    The number stays visible next to the tag. Hiding a window because it is
    unverified would leave the operator unable to tell what the gateway is
    actually computing with — the worse failure.

    ``None`` means the catalog never judged this window: either the catalog does
    not stock the provider, or the operator declared the value outright. An
    absent tag carries that meaning and is not the same as ``unconfirmed``.
    """
    evidence = getattr(provider, "context_window_evidence", None)
    if not isinstance(evidence, dict) or not evidence:
        return None
    return dict(evidence)


def _serialize_provider(name: str) -> dict[str, Any] | None:
    """Return one provider snapshot for API responses."""
    provider = _providers.get(name)
    if not provider:
        return None

    return {
        "name": name,
        "model": provider.model,
        "backend": provider.backend_type,
        "contract": provider.contract,
        "tier": provider.tier,
        "healthy": provider.health.healthy,
        "capabilities": provider.capabilities,
        "context_window": provider.context_window,
        "context_window_evidence": _context_window_evidence(provider),
        "limits": provider.limits,
        "cache": provider.cache,
        "image": getattr(provider, "image", {}),
        "lane": getattr(provider, "lane", {}),
        "transport": _provider_transport_snapshot(provider),
        "request_readiness": _provider_request_readiness(provider),
        "route_runtime_state": _provider_runtime_state_snapshot().get(name, {}),
    }


def _build_provider_inventory(
    *,
    capability: str | None = None,
    healthy: bool | None = None,
) -> list[dict[str, Any]]:
    """Return a normalized provider inventory with optional filters."""
    rows: list[dict[str, Any]] = []
    for name, provider in _providers.items():
        if capability and not provider.capabilities.get(capability):
            continue
        if healthy is not None and bool(provider.health.healthy) != bool(healthy):
            continue

        lane = dict(get_provider_lane_binding(name))
        lane.update(dict(getattr(provider, "lane", {}) or {}))
        rows.append(
            {
                "name": name,
                "model": provider.model,
                "backend": provider.backend_type,
                "contract": provider.contract,
                "tier": provider.tier,
                "healthy": provider.health.healthy,
                "capabilities": provider.capabilities,
                "context_window": provider.context_window,
                "context_window_evidence": _context_window_evidence(provider),
                "limits": provider.limits,
                "cache": provider.cache,
                "image": getattr(provider, "image", {}),
                "lane": lane,
                "transport": _provider_transport_snapshot(provider),
                "request_readiness": _provider_request_readiness(provider),
                "route_runtime_state": _provider_runtime_state_snapshot().get(name, {}),
                "last_error": getattr(provider.health, "last_error", ""),
                "avg_latency_ms": getattr(provider.health, "avg_latency_ms", 0.0),
            }
        )

    return sorted(rows, key=lambda row: (row["healthy"] is False, row["name"]))


def _build_capability_coverage() -> dict[str, dict[str, Any]]:
    """Return operator-facing capability coverage across loaded providers."""
    coverage: dict[str, dict[str, Any]] = {}
    for name, provider in _providers.items():
        for capability, value in provider.capabilities.items():
            if value is not True:
                continue
            bucket = coverage.setdefault(
                capability,
                {
                    "total": 0,
                    "healthy": 0,
                    "providers": [],
                    "healthy_providers": [],
                },
            )
            bucket["total"] += 1
            bucket["providers"].append(name)
            if provider.health.healthy:
                bucket["healthy"] += 1
                bucket["healthy_providers"].append(name)

    return dict(sorted(coverage.items()))


def _health_summary() -> dict[str, int]:
    """Return a compact provider-health summary for operator guardrails."""
    providers_healthy = sum(1 for provider in _providers.values() if provider.health.healthy)
    providers_unhealthy = sum(1 for provider in _providers.values() if not provider.health.healthy)
    return {
        "providers_total": len(_providers),
        "providers_healthy": providers_healthy,
        "providers_unhealthy": providers_unhealthy,
    }


def _client_highlights(client_totals: list[dict[str, Any]]) -> dict[str, dict[str, Any] | None]:
    """Return a small set of client-level highlights for the operator surface."""
    if not client_totals:
        return {
            "top_requests": None,
            "top_tokens": None,
            "top_cost": None,
            "highest_failure_rate": None,
            "slowest_client": None,
        }

    rows = list(client_totals)
    failure_rows = [row for row in rows if (row.get("failures") or 0) > 0]

    return {
        "top_requests": max(rows, key=lambda row: (row.get("requests") or 0, row.get("total_tokens") or 0)),
        "top_tokens": max(
            rows,
            key=lambda row: (row.get("total_tokens") or 0, row.get("requests") or 0),
        ),
        "top_cost": max(rows, key=lambda row: (row.get("cost_usd") or 0, row.get("requests") or 0)),
        "highest_failure_rate": (
            max(
                failure_rows,
                key=lambda row: (
                    row.get("success_pct") is not None,
                    -(row.get("success_pct") or 0),
                    row.get("failures") or 0,
                    row.get("requests") or 0,
                ),
            )
            if failure_rows
            else None
        ),
        "slowest_client": max(
            rows,
            key=lambda row: (row.get("avg_latency_ms") or 0, row.get("requests") or 0),
        ),
    }


def _rollout_provider_summary(provider_scope: dict[str, Any] | None) -> dict[str, Any]:
    """Return provider-health totals for the configured rollout scope."""
    scope = dict(provider_scope or {})
    allow = set(scope.get("allow_providers") or [])
    deny = set(scope.get("deny_providers") or [])

    rows = []
    for name, provider in _providers.items():
        if allow and name not in allow:
            continue
        if name in deny:
            continue
        rows.append((name, provider))

    return {
        "providers": [name for name, _ in rows],
        "providers_total": len(rows),
        "providers_healthy": sum(1 for _, provider in rows if provider.health.healthy),
        "providers_unhealthy": sum(1 for _, provider in rows if not provider.health.healthy),
    }


def _estimate_request_dimensions(body: dict[str, Any]) -> dict[str, int | str]:
    """Return lightweight request-dimension estimates for debugging and routing preview."""
    messages = body.get("messages", [])
    system_parts = []
    full_parts = []
    for msg in messages:
        content = msg.get("content") or ""
        if isinstance(content, list):
            content = " ".join(part.get("text") or "" for part in content if isinstance(part, dict))
        if msg.get("role") == "system":
            system_parts.append(content)
        full_parts.append(content)

    full_text = "\n".join(full_parts)
    system_text = "\n".join(system_parts)
    estimated_input_tokens = max(1, len(full_text) // 4) if full_text else 0
    stable_prefix_tokens = max(1, len(system_text) // 4) if system_text else 0
    requested_output_tokens = body.get("max_tokens") if isinstance(body.get("max_tokens"), int) else 0
    return {
        "estimated_input_tokens": estimated_input_tokens,
        "stable_prefix_tokens": stable_prefix_tokens,
        "requested_output_tokens": requested_output_tokens,
        "estimated_total_tokens": estimated_input_tokens + requested_output_tokens,
        "cache_preference": str(_collect_request_cache_preference(body) or ""),
    }


def _estimate_image_request_dimensions(body: dict[str, Any], *, capability: str) -> dict[str, Any]:
    """Return lightweight image-request details for debugging and routing preview."""
    return {
        "prompt_chars": len(str(body.get("prompt") or "")),
        "requested_size": body.get("size") or "",
        "requested_outputs": body.get("n") if isinstance(body.get("n"), int) else 1,
        "image_policy": _collect_request_image_policy(body),
        "capability": capability,
    }


def _collect_request_cache_preference(body: dict[str, Any]) -> str:
    """Return one request-level cache preference."""
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    if isinstance(metadata.get("cache_preference"), str):
        return metadata["cache_preference"].strip().lower()
    return ""


def _collect_request_image_policy(body: dict[str, Any]) -> str:
    """Return one optional image-policy hint from request data."""
    if isinstance(body.get("image_policy"), str) and body["image_policy"].strip():
        return body["image_policy"].strip().lower()
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    if isinstance(metadata.get("image_policy"), str) and metadata["image_policy"].strip():
        return metadata["image_policy"].strip().lower()
    return ""


def _merge_routing_context_headers(headers: dict[str, str], body: dict[str, Any]) -> dict[str, str]:
    """Return routing headers plus request-body dimension hints."""
    merged = dict(headers)
    cache_preference = _collect_request_cache_preference(body)
    if cache_preference and "x-faigate-cache" not in merged:
        merged["x-faigate-cache"] = cache_preference
    image_policy = _collect_request_image_policy(body)
    if image_policy and "x-faigate-image-policy" not in merged:
        merged["x-faigate-image-policy"] = image_policy
    return merged


async def _apply_request_hooks(body: dict[str, Any], headers: dict[str, str]) -> tuple[dict[str, Any], AppliedHooks]:
    """Apply configured request hooks before route resolution."""
    model_requested = str(body.get("model", "auto"))
    applied = await apply_request_hooks(
        _config.request_hooks,
        RequestHookContext(
            body=dict(body),
            headers=headers,
            model_requested=model_requested,
        ),
    )
    return applied.body, applied


async def _resolve_route_preview(
    body: dict[str, Any], headers: dict[str, str]
) -> tuple[
    RoutingDecision,
    str,
    str,
    list[str],
    str,
    str | None,
    str | None,
    AppliedHooks,
    dict[str, Any],
]:
    """Resolve one request into a routing decision without calling a provider."""
    body, hook_state = await _apply_request_hooks(body, headers)
    messages = body.get("messages", [])
    model_requested = str(body.get("model", "auto"))
    tools = body.get("tools")
    max_tokens = body.get("max_tokens") if isinstance(body.get("max_tokens"), int) else None

    client_profile, profile_hints = _resolve_client_profile(
        _config,
        headers,
        profile_override=hook_state.profile_override,
    )
    client_tag = _resolve_client_tag(headers, client_profile)

    (
        effective_model_requested,
        direct_provider_name,
        resolved_mode,
        resolved_shortcut,
        mode_hints,
    ) = _resolve_requested_model(
        _config,
        model_requested,
        profile_hints=profile_hints,
    )
    merged_hints = _merge_select_hints(profile_hints, mode_hints)
    if resolved_mode:
        body = {**body, "model": "auto"}
    elif resolved_shortcut and direct_provider_name:
        body = {**body, "model": direct_provider_name}

    if direct_provider_name:
        decision = _decorate_direct_decision(
            RoutingDecision(
                provider_name=direct_provider_name,
                layer="direct",
                rule_name="explicit-shortcut" if resolved_shortcut else "explicit-model",
                confidence=1.0,
                reason=(
                    f"Model shortcut '{resolved_shortcut}' resolved to provider: {direct_provider_name}"
                    if resolved_shortcut
                    else f"Directly requested provider: {direct_provider_name}"
                ),
            )
        )
    else:
        health_map = {name: p.health.to_dict() for name, p in _providers.items()}
        decision = await _router.route(
            messages,
            model_requested=effective_model_requested,
            has_tools=bool(tools),
            requested_max_tokens=max_tokens,
            client_profile=client_profile,
            profile_hints=merged_hints,
            hook_hints=hook_state.routing_hints,
            applied_hooks=hook_state.applied_hooks,
            headers=_merge_routing_context_headers(headers, body),
            provider_health=health_map,
            provider_runtime_state=_provider_runtime_state_snapshot(),
        )

    return (
        decision,
        client_profile,
        client_tag,
        _build_attempt_order(decision.provider_name),
        model_requested,
        resolved_mode,
        resolved_shortcut,
        hook_state,
        body,
    )


def _completion_extra_body(body: dict[str, Any]) -> dict[str, Any] | None:
    """Return a narrow passthrough set for upstream completion calls."""

    passthrough: dict[str, Any] = {}
    for key in ("metadata", "response_format", "tool_choice", "user", "stop"):
        value = body.get(key)
        if value in (None, "", [], {}):
            continue
        passthrough[key] = value
    return passthrough or None


async def _execute_chat_completion_body(
    body: dict[str, Any],
    headers: dict[str, str],
) -> _ChatExecutionSuccess | _ChatExecutionFailure:
    """Run one normalized chat request through the existing provider path."""

    (
        decision,
        client_profile,
        client_tag,
        attempt_order,
        model_requested,
        resolved_mode,
        resolved_shortcut,
        hook_state,
        effective_body,
    ) = await _resolve_route_preview(body, headers)
    messages = effective_body.get("messages", [])
    stream = effective_body.get("stream", False)
    temperature = effective_body.get("temperature")
    max_tokens = effective_body.get("max_tokens")
    tools = effective_body.get("tools")
    extra_body = _completion_extra_body(effective_body)

    logger.info(
        "Route: %s [%s/%s] %.1fms",
        decision.provider_name,
        decision.layer,
        decision.rule_name,
        decision.elapsed_ms,
    )

    errors: list[dict[str, Any]] = []
    blocked_quota_groups: dict[str, dict[str, str]] = {}

    for provider_name in attempt_order:
        provider = _providers.get(provider_name)
        if not provider:
            continue

        breaker = breaker_registry.get_or_create(provider_name)
        if not breaker.allow_request():
            logger.info(
                "Skipping provider %s — circuit breaker %s (cooldown %.0fs remaining)",
                provider_name,
                breaker.state,
                breaker.cooldown_remaining_s,
            )
            errors.append(
                {
                    "provider": provider_name,
                    "status": 0,
                    "category": "circuit-open",
                    "circuit_state": str(breaker.state),
                    "cooldown_remaining_s": round(breaker.cooldown_remaining_s, 1),
                }
            )
            continue

        if not provider.health.healthy and provider_name != attempt_order[0]:
            continue
        quota_group = _provider_quota_group(provider)
        quota_isolated = bool(getattr(provider, "transport", {}).get("quota_isolated", False))
        blocked_group = blocked_quota_groups.get(quota_group) if quota_group else None
        if blocked_group and not quota_isolated:
            logger.info(
                "Skipping provider %s because shared quota group %s was blocked by %s (%s)",
                provider_name,
                quota_group,
                blocked_group["provider"],
                blocked_group["issue_type"],
            )
            errors.append(
                {
                    "provider": provider_name,
                    "status": 0,
                    "category": "shared-quota-skipped",
                    "shared_quota_group": quota_group,
                    "blocked_by": blocked_group["provider"],
                    "blocked_issue_type": blocked_group["issue_type"],
                }
            )
            continue

        try:
            result = await provider.complete(
                messages,
                stream=stream,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                extra_body=extra_body,
            )
            breaker.record_success()
            _adaptive_state.record_success(
                provider_name,
                latency_ms=(result.get("_faigate") or {}).get("latency_ms", 0) if isinstance(result, dict) else 0.0,
            )

            trace_id: str | None = None
            record_on_finish: Callable[[dict[str, Any] | None, bool, str], None] | None = None
            if _config.metrics.get("enabled") and not isinstance(result, dict):
                # A streaming completion carries no usage yet and no outcome yet, so the
                # block below cannot run. Defer the row to the end of the stream instead
                # of dropping the request from the metrics entirely.
                _provider_cfg = _config.provider(provider_name)
                _pricing = _provider_cfg.get("pricing", {}) if _provider_cfg else {}
                _fields = dict(
                    provider=provider_name,
                    model=provider.model,
                    layer=decision.layer,
                    rule_name=decision.rule_name,
                    requested_model=model_requested,
                    modality="chat",
                    client_profile=client_profile,
                    client_tag=client_tag,
                    decision_reason=decision.reason,
                    confidence=decision.confidence,
                    **_attempt_metric_fields(decision, provider_name, attempt_order=attempt_order),
                    attempt_order=attempt_order,
                    route_summary=_build_route_summary(decision),
                )
                trace_id = str(uuid.uuid4())

                def record_on_finish(
                    usage: dict[str, Any] | None,
                    ok: bool,
                    error: str,
                    _fields: dict[str, Any] = _fields,
                    _pricing: dict[str, Any] = _pricing,
                ) -> None:
                    # No usage on the wire means unknown, not zero. Writing 0 would make
                    # a missing measurement look like a measured one.
                    if usage is None:
                        _metrics.log_request(success=ok, error=error, **_fields)
                        return
                    pt = usage.get("prompt_tokens", 0)
                    ct = usage.get("completion_tokens", 0)
                    _metrics.log_request(
                        prompt_tokens=pt,
                        completion_tokens=ct,
                        cost_usd=calc_cost(pt, ct, _pricing),
                        success=ok,
                        error=error,
                        **_fields,
                    )

            if _config.metrics.get("enabled") and isinstance(result, dict):
                usage = result.get("usage", {})
                cg = result.get("_faigate", {})
                pt = usage.get("prompt_tokens", 0)
                ct = usage.get("completion_tokens", 0)
                ch = cg.get("cache_hit_tokens", 0)
                cm = cg.get("cache_miss_tokens", 0)
                provider_cfg = _config.provider(provider_name)
                pricing = provider_cfg.get("pricing", {}) if provider_cfg else {}
                cost = calc_cost(pt, ct, pricing, cache_hit=ch, cache_miss=cm)
                row_id = _metrics.log_request(
                    provider=provider_name,
                    model=provider.model,
                    layer=decision.layer,
                    rule_name=decision.rule_name,
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    cache_hit=ch,
                    cache_miss=cm,
                    cost_usd=cost,
                    latency_ms=cg.get("latency_ms", 0),
                    requested_model=model_requested,
                    modality="chat",
                    client_profile=client_profile,
                    client_tag=client_tag,
                    decision_reason=decision.reason,
                    confidence=decision.confidence,
                    **_attempt_metric_fields(
                        decision,
                        provider_name,
                        attempt_order=attempt_order,
                    ),
                    attempt_order=attempt_order,
                    route_summary=_build_route_summary(decision),
                )
                trace_id = str(row_id) if row_id is not None else str(uuid.uuid4())

            return _ChatExecutionSuccess(
                result=result,
                provider_name=provider_name,
                client_profile=client_profile,
                client_tag=client_tag,
                decision=decision,
                model_requested=model_requested,
                resolved_mode=resolved_mode,
                resolved_shortcut=resolved_shortcut,
                hook_state=hook_state,
                trace_id=trace_id,
                stream=bool(stream),
                record_on_finish=record_on_finish,
            )
        except ProviderError as e:
            _adaptive_state.record_failure(provider_name, error=e.detail[:500], status=e.status)
            breaker.record_failure(error=e.detail[:500])
            classify_issue = getattr(provider, "classify_runtime_issue", None)
            if callable(classify_issue):
                issue_type = classify_issue(status=e.status, detail=e.detail)
            else:
                issue_type = classify_runtime_issue(status=e.status, detail=e.detail)
            errors.append(
                _serialize_provider_attempt_error(
                    provider_name,
                    e,
                    category_override=issue_type,
                    extra={"shared_quota_group": quota_group} if quota_group else None,
                )
            )
            if quota_group and not quota_isolated and issue_type in {"quota-exhausted", "rate-limited", "auth-invalid"}:
                blocked_quota_groups[quota_group] = {
                    "provider": provider_name,
                    "issue_type": issue_type,
                }
            logger.warning("Provider %s failed: %s, trying next...", provider_name, e.detail[:200])
            if _config.metrics.get("enabled"):
                _metrics.log_request(
                    provider=provider_name,
                    model=provider.model,
                    layer=decision.layer,
                    rule_name=decision.rule_name,
                    success=False,
                    error=e.detail[:500],
                    requested_model=model_requested,
                    modality="chat",
                    client_profile=client_profile,
                    client_tag=client_tag,
                    decision_reason=decision.reason,
                    confidence=decision.confidence,
                    **_attempt_metric_fields(
                        decision,
                        provider_name,
                        attempt_order=attempt_order,
                    ),
                    attempt_order=attempt_order,
                    route_summary=_build_route_summary(decision),
                )
            continue

    last_error = errors[-1] if errors else {}
    return _ChatExecutionFailure(
        status_code=int(last_error.get("status") or 502),
        body={
            "error": {
                "message": "All providers failed",
                "type": str(last_error.get("category") or "provider_error"),
                "attempts": errors,
            }
        },
    )


def _openai_result_to_canonical_response(result: dict[str, Any]) -> CanonicalChatResponse:
    """Normalize one OpenAI-style completion response into the canonical model."""

    choices = result.get("choices") or []
    first_choice = choices[0] if choices else {}
    message = first_choice.get("message") or {}
    usage = result.get("usage") or {}
    provider_meta = result.get("_faigate") or {}
    return CanonicalChatResponse(
        response_id=str(result.get("id") or ""),
        model=str(result.get("model") or ""),
        provider=str(provider_meta.get("provider") or ""),
        message=CanonicalResponseMessage(
            role=str(message.get("role") or "assistant"),
            content=message.get("content") or "",
            tool_calls=list(message.get("tool_calls") or []),
            stop_reason=str(first_choice.get("finish_reason") or "") or None,
        ),
        stop_reason=str(first_choice.get("finish_reason") or "") or None,
        usage={
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
            "total_tokens": int(usage.get("total_tokens") or 0),
        },
        metadata={"raw_usage": dict(usage)},
        raw=dict(result),
    )


class _AnthropicBridgeExecutor:
    """Route canonical Anthropic requests through the existing chat path."""

    async def execute_canonical_chat(self, request: CanonicalChatRequest) -> CanonicalChatResponse:
        alias_map = _config.anthropic_bridge.get("model_aliases", {})
        requested_model = str(alias_map.get(request.requested_model, request.requested_model))
        effective_request = CanonicalChatRequest(
            client=request.client,
            surface=request.surface,
            requested_model=requested_model,
            system=request.system,
            messages=list(request.messages),
            tools=list(request.tools),
            stream=request.stream,
            metadata=dict(request.metadata),
        )
        body = effective_request.to_openai_body()
        headers = dict(effective_request.metadata.get("bridge_headers") or {})
        execution = await _execute_chat_completion_body(body, headers)
        if isinstance(execution, _ChatExecutionFailure):
            raise AnthropicBridgeError(
                execution.body.get("error", {}).get("message", "Anthropic bridge request failed")
            )
        if execution.stream or not isinstance(execution.result, dict):
            raise AnthropicBridgeError("Anthropic bridge v1 does not support streaming responses")
        return _openai_result_to_canonical_response(execution.result)


def _collect_image_request_fields(body: dict[str, Any]) -> dict[str, Any]:
    """Return a narrow, validated subset of image-generation request fields."""
    fields: dict[str, Any] = {}
    if isinstance(body.get("n"), int) and body["n"] > 0:
        fields["n"] = body["n"]
    for key in ("size", "quality", "response_format", "style", "background", "user"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            fields[key] = value.strip()
    return fields


_MODEL_FIELD_RE = re.compile(r'"model"\s*:\s*"((?:[^"\\]|\\.)*)"')


def _sniff_requested_model(raw: bytes) -> str | None:
    """Best-effort extraction of the requested ``model`` from a raw JSON body.

    Used only on the oversized-body path, where the payload is too large to
    parse but may still be valid JSON. The OpenAI-compatible convention places
    ``model`` near the top, so a tolerant regex match over the decoded prefix is
    enough to recover the id without paying for a full parse of an oversized
    document. Returns ``None`` when no id can be recovered — callers then stay
    on the passthrough / byte-limit path instead of guessing.
    """
    try:
        decoded = raw[:262144].decode("utf-8", errors="ignore")
    except Exception:  # pragma: no cover - defensive
        return None
    match = _MODEL_FIELD_RE.search(decoded)
    if not match:
        return None
    model = str(match.group(1)).strip()
    return model or None


async def _read_json_body(request: Request, *, operation: str) -> dict[str, Any]:
    """Read and size-check one JSON request body."""
    raw = await request.body()
    max_bytes = int((_config.security or {}).get("max_json_body_bytes", 1_048_576))
    if len(raw) > max_bytes:
        exc = PayloadTooLargeError(f"{operation} body exceeded security.max_json_body_bytes ({len(raw)} > {max_bytes})")
        exc.model_id = _sniff_requested_model(raw)
        raise exc
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON body") from exc
    if not isinstance(parsed, dict):
        raise ValueError("JSON body must be an object")
    return parsed


def _parse_optional_positive_int(value: Any, *, field_name: str) -> int | None:
    """Return one optional positive integer field from request data."""
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Field '{field_name}' must be a positive integer") from exc
    if parsed <= 0:
        raise ValueError(f"Field '{field_name}' must be a positive integer")
    return parsed


def _parse_image_size_max_side(value: str) -> int:
    """Return the larger dimension from a WxH image size string."""
    parts = value.lower().split("x", 1)
    if len(parts) != 2:
        return 0
    try:
        width = int(parts[0])
        height = int(parts[1])
    except ValueError:
        return 0
    return max(width, height)


def _normalize_image_size(value: Any, *, field_name: str = "size") -> str | None:
    """Return one normalized WxH image size string."""
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Field '{field_name}' must be a non-empty string")
    cleaned = value.strip().lower()
    max_side = _parse_image_size_max_side(cleaned)
    if max_side <= 0:
        raise ValueError(f"Field '{field_name}' must use the form <width>x<height>")
    return cleaned


def _normalize_image_request_body(body: dict[str, Any], *, capability: str) -> dict[str, Any]:
    """Validate and normalize one JSON image request body."""
    if not isinstance(body, dict):
        raise ValueError("Image request body must be a JSON object")

    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Image request requires a non-empty 'prompt' string")

    model = body.get("model")
    if model is None:
        model = "auto"
    elif not isinstance(model, str) or not model.strip():
        raise ValueError("Field 'model' must be a non-empty string when provided")

    normalized: dict[str, Any] = {
        "prompt": prompt.strip(),
        "model": model.strip(),
    }

    n = _parse_optional_positive_int(body.get("n"), field_name="n")
    if n is not None:
        normalized["n"] = n

    size = _normalize_image_size(body.get("size"))
    if size is not None:
        normalized["size"] = size

    for key in ("response_format", "user"):
        value = body.get(key)
        if value in (None, ""):
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Field '{key}' must be a non-empty string when provided")
        normalized[key] = value.strip()

    if capability == "image_generation":
        for key in ("quality", "style", "background"):
            value = body.get(key)
            if value in (None, ""):
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Field '{key}' must be a non-empty string when provided")
            normalized[key] = value.strip()

    metadata = body.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise ValueError("Field 'metadata' must be an object when provided")
        normalized["metadata"] = dict(metadata)

    image_policy = body.get("image_policy")
    if image_policy in (None, "") and isinstance(normalized.get("metadata"), dict):
        image_policy = normalized["metadata"].get("image_policy")
    if image_policy not in (None, ""):
        if not isinstance(image_policy, str) or not image_policy.strip():
            raise ValueError("Field 'image_policy' must be a non-empty string when provided")
        cleaned_policy = image_policy.strip().lower()
        normalized["image_policy"] = cleaned_policy
        normalized.setdefault("metadata", {})["image_policy"] = cleaned_policy

    return normalized


def _extract_image_edit_request_fields(form_data: dict[str, Any]) -> dict[str, Any]:
    """Return the validated scalar fields for one image-edit request."""
    return _normalize_image_request_body(form_data, capability="image_editing")


async def _read_uploaded_file(value: Any, *, field_name: str, required: bool, max_bytes: int) -> dict[str, Any] | None:
    """Read one uploaded file into a normalized payload."""
    if value is None:
        if required:
            raise ValueError(f"Image editing requires file field '{field_name}'")
        return None

    if not isinstance(value, UploadFile):
        raise ValueError(f"Field '{field_name}' must be an uploaded file")

    content = await value.read()
    if not content:
        raise ValueError(f"Uploaded file '{field_name}' must not be empty")
    if len(content) > max_bytes:
        raise PayloadTooLargeError(f"Uploaded file '{field_name}' exceeded security.max_upload_bytes")

    return {
        "filename": value.filename or field_name,
        "content": content,
        "content_type": value.content_type or "application/octet-stream",
    }


async def _resolve_image_route_preview(
    body: dict[str, Any], headers: dict[str, str], *, capability: str = "image_generation"
) -> tuple[
    RoutingDecision,
    str,
    str,
    list[str],
    str,
    str | None,
    str | None,
    AppliedHooks,
    dict[str, Any],
]:
    """Resolve one image-generation request without calling a provider."""
    body, hook_state = await _apply_request_hooks(body, headers)
    body = _normalize_image_request_body(body, capability=capability)
    headers = _merge_routing_context_headers(headers, body)
    prompt = body["prompt"]

    model_requested = str(body.get("model", "auto"))
    client_profile, profile_hints = _resolve_client_profile(
        _config,
        headers,
        profile_override=hook_state.profile_override,
    )
    client_tag = _resolve_client_tag(headers, client_profile)

    # Budget enforcement for image endpoints
    limit_day = profile_hints.get("cost_limit_usd_day")
    limit_month = profile_hints.get("cost_limit_usd_month")
    if (limit_day or limit_month) and _metrics:
        now = time.time()
        if limit_day:
            spent_day = _metrics.get_client_cost_since(client_profile, now - 86400)
            if spent_day >= limit_day:
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "type": "budget_exceeded",
                            "message": f"Client profile '{client_profile}' has reached its daily budget limit "
                            f"(${spent_day:.4f} / ${limit_day:.4f} USD).",
                            "code": "daily_budget_exceeded",
                        }
                    },
                )
        if limit_month:
            spent_month = _metrics.get_client_cost_since(client_profile, now - 30 * 86400)
            if spent_month >= limit_month:
                return JSONResponse(
                    status_code=429,
                    content={
                        "error": {
                            "type": "budget_exceeded",
                            "message": f"Client profile '{client_profile}' has reached its monthly budget limit "
                            f"(${spent_month:.4f} / ${limit_month:.4f} USD).",
                            "code": "monthly_budget_exceeded",
                        }
                    },
                )

    (
        effective_model_requested,
        direct_provider_name,
        resolved_mode,
        resolved_shortcut,
        mode_hints,
    ) = _resolve_requested_model(
        _config,
        model_requested,
        profile_hints=profile_hints,
    )
    merged_hints = _merge_select_hints(profile_hints, mode_hints)
    if resolved_mode:
        body = {**body, "model": "auto"}
    elif resolved_shortcut and direct_provider_name:
        body = {**body, "model": direct_provider_name}

    if direct_provider_name:
        provider = _providers.get(direct_provider_name)
        if not provider:
            raise ValueError(f"Unknown image provider '{direct_provider_name}'")
        if not provider.capabilities.get(capability):
            raise ValueError(f"Provider '{direct_provider_name}' does not support {capability}")
        decision = _decorate_direct_decision(
            RoutingDecision(
                provider_name=direct_provider_name,
                layer="direct",
                rule_name=f"explicit-{capability}-model",
                confidence=1.0,
                reason=(
                    f"Model shortcut '{resolved_shortcut}' resolved to image provider: {direct_provider_name}"
                    if resolved_shortcut
                    else f"Directly requested image provider: {direct_provider_name}"
                ),
                details={"required_capability": capability},
            )
        )
    else:
        decision = _router.route_capability_request(
            capability=capability,
            request_text=prompt,
            requested_outputs=body.get("n") if isinstance(body.get("n"), int) else 1,
            requested_size=str(body.get("size") or ""),
            model_requested=effective_model_requested,
            client_profile=client_profile,
            profile_hints=merged_hints,
            hook_hints=hook_state.routing_hints,
            applied_hooks=hook_state.applied_hooks,
            headers=headers,
            provider_health={name: p.health.to_dict() for name, p in _providers.items()},
            provider_runtime_state=_provider_runtime_state_snapshot(),
        )
        if not decision:
            raise ValueError(f"No provider with capability '{capability}' is available")

    return (
        decision,
        client_profile,
        client_tag,
        _build_attempt_order(
            decision.provider_name,
            required_capabilities=[capability],
        ),
        model_requested,
        resolved_mode,
        resolved_shortcut,
        hook_state,
        body,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown lifecycle."""
    global _config, _providers, _router, _metrics, _update_checker, _adaptive_state
    global _provider_catalog_store, _provider_catalog_refresh_task, _metadata_catalog_sync_task
    global _quota_poll_task

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    install_secret_redaction()

    _config = load_config()
    _router = Router(_config)
    logger.info("Loaded config with %d providers", len(_config.providers))

    # Addressability is a property of the whole routing contract, not of a
    # provider: whether a request can reach a configured key by its name is
    # decided by the layers (static rules, policy modes, the named-provider
    # layer), not by the provider's own key or endpoint. Derive it once here
    # from that contract and hand each backend the answer, so readiness reports
    # 'not-addressable' for the keys no layer can route to instead of calling
    # them ready because their key resolved.
    # Each layer reports how many configured providers it reaches, so the
    # coverage gate below can fail on a layer that measured nothing instead of
    # trusting the layer list it was handed.
    _rule_targets = static_rule_targets(_config.static_rules) & set(_config.providers)
    _mode_targets = _mode_eligible_provider_names(providers=_config.providers) & set(_config.providers)
    _name_targets = providers_routed_to_themselves(_router, _config.providers) & set(_config.providers)
    _addressability_layer_coverage = {
        "static-rules": _rule_targets,
        "policy-modes": _mode_targets,
        "named-provider": _name_targets,
    }
    # Addressability is only trusted once every routing layer has been measured.
    # When coverage doesn't hold, no addressability claim is made — providers
    # keep their historical ready state — so a false 'not-addressable' signal
    # never reaches /health.  See :func:`faigate.reachability.addressability_coverage_holds`.
    if addressability_coverage_holds(
        provider_names=_config.providers,
        layer_coverage=_addressability_layer_coverage,
    ):
        _addressable_names = addressable_provider_names(
            provider_names=_config.providers,
            static_rules=_config.static_rules,
            mode_providers=_mode_targets,
            named_provider_names=_name_targets,
        )
    else:
        logger.error(
            "Addressability coverage is incomplete: routing layer(s) %s address no configured provider. "
            "'not-addressable' readiness is not trustworthy until every layer is measured.",
            ", ".join(uncovered_addressability_layers(layer_coverage=_addressability_layer_coverage)),
        )
        _addressable_names = None
    for name, pcfg in _config.providers.items():
        if _provider_requires_static_api_key(name, pcfg) and not pcfg.get("api_key"):
            logger.warning("Provider %s has no API key, skipping", name)
            continue
        _providers[name] = create_provider_backend(name, pcfg, addressable_names=_addressable_names)
        logger.info("  ✓ %s → %s (%s)", name, pcfg["model"], pcfg.get("tier", "default"))

    # Merge virtual providers registered by community hooks
    for vp_name, vp_cfg in get_virtual_providers().items():
        if vp_name in _providers:
            logger.info("  skip virtual:%s — overridden by config-defined provider", vp_name)
            continue
        try:
            _providers[vp_name] = create_provider_backend(vp_name, vp_cfg)
            logger.info(
                "  ✓ virtual:%s → %s (%s) [community hook]",
                vp_name,
                vp_cfg.get("model", "?"),
                vp_cfg.get("tier", "mid"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to register virtual provider %s: %s", vp_name, exc)

    # Surface the negative signal here so an operator can act on it without
    # reading /health closely. Only logged when addressability was actually
    # derived — None means the gate above fired and the measurement cannot
    # be trusted.
    if _addressable_names is not None:
        _not_addressable = sorted(
            name
            for name in _providers
            if _provider_request_readiness(_providers[name]).get("status") == "not-addressable"
        )
        if _not_addressable:
            logger.warning(
                "%d provider(s) are configured but no routing layer targets their name: %s",
                len(_not_addressable),
                ", ".join(_not_addressable),
            )
    _adaptive_state = AdaptiveRouteState()
    await _refresh_local_worker_probes(force=True)
    _update_checker = UpdateChecker(
        current_version=__version__,
        enabled=bool(_config.update_check.get("enabled", True)),
        repository=str(_config.update_check.get("repository", "fusionAIze/faigate")),
        api_base=str(_config.update_check.get("api_base", "https://api.github.com")),
        check_interval_seconds=int(_config.update_check.get("check_interval_seconds", 21600)),
        timeout_seconds=float(_config.update_check.get("timeout_seconds", 5.0)),
        release_channel=str(_config.update_check.get("release_channel", "stable")),
        auto_update=_config.auto_update,
    )

    # Metrics
    _metrics = MetricsStore(db_path=_config.metrics["db_path"])
    if _config.metrics.get("enabled"):
        _metrics.init()

    # Circuit breakers — persist state in the same SQLite database
    breaker_registry.configure_persistence(_config.metrics["db_path"])

    try:
        _provider_catalog_store = ProviderCatalogStore(_config.metrics["db_path"])
        _provider_catalog_store.init()
        source_refresh_cfg = _config.provider_source_refresh
        if source_refresh_cfg.get("enabled") and source_refresh_cfg.get("on_startup"):
            await _refresh_provider_source_catalog(force=True)
        if source_refresh_cfg.get("enabled") and int(source_refresh_cfg.get("interval_seconds") or 0) > 0:
            _provider_catalog_refresh_task = asyncio.create_task(
                _provider_source_refresh_loop(),
                name="faigate-provider-source-refresh",
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Provider source catalog startup refresh skipped: %s", exc)

    try:
        metadata_cfg = _config.metadata
        refresh_hours = float(metadata_cfg.get("refresh_interval_hours") or 0.0)
        if metadata_cfg.get("enabled", True) and refresh_hours > 0:
            if metadata_cfg.get("on_startup"):
                try:
                    await _refresh_metadata_catalog(force=True)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Metadata catalog startup refresh failed: %s", exc)
            _metadata_catalog_sync_task = asyncio.create_task(
                _metadata_catalog_sync_loop(),
                name="faigate-metadata-catalog-sync",
            )
            logger.info("Metadata catalog sync started (interval=%.2fh)", refresh_hours)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Metadata catalog sync startup skipped: %s", exc)

    # Quota balance poller (Phase 2: DeepSeek + Kilo). Disabled by default —
    # only activates when config.quota_poll.enabled is true AND at least one
    # api_poll package is present in the external catalog. Missing API keys
    # degrade individual packages, never the whole loop.
    try:
        quota_poll_cfg = _config.quota_poll
        if quota_poll_cfg.get("enabled"):
            from .quota_poller import quota_poll_loop, run_poll_once

            if quota_poll_cfg.get("on_startup"):
                try:
                    await run_poll_once(providers_cfg=_config.providers)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Quota poll startup warmup failed: %s", exc)
            interval = int(quota_poll_cfg.get("interval_seconds") or 3600)
            fast = int(quota_poll_cfg.get("fast_lane_interval_seconds") or 900)
            _quota_poll_task = asyncio.create_task(
                quota_poll_loop(
                    providers_cfg=_config.providers,
                    interval_seconds=interval,
                    fast_lane_interval_seconds=fast,
                ),
                name="faigate-quota-poll",
            )
            logger.info("Quota poller started (interval=%ds, fast_lane=%ds)", interval, fast)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Quota poller startup skipped: %s", exc)

    community_hooks = get_community_hooks_loaded()
    if community_hooks:
        logger.info("Community hooks loaded: %s", ", ".join(community_hooks))

    logger.info(
        "fusionAIze Gate ready on %s:%s",
        _config.server.get("host", "127.0.0.1"),
        _config.server.get("port", 8090),
    )

    yield

    # Shutdown
    for p in _providers.values():
        await p.close()
    await _update_checker.close()
    _metrics.close()
    if _provider_catalog_refresh_task is not None:
        _provider_catalog_refresh_task.cancel()
        with suppress(asyncio.CancelledError):
            await _provider_catalog_refresh_task
        _provider_catalog_refresh_task = None
    if _metadata_catalog_sync_task is not None:
        _metadata_catalog_sync_task.cancel()
        with suppress(asyncio.CancelledError):
            await _metadata_catalog_sync_task
        _metadata_catalog_sync_task = None
    if _quota_poll_task is not None:
        _quota_poll_task.cancel()
        with suppress(asyncio.CancelledError):
            await _quota_poll_task
        _quota_poll_task = None
    if _provider_catalog_store is not None:
        _provider_catalog_store.close()
        _provider_catalog_store = None
    logger.info("fusionAIze Gate shut down")


app = FastAPI(
    title="fusionAIze Gate",
    version=__version__,
    description="Local OpenAI-compatible routing gateway for OpenClaw and other clients.",
    lifespan=lifespan,
)


@app.middleware("http")
async def apply_security_headers(request: Request, call_next):
    """Attach conservative security headers to API and dashboard responses."""
    response = await call_next(request)
    security = _config.security if "_config" in globals() else {}
    if not security.get("response_headers", True):
        return response

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")
    response.headers.setdefault("Cache-Control", str(security.get("cache_control", "no-store")))
    if request.url.path == "/dashboard":
        response.headers.setdefault(
            "Content-Security-Policy",
            _dashboard_csp(),
        )
    return response


# ── Health / Info endpoints ────────────────────────────────────


@app.get("/health")
async def health():
    await _refresh_local_worker_probes()
    readiness = _request_readiness_summary()
    providers = {
        name: {
            **p.health.to_dict(),
            "contract": p.contract,
            "backend": p.backend_type,
            "tier": p.tier,
            "capabilities": p.capabilities,
            "context_window": p.context_window,
            "context_window_evidence": _context_window_evidence(p),
            "limits": p.limits,
            "cache": p.cache,
            "image": getattr(p, "image", {}),
            "lane": getattr(p, "lane", {}),
            "transport": _provider_transport_snapshot(p),
            "request_readiness": _provider_request_readiness(p),
            "route_runtime_state": _provider_runtime_state_snapshot().get(name, {}),
        }
        for name, p in _providers.items()
    }
    return {
        "status": "ok",
        "service_status": "ok",
        "runtime_status": "ok",
        "version": faigate.__version__,
        "summary": {
            **_health_summary(),
            "providers_request_ready": readiness["providers_ready"],
            "providers_request_not_ready": readiness["providers_not_ready"],
        },
        "request_readiness": readiness,
        "coverage": _build_capability_coverage(),
        "providers": providers,
        "community_hooks": get_community_hooks_loaded(),
    }


@app.get("/livez")
async def liveness():
    """Lightweight liveness check — answers without external work.

    Criterion 1 (F13-A): never triggers provider probes or background
    tasks.  Only confirms the process is alive and the ASGI loop
    responds.
    """
    return {"status": "ok"}


@app.get("/readyz")
async def readiness():
    """Readiness check — 503 when a required provider is not reachable.

    Criterion 2 (F13-A): only checks providers listed in
    ``health.required_providers``.  An optional provider's failure does
    NOT affect readiness; a required provider's failure returns 503.

    Criterion 5 (F13-A): this is NOT the path that a full health-check
    queries — the detailed diagnosis stays on /health.
    """
    required = _config.health.get("required_providers", [])
    if not required:
        # No required providers configured → trivially ready
        return {"status": "ok", "ready": True}

    unreachable: list[str] = []
    for name in required:
        provider = _providers.get(name)
        if provider is None:
            unreachable.append(name)
            continue
        state = _provider_request_readiness(provider)
        if not state.get("ready", False):
            unreachable.append(name)

    if unreachable:
        return JSONResponse(
            {
                "status": "service_unavailable",
                "ready": False,
                "unreachable_required": sorted(unreachable),
            },
            status_code=503,
        )

    return {"status": "ok", "ready": True}


@app.get("/api/providers")
async def provider_inventory(
    capability: str | None = None,
    healthy: bool | None = None,
):
    """Return the loaded provider inventory with optional capability/health filters."""
    await _refresh_local_worker_probes()
    rows = _build_provider_inventory(capability=capability, healthy=healthy)
    return {
        "providers": rows,
        "request_readiness": _request_readiness_summary(),
        "coverage": _build_capability_coverage(),
    }


@app.get("/api/provider-catalog")
async def provider_catalog():
    """Return curated provider-catalog drift and freshness alerts."""
    report = build_provider_catalog_report(_config)
    source_catalog: dict[str, Any] = {
        "tracked_sources": 0,
        "error_sources": 0,
        "due_sources": 0,
        "recent_changes": 0,
        "items": [],
        "recent_events": [],
        "alerts": [],
        "priority_next": {},
    }
    if _provider_catalog_store is not None:
        await asyncio.to_thread(
            record_availability_from_config,
            _provider_catalog_store,
            config_path=_provider_catalog_config_path(),
            health_payload={"providers": {item["name"]: item for item in _build_provider_inventory()}},
        )
        source_catalog = build_catalog_summary(
            _provider_catalog_store,
            provider_ids=list(_config.provider_source_refresh.get("providers") or []),
        )
        source_catalog["metadata_sync"] = CatalogResolver().status().get("tiers", {})
        source_catalog["alerts"] = build_catalog_alerts(source_catalog)
        source_catalog["alert_summary"] = build_catalog_alert_summary(list(source_catalog.get("alerts") or []))
    return {
        **report,
        "source_catalog": source_catalog,
        "source_alerts": list(source_catalog.get("alerts") or []),
        "source_alert_summary": dict(source_catalog.get("alert_summary") or {}),
    }


@app.post("/api/provider-catalog/sync")
async def provider_catalog_sync(request: Request):
    """Trigger an immediate metadata catalog sync and report what changed.

    This endpoint is deliberately restricted to loopback-only (127.0.0.1
    and ::1) as the only practical defence against accidental or external
    invocation in the current absence of an authentication layer. The
    gateway has no auth system today (assessment F03), so a non-loopback
    guard was chosen over an API key or bearer token because:

    * No key to configure, rotate, or leak.
    * No token to embed in monitoring or automation tooling.
    * Loopback-only is the strongest available isolation for an endpoint
      whose purpose is to trigger outbound HTTP traffic: it can only be
      reached from the host the gateway runs on, and an operator who has
      shell access to that host is already trusted with the gateway
      process.

    The cost is that monitoring agents, health checks, or automation that
    live on other hosts cannot reach this endpoint directly — they must
    invoke it via a local sidecar or ``localhost`` proxy.

    Returns 200 with the sync result or 403 if called from a non-loopback
    address.
    """
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1"):
        logger.warning("catalog sync rejected: non-loopback client %s", client_host)
        return JSONResponse(
            {"error": "sync endpoint is restricted to loopback"},
            status_code=403,
        )
    result = await _refresh_metadata_catalog(force=True)
    return result


@app.get("/api/provider-discovery")
async def provider_discovery(
    link_source: str | None = None,
    disclosed_only: bool = False,
    offer_track: str | None = None,
):
    """Return compact provider-discovery links with optional filters."""
    return build_provider_discovery_view(
        _config,
        link_source=link_source,
        disclosed_only=disclosed_only,
        offer_track=offer_track,
    )


@app.get("/api/analytics/provider-mix")
async def provider_mix_analytics():
    """Analyze provider mix for cost savings opportunities."""
    from .lane_registry import get_canonical_model_catalog, get_provider_lane_binding
    from .provider_catalog import _get_pricing_for_provider_and_model
    # Health check uses global _providers

    canonical_catalog = get_canonical_model_catalog()
    analytics = []

    for canonical_model, model_info in canonical_catalog.items():
        providers_for_model = []

        # Find all providers that serve this canonical model
        for provider_name, provider_config in _config.providers.items():
            lane = dict(provider_config.get("lane") or get_provider_lane_binding(provider_name))
            if lane.get("canonical_model") == canonical_model:
                # Get pricing for this provider
                pricing = _get_pricing_for_provider_and_model(provider_name, canonical_model)
                if not pricing:
                    continue

                # Calculate estimated cost per 1k tokens (input + output)
                input_rate = float(pricing.get("input", 0) or 0)
                output_rate = float(pricing.get("output", 0) or 0)
                cost_per_1k = (input_rate + output_rate) / 1000  # Convert from per 1M to per 1K

                # Check provider health
                health = {}
                if provider_name in _providers:
                    health = _providers[provider_name].health.to_dict()

                providers_for_model.append(
                    {
                        "provider": provider_name,
                        "cost_per_1k_tokens": round(cost_per_1k, 6),
                        "input_rate": input_rate,
                        "output_rate": output_rate,
                        "healthy": health.get("healthy", False),
                        "pricing_source": pricing.get("source_type", "unknown"),
                        "freshness_status": pricing.get("freshness_status", "unknown"),
                        "promotion": pricing.get("promotion"),
                        "discount_percentage": pricing.get("discount_percentage"),
                        "expires_at": pricing.get("expires_at"),
                    }
                )

        if len(providers_for_model) < 2:
            continue  # Need at least 2 providers for comparison

        # Sort by cost
        sorted_providers = sorted(providers_for_model, key=lambda x: x["cost_per_1k_tokens"])
        cheapest = sorted_providers[0]
        most_expensive = sorted_providers[-1]

        # Calculate potential savings
        if most_expensive["cost_per_1k_tokens"] > 0:
            savings_percent = (
                (most_expensive["cost_per_1k_tokens"] - cheapest["cost_per_1k_tokens"])
                / most_expensive["cost_per_1k_tokens"]
                * 100
            )
        else:
            savings_percent = 0

        analytics.append(
            {
                "canonical_model": canonical_model,
                "model_label": model_info.get("label", canonical_model),
                "provider_count": len(providers_for_model),
                "providers": providers_for_model,
                "cheapest_provider": cheapest["provider"],
                "cheapest_cost_per_1k": cheapest["cost_per_1k_tokens"],
                "most_expensive_provider": most_expensive["provider"],
                "most_expensive_cost_per_1k": most_expensive["cost_per_1k_tokens"],
                "potential_savings_percent": round(savings_percent, 1),
                "potential_savings_per_1k": round(
                    most_expensive["cost_per_1k_tokens"] - cheapest["cost_per_1k_tokens"], 6
                ),
                "recommendation": f"Use {cheapest['provider']} instead of {most_expensive['provider']} for {round(savings_percent, 1)}% savings"
                if savings_percent > 5
                else "Cost differences are minimal",
            }
        )

    # Sort by potential savings (descending)
    analytics.sort(key=lambda x: x["potential_savings_percent"], reverse=True)

    return {
        "total_opportunities": len(analytics),
        "total_savings_percent_avg": sum(a["potential_savings_percent"] for a in analytics) / max(1, len(analytics)),
        "analytics": analytics,
    }


def _provider_modalities(capabilities: dict[str, Any]) -> list[str]:
    """Derive interchange modality tokens from a provider's capabilities.

    Modalities are free strings in the ``text``, ``image``, ``audio``,
    ``video`` vocabulary shared with the catalog source adapters. A Vision
    provider (``vision`` capability) advertises the ``image`` input modality
    so that OpenAI-compatible clients such as opencode can offer image input.
    """
    modalities = {"text"}
    if capabilities.get("vision"):
        modalities.add("image")
    if capabilities.get("image_generation") or capabilities.get("image_editing"):
        modalities.add("image")
    return sorted(modalities)


def _static_rule_model_requested_triggers(static_rules: dict[str, Any]) -> list[str]:
    """Return every ``model_requested`` trigger declared by the given static rules.

    A rule may place ``model_requested`` directly in ``match`` or nested inside
    an ``any`` OR-group, so both shapes are walked. Order follows the
    configuration, so a new rule surfaces in the model list automatically.
    """
    triggers: list[str] = []

    def collect(match: Any) -> None:
        if not isinstance(match, dict):
            return
        patterns = match.get("model_requested")
        if isinstance(patterns, str):
            patterns = [patterns]
        if isinstance(patterns, list):
            for pattern in patterns:
                trigger = str(pattern or "").strip()
                if trigger and trigger not in triggers:
                    triggers.append(trigger)
        for sub in match.get("any", []) or []:
            collect(sub)

    for rule in static_rules.get("rules", []) or []:
        if isinstance(rule, dict):
            collect(rule.get("match", {}))
    return triggers


def _catalog_model_identities() -> list[ModelIdentity]:
    """Build model identities from the catalog, with ``registry.ALL`` fallback.

    Thin alias over :func:`faigate.model_identity.catalog_model_identities` so
    the resolver and the router's identity gate share the exact same
    computation. See that function for the source precedence (catalog first,
    ``registry.ALL`` offline fallback) and the deduplication contract.
    """
    return catalog_model_identities()


def _model_identity_resolver() -> ModelIdentityResolver:
    """Return a resolver over the registry-derived model identities."""
    return ModelIdentityResolver(_catalog_model_identities())


def _attach_derived_identity(entry: dict[str, Any], provider_name: str) -> None:
    """Attach a derived ``short_name`` / ``long_form`` to a provider list entry.

    The long form is the canonical trail from the split registry identity
    (``[hop/]vendor/model[:variant]``); the short name is the derived
    ``vendor/model`` form. Both are pure derivations of the identity fields —
    never a kuerzel alias, and never the entry's ``id``, which stays the
    routing key. Providers whose name is not a registry identity keep no
    identity metadata rather than guessing one.
    """
    from . import registry

    identity = registry.provider_identity(provider_name)
    if identity is None:
        return
    vendor, model, long_form = identity
    entry["short_name"] = derive_short_name(vendor, model)
    entry["long_form"] = long_form


def _routable_model_entries(
    config: Config | None = None,
    providers: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return the ordered ``{model_id: entry}`` of everything the gateway routes.

    This is the single source of truth for "what is routable". ``list_models``
    serializes it and model-identity checks query the same registry, so the
    advertised model list and the accepted model identities cannot drift apart.

    A model id is claimed by exactly one source. Sources are consulted in
    precedence order and the first source to claim an id wins:

      1. concrete providers (full upstream metadata),
      2. enabled routing modes,
      3. enabled static-rule ``model_requested`` triggers,
      4. enabled model shortcuts,
      5. the always-available virtual ``auto`` selector.

    Aliases remain routable but are not expanded into separate entries; they are
    advertised on the entry that owns them.
    """
    cfg = config if config is not None else _config
    provider_map = providers if providers is not None else _providers

    entries: dict[str, dict[str, Any]] = {}

    def claim(model_id: str, entry: dict[str, Any]) -> None:
        key = str(model_id).strip().lower()
        if not key or key in entries:
            return
        entry["id"] = model_id
        entries[key] = entry

    for name, provider in provider_map.items():
        entry = {
            "object": "model",
            "owned_by": provider.backend_type,
            "description": f"{provider.model} ({provider.tier})",
            "contract": provider.contract,
            "capabilities": provider.capabilities,
            "modalities": _provider_modalities(provider.capabilities or {}),
            "context_window": provider.context_window,
            "context_window_evidence": _context_window_evidence(provider),
            "limits": provider.limits,
            "cache": provider.cache,
        }
        _attach_derived_identity(entry, name)
        claim(name, entry)

    modes_cfg = cfg.routing_modes
    if modes_cfg.get("enabled"):
        for name, spec in modes_cfg.get("modes", {}).items():
            claim(
                name,
                {
                    "object": "model",
                    "owned_by": "faigate",
                    "description": spec.get("description") or "Virtual routing mode",
                    "mode": True,
                    "aliases": spec.get("aliases", []),
                    "best_for": spec.get("best_for", ""),
                    "savings": spec.get("savings", ""),
                },
            )

    static_cfg = cfg.static_rules
    if static_cfg.get("enabled"):
        # Static ``model_requested`` keys make an id routable by name. The gate
        # decides that through the router's static matcher, so the list consults
        # the same matcher rather than re-deriving a narrower literal-trigger
        # set. Every name in a finite candidate universe — configured provider,
        # routing mode, model shortcut, and literal trigger — is asked "does a
        # static rule key on this id?" so the list and the gate cannot drift.
        router = globals().get("_router")
        if router is not None:
            static_candidates: list[str] = list(_static_rule_model_requested_triggers(static_cfg))
            for name in cfg.providers:
                if name not in static_candidates:
                    static_candidates.append(name)
            for name in modes_cfg.get("modes", {}):
                if name not in static_candidates:
                    static_candidates.append(name)
            for name in cfg.model_shortcuts.get("shortcuts", {}):
                if name not in static_candidates:
                    static_candidates.append(name)
            for candidate in static_candidates:
                rule = router.static_rule_for_model_requested(candidate)
                if rule is None:
                    continue
                route_to = str(rule.get("route_to", "") or "")
                rule_name = str(rule.get("name", "") or "")
                claim(
                    candidate,
                    {
                        "object": "model",
                        "owned_by": "faigate",
                        "description": f"Static route to {route_to}" if route_to else "Static routing alias",
                        "static_rule": rule_name,
                        "route_to": route_to,
                    },
                )
        else:
            # No router installed (config-only callers, some tests): fall back
            # to the literal trigger set with per-rule metadata.
            for rule in static_cfg.get("rules", []) or []:
                if not isinstance(rule, dict):
                    continue
                route_to = str(rule.get("route_to", "") or "")
                rule_name = str(rule.get("name", "") or "")
                for trigger in _static_rule_model_requested_triggers({"rules": [rule]}):
                    claim(
                        trigger,
                        {
                            "object": "model",
                            "owned_by": "faigate",
                            "description": f"Static route to {route_to}" if route_to else "Static routing alias",
                            "static_rule": rule_name,
                            "route_to": route_to,
                        },
                    )

    shortcuts_cfg = cfg.model_shortcuts
    if shortcuts_cfg.get("enabled"):
        for name, spec in shortcuts_cfg.get("shortcuts", {}).items():
            claim(
                name,
                {
                    "object": "model",
                    "owned_by": "faigate",
                    "description": spec.get("description") or f"Shortcut to {spec['target']}",
                    "shortcut": True,
                    "target": spec["target"],
                    "aliases": spec.get("aliases", []),
                },
            )

    # Catalog identities: a model that exists only in the catalog (and has no
    # configured backend) is still addressable, so it must be listed here. The
    # routing gate accepts an id exactly when the shared
    # ``model_identity.catalog_model_identities()`` list resolves it, so listing
    # its long forms from that same list keeps ``/v1/models`` and the gate from
    # drifting. The derived short name and any kuerzel alias ride the entry as
    # ``aliases``, matching how modes and shortcuts advertise their aliases.
    for identity in _catalog_model_identities():
        aliases: list[str] = list(identity.aliases)
        short_name = identity.effective_short_name
        if short_name and short_name.lower() != identity.long_form.lower():
            aliases.append(short_name)
        claim(
            identity.long_form,
            {
                "object": "model",
                "owned_by": "faigate",
                "description": f"Catalog model {identity.vendor}/{identity.model}",
                "catalog": True,
                "long_form": identity.long_form,
                "short_name": short_name,
                "aliases": aliases,
            },
        )

    claim(
        "auto",
        {
            "object": "model",
            "owned_by": "faigate",
            "description": "Auto-routed to optimal provider",
        },
    )

    # ── Binding classification (FAI-251) ─────────────────────────────
    #
    # Every offered name carries a binding class.  A name that cannot be
    # classified as either provider-bound or intent is silently dropped so
    # the gateway never advertises a name whose routing semantics are
    # unclear.
    configured_names = {n.strip().lower() for n in provider_map}
    filtered: dict[str, dict[str, Any]] = {}
    for name_key, entry in entries.items():
        binding, binds_to = classify_entry_binding(
            entry.get("id", name_key),
            entry,
            configured_names,
        )
        if binding == "unknown":
            continue
        entry["binding"] = binding
        if binding == "provider-bound" and binds_to:
            entry["binds_to"] = binds_to
        filtered[name_key] = entry

    return filtered


def _routable_model_ids(
    config: Config | None = None,
    providers: dict[str, Any] | None = None,
    *,
    include_aliases: bool = True,
) -> set[str]:
    """Return every model id the gateway can route.

    ``include_aliases`` adds the alias strings advertised on mode and shortcut
    entries, because resolution accepts them for one-hop indirection even
    though they are not separate entries in the model list.
    """
    cfg = config if config is not None else _config
    provider_map = providers if providers is not None else _providers
    entries = _routable_model_entries(cfg, provider_map)
    model_ids = set(entries)
    if include_aliases:
        for entry in entries.values():
            for alias in entry.get("aliases", []) or []:
                alias_text = str(alias or "").strip().lower()
                if alias_text:
                    model_ids.add(alias_text)
    return model_ids


@app.get("/v1/models")
async def list_models():
    """OpenAI-compatible model listing of every routable model id."""
    return {"object": "list", "data": list(_routable_model_entries().values())}


@app.get("/api/stats")
async def stats(
    provider: str | None = None,
    modality: str | None = None,
    client_profile: str | None = None,
    client_tag: str | None = None,
    layer: str | None = None,
    success: bool | None = None,
    operator_action: str | None = None,
    operator_status: str | None = None,
):
    """Full statistics: totals, per-provider, routing breakdown, time series."""
    filters = {
        "provider": provider,
        "modality": modality,
        "client_profile": client_profile,
        "client_tag": client_tag,
        "layer": layer,
        "success": success,
    }
    operator_filters = {
        "action": operator_action,
        "status": operator_status,
        "client_tag": client_tag,
    }
    client_totals = _metrics.get_client_totals(**filters)
    return {
        "totals": _metrics.get_totals(**filters),
        "providers": _metrics.get_provider_summary(**filters),
        "lane_families": _metrics.get_lane_family_breakdown(**filters),
        "modalities": _metrics.get_modality_breakdown(**filters),
        "routing": _metrics.get_routing_breakdown(**filters),
        "selection_paths": _metrics.get_selection_path_breakdown(**filters),
        "clients": _metrics.get_client_breakdown(**filters),
        "client_totals": client_totals,
        "client_highlights": _client_highlights(client_totals),
        "operator_actions": _metrics.get_operator_breakdown(**operator_filters),
        "hourly": _metrics.get_hourly_series(24),
        "daily": _metrics.get_daily_totals(30),
        "packages_summary": _metadata_catalogs_summary()["packages"],
        "packages_detail": _metadata_packages_detail(),
    }


@app.get("/api/recent")
async def recent(
    limit: int = 50,
    provider: str | None = None,
    modality: str | None = None,
    client_profile: str | None = None,
    client_tag: str | None = None,
    layer: str | None = None,
    success: bool | None = None,
):
    """Recent request log."""
    return {
        "requests": _metrics.get_recent(
            limit,
            provider=provider,
            modality=modality,
            client_profile=client_profile,
            client_tag=client_tag,
            layer=layer,
            success=success,
        )
    }


@app.get("/api/traces")
async def traces(
    limit: int = 50,
    provider: str | None = None,
    modality: str | None = None,
    client_profile: str | None = None,
    client_tag: str | None = None,
    layer: str | None = None,
    success: bool | None = None,
):
    """Recent enriched route traces for debugging and policy tuning."""
    trace_rows = _metrics.get_recent(
        limit,
        provider=provider,
        modality=modality,
        client_profile=client_profile,
        client_tag=client_tag,
        layer=layer,
        success=success,
    )
    return {
        "traces": trace_rows,
        "summary": _trace_summary(trace_rows),
    }


@app.get("/api/update")
async def update_status(request: Request, force: bool = False):
    """Return cached or fresh release update metadata."""
    headers = _collect_routing_headers(request)
    status = await _update_checker.get_status(force=force)
    rollout_summary = _rollout_provider_summary((status.auto_update or {}).get("provider_scope"))
    status.auto_update = apply_auto_update_guardrails(
        status.auto_update or {},
        providers_total=rollout_summary["providers_total"],
        providers_healthy=rollout_summary["providers_healthy"],
        providers_unhealthy=rollout_summary["providers_unhealthy"],
    )
    status.auto_update = apply_maintenance_window_guardrail(status.auto_update or {})
    status.auto_update.setdefault("provider_scope", {})
    status.auto_update["provider_scope"]["matched_providers"] = rollout_summary["providers"]
    status.auto_update["provider_scope"]["summary"] = {
        "providers_total": rollout_summary["providers_total"],
        "providers_healthy": rollout_summary["providers_healthy"],
        "providers_unhealthy": rollout_summary["providers_unhealthy"],
    }
    operator_action, client_tag = _collect_operator_context(headers)
    auto_update = status.auto_update or {}
    _metrics.log_operator_event(
        event_type="update",
        action=operator_action,
        client_tag=client_tag,
        status=status.status,
        update_type=status.update_type,
        target_version=status.latest_version or status.current_version,
        eligible=bool(auto_update.get("eligible", False)),
        recommended_action=status.recommended_action,
        detail=auto_update.get("blocked_reason", ""),
    )
    return status.to_dict()


@app.get("/api/operator-events")
async def operator_events(
    limit: int = 50,
    action: str | None = None,
    status: str | None = None,
    client_tag: str | None = None,
    update_type: str | None = None,
    eligible: bool | None = None,
):
    """Recent operator events such as update checks and apply attempts."""
    return {
        "events": _metrics.get_operator_events(
            limit,
            action=action,
            status=status,
            client_tag=client_tag,
            update_type=update_type,
            eligible=eligible,
        )
    }


def _credential_available(hint: str | None) -> bool:
    """True when ``hint`` names a credential that's actually present.

    Accepts two shapes:
      * env-var name (ALL_CAPS): looked up in ``os.environ``; values that
        contain ``your-`` or ``your_`` are treated as placeholders.
      * OAuth subject: looked up in the local token store's provider list.

    ``None`` / empty hints pass through as "no gating required" → True.
    """
    if not hint:
        return True
    value = str(hint).strip()
    if not value:
        return True
    # env-var heuristic: all-caps + underscores, no hyphens
    if value.replace("_", "").isalnum() and value.isupper():
        raw = os.environ.get(value)
        if not raw:
            return False
        low = raw.lower()
        if "your-" in low or "your_" in low or low.endswith("-key"):
            return False
        return True
    # OAuth subject: consult token store
    try:
        from .oauth.token_store import TokenStore

        providers = TokenStore().list_providers()
        return value in providers
    except Exception:  # noqa: BLE001
        return False


def _filter_packages_by_credentials(
    packages: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    """Return (kept, skipped) after applying ``_requires_credential`` gating.

    Skipped entries carry the brand label so the widget can render
    "Qwen — no OAuth token" instead of "qwen-free-daily". Falls back to the
    provider_group-derived brand when the catalog is pre-v1.3.
    """
    from .quota_tracker import _derive_brand, _slugify_brand  # local import to avoid cycles

    kept: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, str]] = []
    for pkg_id, pkg in packages.items():
        hint = pkg.get("_requires_credential")
        if _credential_available(hint):
            kept[pkg_id] = pkg
        else:
            provider_group = str(pkg.get("provider_group") or "")
            brand = str(pkg.get("brand") or _derive_brand(provider_group))
            brand_slug = str(pkg.get("brand_slug") or _slugify_brand(brand))
            skipped.append(
                {
                    "package_id": pkg_id,
                    "provider_group": provider_group,
                    "brand": brand,
                    "brand_slug": brand_slug,
                    "requires": str(hint or ""),
                }
            )
    return kept, skipped


@app.get("/api/quotas")
async def quotas():
    """Unified view across all quota packages (credits / rolling / daily).

    Returns the QuotaStatus list the dashboard renders as progress bars plus
    the latest header-capture snapshot per provider (diagnostic). Packages
    whose ``_requires_credential`` cannot be resolved (missing env var,
    placeholder value, missing OAuth token) are skipped and reported under
    ``skipped_packages``. Never errors: missing catalog / SQLite path →
    empty lists.
    """
    from pathlib import Path

    from .provider_catalog import get_packages_catalog
    from .quota_headers import all_latest_snapshots
    from .quota_tracker import compute_all_statuses

    sqlite_path = None
    try:
        db_path = _config.metrics.get("db_path") if _config else None
        if db_path:
            sqlite_path = Path(db_path)
    except Exception:  # noqa: BLE001
        sqlite_path = None

    try:
        raw_packages = get_packages_catalog() or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("get_packages_catalog failed: %s", exc)
        raw_packages = {}

    filtered_packages, skipped_packages = _filter_packages_by_credentials(raw_packages)

    try:
        statuses = compute_all_statuses(sqlite_path=sqlite_path, packages_cache=filtered_packages)
    except Exception as exc:  # noqa: BLE001
        logger.warning("compute_all_statuses failed: %s", exc)
        statuses = []

    # Group by alert level for quick operator triage.
    snapshots_raw = all_latest_snapshots()
    snapshots_out: dict[str, dict[str, Any]] = {}
    for pid, snap in snapshots_raw.items():
        snapshots_out[pid] = {
            "dialect": snap.dialect,
            "limit_requests": snap.limit_requests,
            "remaining_requests": snap.remaining_requests,
            "reset_requests_at": (snap.reset_requests_at.isoformat() if snap.reset_requests_at else None),
            "limit_tokens": snap.limit_tokens,
            "remaining_tokens": snap.remaining_tokens,
            "reset_tokens_at": (snap.reset_tokens_at.isoformat() if snap.reset_tokens_at else None),
            "retry_after_seconds": snap.retry_after_seconds,
        }

    statuses_json = [s.to_dict() for s in statuses]
    by_alert: dict[str, int] = {}
    for s in statuses_json:
        key = str(s.get("alert") or "unknown")
        by_alert[key] = by_alert.get(key, 0) + 1

    # "Available to add" — brands that exist in the shared catalog but have
    # no active package on this machine. Filters out brands the operator
    # already uses so the widget's mini-block doesn't nudge them toward
    # something already wired up.
    active_brand_slugs = {str(s.get("brand_slug") or "") for s in statuses_json}
    catalog_suggestions: list[dict[str, str]] = []
    seen_slugs: set[str] = set()
    for pkg_id, pkg in raw_packages.items():
        brand_slug = str(pkg.get("brand_slug") or "")
        if not brand_slug or brand_slug in active_brand_slugs or brand_slug in seen_slugs:
            continue
        tagline = pkg.get("catalog_tagline") or pkg.get("name") or pkg_id
        catalog_suggestions.append(
            {
                "brand": str(pkg.get("brand") or ""),
                "brand_slug": brand_slug,
                "tagline": str(tagline),
            }
        )
        seen_slugs.add(brand_slug)

    return {
        "packages": statuses_json,
        "count": len(statuses_json),
        "by_alert": by_alert,
        "has_use_or_lose": any(s.get("alert") == "use_or_lose" for s in statuses_json),
        "has_exhausted": any(s.get("alert") == "exhausted" for s in statuses_json),
        "header_snapshots": snapshots_out,
        "skipped_packages": skipped_packages,
        "catalog_suggestions": catalog_suggestions,
    }


@app.get("/api/alerts")
async def get_alerts(lookback_hours: int = 1, baseline_hours: int = 24):
    """Anomaly detection: compare recent window against rolling baseline.

    Returns detected anomalies with severity, description, and thresholds.
    Useful for operator dashboards and automated alerting integrations.
    """
    anomalies = _metrics.get_anomalies(
        lookback_hours=lookback_hours,
        baseline_hours=baseline_hours,
    )
    return {
        "anomalies": anomalies,
        "lookback_hours": lookback_hours,
        "baseline_hours": baseline_hours,
        "count": len(anomalies),
        "has_high_severity": any(a["severity"] == "high" for a in anomalies),
    }


# ── Cockpit API (operator dashboard backend) ──────────────────────────


@app.get("/api/cockpit/health")
async def cockpit_health():
    """Provider health with circuit breaker state — wraps /health plumbing."""
    await _refresh_local_worker_probes()
    readiness = _request_readiness_summary()
    providers = {}
    for name, p in _providers.items():
        breaker = breaker_registry.get(name)
        providers[name] = {
            "name": name,
            "healthy": p.health.healthy,
            "circuit": str(breaker.state) if breaker else "CLOSED",
            "circuit_failures": breaker.failure_count if breaker else 0,
            "circuit_cooldown_remaining_s": round(breaker.cooldown_remaining_s, 1) if breaker else 0.0,
            "latency_ms": round(p.health.avg_latency_ms, 1),
            "last_check": p.health.last_check,
            "last_error": p.health.last_error,
            "ready": readiness.get("providers_ready", 0) > 0,
            "status": (
                "ready-verified"
                if p.health.healthy and p.health.avg_latency_ms > 0
                else "ready"
                if p.health.healthy
                else "unhealthy"
            ),
        }
    return {
        "providers": providers,
        "summary": {
            "total": len(providers),
            "healthy": sum(1 for v in providers.values() if v["healthy"]),
            "degraded": sum(1 for v in providers.values() if v["healthy"] and v["latency_ms"] > 2000),
            "unhealthy": sum(1 for v in providers.values() if not v["healthy"]),
            "circuits_open": sum(1 for v in providers.values() if v["circuit"] == "OPEN"),
        },
    }


@app.get("/api/cockpit/providers")
async def cockpit_providers(provider: str | None = None):
    """Provider catalog with runtime state — wraps provider inventory."""
    await _refresh_local_worker_probes()
    rows = _build_provider_inventory(capability=None, healthy=None)
    providers_out = []
    for p in rows:
        if provider and p.get("name") != provider:
            continue
        name = p.get("name", "")
        breaker = breaker_registry.get(name)
        p["circuit"] = str(breaker.state) if breaker else "CLOSED"
        p["circuit_failures"] = breaker.failure_count if breaker else 0
        p["circuit_cooldown_remaining_s"] = round(breaker.cooldown_remaining_s, 1) if breaker else 0.0
        providers_out.append(p)
    return {"providers": providers_out}


@app.get("/api/cockpit/stats")
async def cockpit_stats(provider: str | None = None):
    """Lightweight stats for cockpit dashboard consumption."""
    filters: dict[str, Any] = {}
    if provider:
        filters["provider"] = provider
    totals = _metrics.get_totals(**filters) if _config.metrics.get("enabled") else {}
    return {
        "total_requests": totals.get("requests", 0),
        "tokens_in": totals.get("tokens_prompt", 0),
        "tokens_out": totals.get("tokens_completion", 0),
        "providers_active": totals.get("unique_providers", 0),
        "requests_24h": totals.get("requests_24h", 0),
        "errors_24h": totals.get("errors_24h", 0),
        "top_providers": totals.get("top_providers", []),
    }


@app.get("/api/cockpit/circuits")
async def cockpit_circuits():
    """All circuit breaker states."""
    return {"circuits": breaker_registry.all_states()}


@app.post("/api/cockpit/circuits/{provider_name}/reset")
async def cockpit_circuit_reset(provider_name: str):
    """Force-reset a circuit breaker to CLOSED."""
    if not breaker_registry.force_closed(provider_name):
        return JSONResponse(
            {"error": f"Provider '{provider_name}' not found"},
            status_code=404,
        )
    return {"provider": provider_name, "circuit": "CLOSED", "reset": True}


@app.get("/api/cockpit/routes/log")
async def cockpit_routes_log(limit: int = 50, provider: str | None = None):
    """Recent routing decisions."""
    logs = _metrics.get_recent(limit=limit, provider=provider) if _config.metrics.get("enabled") else []
    return {"routes": logs}


# ── Anomaly detection helpers ─────────────────────────────────────────


def _build_cache_intelligence(
    provider_name: str,
    request_dims: dict[str, Any],
) -> dict[str, Any]:
    """Return cache activation forecast for the selected provider and request shape."""
    provider = _providers.get(provider_name)
    if not provider:
        return {"provider": provider_name, "cache_mode": "none", "cache_expected": False}

    cache = provider.cache or {}
    mode = str(cache.get("mode") or "none")
    min_prefix = int(cache.get("min_prefix_tokens") or 0)
    max_cached = int(cache.get("max_cached_tokens") or 0)
    ttl_seconds = int(cache.get("ttl_seconds") or 0)
    read_discount = float(cache.get("cache_read_discount") or 1.0)
    write_surcharge = float(cache.get("cache_write_surcharge") or 1.0)

    estimated_tokens = int(request_dims.get("estimated_input_tokens") or 0)
    stable_prefix = int(request_dims.get("stable_prefix_tokens") or 0)

    threshold = max(64, min_prefix)
    cache_expected = mode != "none" and stable_prefix >= threshold
    exceeds_max = max_cached > 0 and estimated_tokens > max_cached

    # Estimate savings: cached tokens * (1 - read_discount) * input_rate
    pricing = dict(getattr(provider, "pricing", {}) or {})
    input_rate = float(pricing.get("input") or 0)
    cached_tokens = min(estimated_tokens, stable_prefix) if cache_expected else 0
    estimated_savings_usd = round(cached_tokens * input_rate * (1.0 - read_discount) / 1_000_000, 6)

    return {
        "provider": provider_name,
        "cache_mode": mode,
        "cache_expected": cache_expected and not exceeds_max,
        "stable_prefix_tokens": stable_prefix,
        "min_prefix_tokens": min_prefix,
        "ttl_seconds": ttl_seconds,
        "max_cached_tokens": max_cached,
        "exceeds_max_cached": exceeds_max,
        "cache_read_discount": read_discount,
        "cache_write_surcharge": write_surcharge,
        "estimated_cached_tokens": cached_tokens,
        "estimated_savings_usd": estimated_savings_usd,
    }


@app.post("/api/route")
async def preview_route(request: Request):
    """Dry-run one routing decision without sending a provider request."""
    try:
        body = await _read_json_body(request, operation="Route preview")
    except PayloadTooLargeError as exc:
        return _payload_too_large_response(
            "Route preview request is too large",
            exc=exc,
            model_id=getattr(exc, "model_id", None),
        )
    except ValueError as exc:
        return _invalid_request_response("Invalid route preview request", exc=exc)

    headers = _collect_routing_headers(request)
    try:
        (
            decision,
            client_profile,
            client_tag,
            attempt_order,
            model_requested,
            resolved_mode,
            resolved_shortcut,
            hook_state,
            effective_body,
        ) = await _resolve_route_preview(body, headers)
    except HookExecutionError as exc:
        return _request_hook_error_response(exc)

    request_dims = _estimate_request_dimensions(effective_body)
    return {
        "requested_model": model_requested,
        "resolved_mode": resolved_mode,
        "resolved_shortcut": resolved_shortcut,
        "resolved_profile": client_profile,
        "client_tag": client_tag,
        "routing_headers": headers,
        "applied_hooks": hook_state.applied_hooks,
        "hook_notes": hook_state.notes,
        "hook_errors": hook_state.errors,
        "effective_request": {
            "modality": "chat",
            "model": effective_body.get("model", "auto"),
            "has_tools": bool(effective_body.get("tools")),
            **request_dims,
        },
        "decision": decision.to_dict(),
        "route_summary": _build_route_summary(decision),
        "selected_provider": _serialize_provider(decision.provider_name),
        "attempt_order": [_serialize_provider(name) for name in attempt_order],
        "cache_intelligence": _build_cache_intelligence(decision.provider_name, request_dims),
    }


@app.post("/api/route/image")
async def preview_image_route(request: Request):
    """Dry-run one image routing decision without sending a provider request."""
    try:
        body = await _read_json_body(request, operation="Image route preview")
    except PayloadTooLargeError as exc:
        return _payload_too_large_response("Image route preview request is too large", exc=exc)
    except ValueError as exc:
        return _invalid_request_response("Invalid image route preview request", exc=exc)

    capability = str(body.get("capability") or "image_generation").strip().lower()
    if capability not in {"image_generation", "image_editing"}:
        return _invalid_request_response(
            "Invalid image route preview request",
            exc=ValueError("Unsupported capability"),
        )

    headers = _collect_routing_headers(request)
    preview_body = dict(body)
    preview_body.pop("capability", None)
    try:
        (
            decision,
            client_profile,
            client_tag,
            attempt_order,
            model_requested,
            resolved_mode,
            resolved_shortcut,
            hook_state,
            effective_body,
        ) = await _resolve_image_route_preview(preview_body, headers, capability=capability)
    except HookExecutionError as exc:
        return _request_hook_error_response(exc)
    except ValueError as exc:
        return _invalid_request_response("Invalid image route preview request", exc=exc)

    return {
        "requested_model": model_requested,
        "resolved_mode": resolved_mode,
        "resolved_shortcut": resolved_shortcut,
        "resolved_profile": client_profile,
        "client_tag": client_tag,
        "routing_headers": headers,
        "applied_hooks": hook_state.applied_hooks,
        "hook_notes": hook_state.notes,
        "hook_errors": hook_state.errors,
        "effective_request": {
            "modality": capability,
            "model": effective_body.get("model", "auto"),
            **_estimate_image_request_dimensions(effective_body, capability=capability),
        },
        "decision": decision.to_dict(),
        "route_summary": _build_route_summary(decision),
        "selected_provider": _serialize_provider(decision.provider_name),
        "attempt_order": [_serialize_provider(name) for name in attempt_order],
    }


@app.post("/v1/images/generations")
async def image_generations(request: Request):
    """OpenAI-compatible image generation endpoint."""
    try:
        body = await _read_json_body(request, operation="Image generation")
    except PayloadTooLargeError as exc:
        return _payload_too_large_response("Image generation request is too large", exc=exc)
    except ValueError as exc:
        return _invalid_request_response("Invalid image generation request", exc=exc)
    try:
        body = _normalize_image_request_body(body, capability="image_generation")
    except ValueError as exc:
        return _invalid_request_response("Invalid image generation request", exc=exc)

    headers = _collect_routing_headers(request)
    try:
        (
            decision,
            client_profile,
            client_tag,
            attempt_order,
            model_requested,
            resolved_mode,
            resolved_shortcut,
            hook_state,
            effective_body,
        ) = await _resolve_image_route_preview(body, headers)
    except HookExecutionError as exc:
        return _request_hook_error_response(exc)
    except ValueError as exc:
        return _invalid_request_response("Invalid image generation request", exc=exc)

    prompt = effective_body["prompt"].strip()
    image_fields = _collect_image_request_fields(effective_body)
    errors: list[dict[str, Any]] = []

    for provider_name in attempt_order:
        provider = _providers.get(provider_name)
        if not provider:
            continue
        if not provider.health.healthy and provider_name != attempt_order[0]:
            continue

        try:
            result = await provider.generate_image(
                prompt,
                extra_body=image_fields,
            )
            _adaptive_state.record_success(
                provider_name,
                latency_ms=(result.get("_faigate") or {}).get("latency_ms", 0) if isinstance(result, dict) else 0.0,
            )
            trace_id: str | None = None
            if _config.metrics.get("enabled") and isinstance(result, dict):
                row_id = _metrics.log_request(
                    provider=provider_name,
                    model=provider.model,
                    layer=decision.layer,
                    rule_name=decision.rule_name,
                    latency_ms=(result.get("_faigate") or {}).get("latency_ms", 0),
                    requested_model=model_requested,
                    modality="image_generation",
                    client_profile=client_profile,
                    client_tag=client_tag,
                    decision_reason=decision.reason,
                    confidence=decision.confidence,
                    **_attempt_metric_fields(
                        decision,
                        provider_name,
                        attempt_order=attempt_order,
                    ),
                    attempt_order=attempt_order,
                    route_summary=_build_route_summary(decision),
                )
                trace_id = str(row_id) if row_id is not None else str(uuid.uuid4())

            resp = JSONResponse(result)
            resp.headers["X-faigate-Provider"] = provider_name
            resp.headers["X-faigate-Profile"] = client_profile
            if resolved_mode:
                resp.headers["X-faigate-Mode"] = resolved_mode
            if resolved_shortcut:
                resp.headers["X-faigate-Shortcut"] = resolved_shortcut
            resp.headers["X-faigate-Layer"] = decision.layer
            resp.headers["X-faigate-Rule"] = _header_safe(decision.rule_name)
            resp.headers["X-faigate-Hooks"] = ",".join(hook_state.applied_hooks)
            resp.headers["X-faigate-Hook-Errors"] = str(len(hook_state.errors))
            resp.headers["x-faigate-trace-id"] = trace_id or str(uuid.uuid4())
            return resp
        except ProviderError as exc:
            _adaptive_state.record_failure(provider_name, error=exc.detail[:500], status=exc.status)
            errors.append(_serialize_provider_attempt_error(provider_name, exc))
            logger.warning(
                "Image provider %s failed: %s, trying next...",
                provider_name,
                exc.detail[:200],
            )
            if _config.metrics.get("enabled"):
                _metrics.log_request(
                    provider=provider_name,
                    model=provider.model,
                    layer=decision.layer,
                    rule_name=decision.rule_name,
                    success=False,
                    error=exc.detail[:500],
                    requested_model=model_requested,
                    modality="image_generation",
                    client_profile=client_profile,
                    client_tag=client_tag,
                    decision_reason=decision.reason,
                    confidence=decision.confidence,
                    **_attempt_metric_fields(
                        decision,
                        provider_name,
                        attempt_order=attempt_order,
                    ),
                    attempt_order=attempt_order,
                    route_summary=_build_route_summary(decision),
                )

    return JSONResponse(
        {
            "error": {
                "message": "All image providers failed",
                "type": "provider_error",
                "attempts": errors,
            }
        },
        status_code=502,
    )


@app.post("/v1/images/edits")
async def image_edits(request: Request):
    """OpenAI-compatible image editing endpoint."""
    try:
        form = await request.form()
        form_data = dict(form.multi_items())
        body = _extract_image_edit_request_fields(form_data)
        max_upload_bytes = int((_config.security or {}).get("max_upload_bytes", 10_485_760))
        image = await _read_uploaded_file(
            form_data.get("image"),
            field_name="image",
            required=True,
            max_bytes=max_upload_bytes,
        )
        mask = await _read_uploaded_file(
            form_data.get("mask"),
            field_name="mask",
            required=False,
            max_bytes=max_upload_bytes,
        )
    except PayloadTooLargeError as exc:
        return _payload_too_large_response("Image editing upload is too large", exc=exc)
    except ValueError as exc:
        return _invalid_request_response("Invalid image editing request", exc=exc)
    except Exception as exc:
        logger.warning("Failed to parse image editing form: %s", exc)
        return _invalid_request_response("Invalid image editing request")

    headers = _collect_routing_headers(request)
    try:
        (
            decision,
            client_profile,
            client_tag,
            attempt_order,
            model_requested,
            resolved_mode,
            resolved_shortcut,
            hook_state,
            effective_body,
        ) = await _resolve_image_route_preview(body, headers, capability="image_editing")
    except HookExecutionError as exc:
        return _request_hook_error_response(exc)
    except ValueError as exc:
        return _invalid_request_response("Invalid image editing request", exc=exc)

    prompt = effective_body["prompt"].strip()
    errors: list[dict[str, Any]] = []

    for provider_name in attempt_order:
        provider = _providers.get(provider_name)
        if not provider:
            continue
        if not provider.health.healthy and provider_name != attempt_order[0]:
            continue

        try:
            result = await provider.edit_image(
                prompt,
                image=image,
                mask=mask,
                n=effective_body.get("n", 1),
                size=effective_body.get("size"),
                response_format=effective_body.get("response_format"),
                user=effective_body.get("user"),
            )
            _adaptive_state.record_success(
                provider_name,
                latency_ms=(result.get("_faigate") or {}).get("latency_ms", 0) if isinstance(result, dict) else 0.0,
            )
            trace_id: str | None = None
            if _config.metrics.get("enabled") and isinstance(result, dict):
                row_id = _metrics.log_request(
                    provider=provider_name,
                    model=provider.model,
                    layer=decision.layer,
                    rule_name=decision.rule_name,
                    latency_ms=(result.get("_faigate") or {}).get("latency_ms", 0),
                    requested_model=model_requested,
                    modality="image_editing",
                    client_profile=client_profile,
                    client_tag=client_tag,
                    decision_reason=decision.reason,
                    confidence=decision.confidence,
                    **_attempt_metric_fields(
                        decision,
                        provider_name,
                        attempt_order=attempt_order,
                    ),
                    attempt_order=attempt_order,
                    route_summary=_build_route_summary(decision),
                )
                trace_id = str(row_id) if row_id is not None else str(uuid.uuid4())

            resp = JSONResponse(result)
            resp.headers["X-faigate-Provider"] = provider_name
            resp.headers["X-faigate-Profile"] = client_profile
            if resolved_mode:
                resp.headers["X-faigate-Mode"] = resolved_mode
            if resolved_shortcut:
                resp.headers["X-faigate-Shortcut"] = resolved_shortcut
            resp.headers["X-faigate-Layer"] = decision.layer
            resp.headers["X-faigate-Rule"] = _header_safe(decision.rule_name)
            resp.headers["X-faigate-Hooks"] = ",".join(hook_state.applied_hooks)
            resp.headers["X-faigate-Hook-Errors"] = str(len(hook_state.errors))
            resp.headers["x-faigate-trace-id"] = trace_id or str(uuid.uuid4())
            return resp
        except ProviderError as exc:
            _adaptive_state.record_failure(provider_name, error=exc.detail[:500], status=exc.status)
            errors.append(_serialize_provider_attempt_error(provider_name, exc))
            logger.warning(
                "Image editing provider %s failed: %s, trying next...",
                provider_name,
                exc.detail[:200],
            )
            if _config.metrics.get("enabled"):
                _metrics.log_request(
                    provider=provider_name,
                    model=provider.model,
                    layer=decision.layer,
                    rule_name=decision.rule_name,
                    success=False,
                    error=exc.detail[:500],
                    requested_model=model_requested,
                    modality="image_editing",
                    client_profile=client_profile,
                    client_tag=client_tag,
                    decision_reason=decision.reason,
                    confidence=decision.confidence,
                    **_attempt_metric_fields(
                        decision,
                        provider_name,
                        attempt_order=attempt_order,
                    ),
                    attempt_order=attempt_order,
                )

    return JSONResponse(
        {
            "error": {
                "message": "All image editing providers failed",
                "type": "provider_error",
                "attempts": errors,
            }
        },
        status_code=502,
    )


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard():
    """Minimal self-contained dashboard – no build step, no deps."""
    return _DASHBOARD_HTML


_QUOTAS_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>faigate · Quotas</title>
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <style>
    :root {
      --bg: #0f1117; --fg: #e6e9ef; --dim: #8a93a6; --mid: #b9c1d1;
      --card: #1a1d27; --border: #2a2f3d; --track: #262a36;
      --ok: #4ade80; --watch: #fbbf24; --topup: #fb923c;
      --uol: #ef4444; --exhausted: #7f1d1d;
      --accent: #8b5cf6;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 24px 28px 40px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg); color: var(--fg); line-height: 1.45;
    }
    a { color: #60a5fa; text-decoration: none; }
    a:hover { text-decoration: underline; }
    h1 { font-size: 20px; margin: 0 0 4px; }
    .sub { color: var(--dim); font-size: 13px; margin-bottom: 18px; }
    .summary { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 18px; }
    .pill {
      padding: 4px 10px; border-radius: 999px; font-size: 12px;
      background: var(--card); border: 1px solid var(--border);
    }
    .pill.urgent { border-color: var(--uol); color: var(--uol); }

    /* ── Brand-card overview grid ─────────────────────────────────────── */
    .grid {
      display: grid; gap: 14px;
      grid-template-columns: 1fr;
      max-width: 1400px;
    }
    @media (min-width: 640px) { .grid { grid-template-columns: 1fr 1fr; } }
    @media (min-width: 1100px) { .grid { grid-template-columns: 1fr 1fr 1fr; } }

    .brand {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 10px; padding: 14px 16px 12px;
      display: flex; flex-direction: column; gap: 10px;
    }
    .brand.urgent { border-left: 3px solid var(--uol); }
    .brand.watch { border-left: 3px solid var(--watch); }
    .brand.ok { border-left: 3px solid var(--ok); }
    .brand.topup { border-left: 3px solid var(--topup); }
    .brand.exhausted { border-left: 3px solid var(--exhausted); opacity: 0.88; }

    .brand-head {
      display: flex; justify-content: space-between; align-items: baseline;
      gap: 8px;
    }
    .brand-name {
      font-weight: 700; font-size: 16px; letter-spacing: .2px;
    }
    .brand-name .emoji { margin-right: 4px; }
    .brand-identity {
      color: var(--dim); font-size: 11px; text-align: right;
      font-feature-settings: "tnum";
    }

    .pkg-row {
      padding: 8px 0 2px;
      border-top: 1px dashed var(--border);
    }
    .pkg-row:first-of-type { border-top: none; padding-top: 0; }
    .pkg-head {
      display: flex; justify-content: space-between; align-items: baseline;
      gap: 8px; margin-bottom: 4px;
    }
    .pkg-title { font-weight: 500; font-size: 12.5px; color: var(--mid); }
    .pkg-pct {
      color: var(--fg); font-size: 12px; font-weight: 600;
      font-feature-settings: "tnum";
    }

    /* Progress bar with inline pace marker */
    .bar {
      position: relative; height: 8px;
      background: var(--track); border-radius: 4px; overflow: hidden;
    }
    .bar-fill { height: 100%; transition: width .3s; }
    .bar-fill.ok { background: var(--ok); }
    .bar-fill.watch { background: var(--watch); }
    .bar-fill.topup { background: var(--topup); }
    .bar-fill.use_or_lose { background: var(--uol); }
    .bar-fill.exhausted { background: var(--exhausted); }
    .bar-pace {
      position: absolute; top: -1px; bottom: -1px;
      width: 2px; background: rgba(255,255,255,0.72);
      box-shadow: 0 0 0 1px rgba(0,0,0,0.4);
    }

    .pkg-meta {
      display: flex; gap: 10px; flex-wrap: wrap;
      margin-top: 5px;
      font-size: 11px; color: var(--dim);
    }
    .pkg-meta .k { color: var(--fg); font-weight: 500; }
    .pkg-meta .pace-pos { color: var(--topup); }
    .pkg-meta .pace-neg { color: var(--ok); }

    .brand-foot {
      display: flex; justify-content: space-between; align-items: center;
      gap: 8px; padding-top: 4px;
      border-top: 1px solid var(--border);
    }
    .btn {
      display: inline-block; padding: 4px 10px; border-radius: 6px;
      font-size: 11.5px; font-weight: 500;
      border: 1px solid var(--border); color: var(--fg);
      background: transparent; cursor: pointer;
    }
    .btn:hover { border-color: var(--accent); color: var(--accent); text-decoration: none; }
    .brand-foot .when { color: var(--dim); font-size: 11px; }

    /* ── "Available to add" mini catalog block ────────────────────────── */
    .catalog {
      margin-top: 22px; max-width: 1400px;
      background: var(--card); border: 1px solid var(--border);
      border-radius: 10px; padding: 14px 16px 10px;
    }
    .catalog-head {
      display: flex; justify-content: space-between; align-items: baseline;
      margin-bottom: 8px;
    }
    .catalog-title {
      font-weight: 600; font-size: 13.5px; letter-spacing: .2px;
    }
    .catalog-sub { color: var(--dim); font-size: 11px; }
    .cat-row {
      display: grid; grid-template-columns: 130px 1fr auto;
      gap: 12px; align-items: baseline;
      padding: 7px 0;
      border-top: 1px dashed var(--border);
    }
    .cat-row:first-child { border-top: none; }
    .cat-brand { font-weight: 600; font-size: 13px; color: var(--fg); opacity: 0.8; }
    .cat-tag { color: var(--mid); font-size: 12.5px; }
    .cat-more {
      padding: 8px 0 2px; color: var(--dim); font-size: 11.5px;
    }

    /* ── Skipped block ─────────────────────────────────────────────────── */
    .skipped {
      margin-top: 18px; max-width: 1400px;
      padding: 10px 14px; border: 1px dashed var(--border); border-radius: 8px;
      color: var(--dim); font-size: 12px;
    }
    .skipped strong { color: var(--fg); }
    .skipped ul { margin: 6px 0 0 18px; padding: 0; }

    .empty { padding: 40px; text-align: center; color: var(--dim); }

    /* ── Home-pin controls ─────────────────────────────────────────────── */
    .header-row {
      display: flex; justify-content: space-between; align-items: flex-start;
      gap: 16px; max-width: 1400px;
    }
    .pin-status {
      font-size: 11.5px; color: var(--dim);
      display: flex; align-items: center; gap: 8px;
      padding-top: 2px;
    }
    .pin-status .label { opacity: 0.8; }
    .pin-status .value { color: var(--fg); font-weight: 500; }
    .pin-status .unpin {
      border: 1px solid var(--border); background: transparent;
      color: var(--dim); padding: 2px 8px; border-radius: 6px;
      font-size: 11px; cursor: pointer;
    }
    .pin-status .unpin:hover { border-color: var(--accent); color: var(--accent); }

    .pin-btn {
      display: inline-block; padding: 4px 8px; border-radius: 6px;
      font-size: 11.5px; font-weight: 500; border: 1px solid var(--border);
      color: var(--dim); background: transparent; cursor: pointer;
      margin-right: 4px;
    }
    .pin-btn:hover { border-color: var(--accent); color: var(--accent); }
    .pin-btn.pinned {
      border-color: var(--accent); color: var(--accent);
      background: rgba(139, 92, 246, 0.08);
    }
    .brand.pinned { box-shadow: 0 0 0 1px rgba(139, 92, 246, 0.35); }
  </style>
</head>
<body>
  <div class="header-row">
    <div>
      <h1>Quotas</h1>
      <div class="sub">
        Live view of every active provider — updated every 60s. Raw feed:
        <a href="/api/quotas">/api/quotas</a>
      </div>
    </div>
    <div class="pin-status" id="pinStatus"></div>
  </div>
  <div class="summary" id="summary"></div>
  <div class="grid" id="grid"><div class="empty">Loading…</div></div>
  <div id="catalog"></div>
  <div id="skipped"></div>

<script>
// ── Config ────────────────────────────────────────────────────────────
const COCKPIT_URL = "__COCKPIT_URL__";
const ALERT_ORDER = ["use_or_lose", "exhausted", "topup", "watch", "ok", "unknown"];
const ALERT_RANK = Object.fromEntries(ALERT_ORDER.map((a, i) => [a, i]));
const EMOJI = {ok: "🟢", watch: "🟡", topup: "🟠", use_or_lose: "⚠️", exhausted: "🔴"};

// ── Dashboard settings (Home pin) ─────────────────────────────────────
// Held here so brand-card render can tag the currently-pinned card and
// the header can render the "pinned on …" chip. Kept in sync with the
// server after every successful POST /api/dashboard/settings.
let SETTINGS = {default_view: "overview", pinned_brand_slug: ""};

async function loadSettings() {
  try {
    const r = await fetch("/api/dashboard/settings");
    if (r.ok) SETTINGS = await r.json();
  } catch (_) { /* keep defaults */ }
  renderPinStatus();
}

function renderPinStatus() {
  const el = document.getElementById("pinStatus");
  if (!el) return;
  const view = SETTINGS.default_view || "overview";
  if (view === "overview") {
    el.innerHTML = `<span class="label">Home view:</span> <span class="value">Overview</span>`;
    return;
  }
  let label = "";
  if (view === "cockpit") label = "Cockpit";
  else if (view.startsWith("brand:")) label = view.slice(6);
  el.innerHTML = `
    <span class="label">Home view:</span>
    <span class="value">${escapeHtml(label)}</span>
    <button class="unpin" onclick="setHomeView('overview')">Reset to Overview</button>
  `;
}

async function setHomeView(view) {
  try {
    const r = await fetch("/api/dashboard/settings", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({default_view: view})
    });
    if (r.ok) {
      SETTINGS = await r.json();
      renderPinStatus();
      refresh();  // re-render brand cards to move the "pinned" chip
    }
  } catch (e) {
    console.error("setHomeView failed:", e);
  }
}

// Expose toggle for onclick handlers rendered inline in card HTML
window.toggleBrandPin = function (slug) {
  if (!slug) return;
  const current = SETTINGS.default_view || "overview";
  if (current === `brand:${slug}`) setHomeView("overview");
  else setHomeView(`brand:${slug}`);
};
window.setHomeView = setHomeView;

// ── Small helpers ─────────────────────────────────────────────────────
function pct(x) { return Math.max(0, Math.min(100, Math.round(x * 100))); }
function pctRaw(x) { return Math.max(0, x * 100); }
function fmtNum(n) {
  if (n === null || n === undefined) return "–";
  if (Math.abs(n) >= 100) return Math.round(n).toString();
  return (Math.round(n * 100) / 100).toString();
}
function fmtPace(d) {
  if (d === null || d === undefined) return null;
  const pct = d * 100;
  if (Math.abs(pct) < 0.5) return { text: "on pace", cls: "" };
  const sign = pct > 0 ? "+" : "";
  const cls = pct > 0 ? "pace-pos" : "pace-neg";
  return { text: `pace ${sign}${pct.toFixed(1)}%`, cls };
}
function fmtResetRelative(iso) {
  if (!iso) return "";
  const ms = new Date(iso).getTime() - Date.now();
  if (Number.isNaN(ms)) return "";
  if (ms <= 0) return "resetting";
  const h = Math.floor(ms / 3600000);
  const m = Math.floor((ms % 3600000) / 60000);
  if (h >= 24) return `resets in ${Math.floor(h / 24)}d ${h % 24}h`;
  if (h >= 1) return `resets in ${h}h ${m}m`;
  return `resets in ${m}m`;
}
function worstAlert(statuses) {
  let worst = "ok";
  for (const s of statuses) {
    if ((ALERT_RANK[s.alert] ?? 99) < (ALERT_RANK[worst] ?? 99)) worst = s.alert;
  }
  return worst;
}
function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

// ── Per-package row inside a brand card ───────────────────────────────
function renderPackageRow(s) {
  const ratioPct = pct(s.remaining_ratio);
  const usedPct = 100 - ratioPct;
  const unit = s.package_type === "credits" ? "" : " req";
  const currency = s.package_type === "credits" ? "$" : "";

  // Concise title: strip the brand prefix from the package name if present.
  const title = (s.package_id || "").replace(/-/g, " ");

  // Meta line: remaining/total · reset (window) or expiry (credits) · pace
  const meta = [];
  meta.push(`<span><span class="k">${currency}${fmtNum(s.remaining)}</span> / ${currency}${fmtNum(s.total)}${unit}</span>`);

  if (s.package_type === "credits") {
    if (s.expiry_date) {
      const urgencyMark = s.days_until_expiry !== null && s.days_until_expiry <= 7 ? " ⚠️" : "";
      meta.push(`<span>expires <span class="k">${escapeHtml(s.expiry_date)}</span> (${s.days_until_expiry}d${urgencyMark})</span>`);
    }
    if (s.projected_days_left !== null && s.projected_days_left !== undefined) {
      meta.push(`<span>runway <span class="k">${fmtNum(s.projected_days_left)}d</span></span>`);
    }
  } else {
    const rel = fmtResetRelative(s.reset_at);
    if (rel) meta.push(`<span>${rel}</span>`);
    const p = fmtPace(s.pace_delta);
    if (p) meta.push(`<span class="${p.cls}">${p.text}</span>`);
  }

  // Pace marker inside the bar — only for window-based packages.
  let paceMarker = "";
  if (s.elapsed_ratio !== null && s.elapsed_ratio !== undefined) {
    const left = Math.max(0, Math.min(100, pctRaw(s.elapsed_ratio)));
    paceMarker = `<div class="bar-pace" style="left:${left}%"></div>`;
  }

  return `<div class="pkg-row">
    <div class="pkg-head">
      <div class="pkg-title">${EMOJI[s.alert] || "·"} ${escapeHtml(title)}</div>
      <div class="pkg-pct">${usedPct}%</div>
    </div>
    <div class="bar"><div class="bar-fill ${s.alert}" style="width:${usedPct}%"></div>${paceMarker}</div>
    <div class="pkg-meta">${meta.join("")}</div>
  </div>`;
}

// ── Brand card — one brand, stacked sub-packages ──────────────────────
function renderBrandCard(brand, statuses) {
  const worst = worstAlert(statuses);
  const alertClass = worst === "use_or_lose" ? "urgent" : worst;
  // Identity line: show the best-evidence identity across packages.
  // For MVP — first non-null identity wins; OAuth before API key where
  // both are present (OAuth = personal subscription, API = raw key).
  let identity = null;
  for (const s of statuses) {
    if (s.identity) {
      if (!identity || s.identity.login_method === "OAuth") identity = s.identity;
    }
  }
  const identityHtml = identity
    ? `<div class="brand-identity">${escapeHtml(identity.login_method)}${identity.credential ? ` · <span style="opacity:.75">${escapeHtml(identity.credential)}</span>` : ""}</div>`
    : "";

  // Sort packages by alert level so urgent ones bubble up inside the card
  const packages = [...statuses].sort(
    (a, b) => (ALERT_RANK[a.alert] ?? 99) - (ALERT_RANK[b.alert] ?? 99)
  );
  const slug = statuses[0]?.brand_slug || "";
  const detailHref = slug ? `/dashboard/quotas/${encodeURIComponent(slug)}` : "#";
  const cockpitHref = slug
    ? `${COCKPIT_URL}/providers/${encodeURIComponent(slug)}`
    : COCKPIT_URL;

  // Latest updated timestamp across packages
  let mostRecent = null;
  for (const s of statuses) {
    if (s.last_updated) {
      const t = new Date(s.last_updated).getTime();
      if (!mostRecent || t > mostRecent) mostRecent = t;
    }
  }
  const when = mostRecent
    ? `updated ${Math.max(1, Math.round((Date.now() - mostRecent) / 1000))}s ago`
    : "";

  const isPinned = slug && SETTINGS.default_view === `brand:${slug}`;
  const pinnedClass = isPinned ? " pinned" : "";
  const pinLabel = isPinned ? "📌 Home" : "Pin as Home";
  const pinBtn = slug
    ? `<button class="pin-btn${isPinned ? " pinned" : ""}" onclick="toggleBrandPin('${escapeHtml(slug)}')" title="${isPinned ? "Open this brand as the default /dashboard/quotas view" : "Set this brand as the default /dashboard/quotas view"}">${pinLabel}</button>`
    : "";

  return `<div class="brand ${alertClass}${pinnedClass}" data-slug="${escapeHtml(slug)}">
    <div class="brand-head">
      <div class="brand-name"><span class="emoji">${EMOJI[worst] || "·"}</span>${escapeHtml(brand)}</div>
      ${identityHtml}
    </div>
    ${packages.map(renderPackageRow).join("")}
    <div class="brand-foot">
      <span class="when">${when}</span>
      <span>
        ${pinBtn}
        <a class="btn" href="${detailHref}">Details →</a>
        <a class="btn" href="${cockpitHref}" target="_blank" rel="noopener">Cockpit ↗</a>
      </span>
    </div>
  </div>`;
}

// ── "Available to add" mini catalog block ─────────────────────────────
function renderCatalog(suggestions) {
  const el = document.getElementById("catalog");
  if (!suggestions || suggestions.length === 0) { el.innerHTML = ""; return; }
  const MAX_ROWS = 6;
  const shown = suggestions.slice(0, MAX_ROWS);
  const rest = Math.max(0, suggestions.length - shown.length);
  const rows = shown.map(s => {
    const href = `${COCKPIT_URL}/providers/add?brand=${encodeURIComponent(s.brand_slug || "")}`;
    return `<div class="cat-row">
      <div class="cat-brand">${escapeHtml(s.brand || s.brand_slug || "")}</div>
      <div class="cat-tag">${escapeHtml(s.tagline || "")}</div>
      <a class="btn" href="${href}" target="_blank" rel="noopener">Add in Cockpit ↗</a>
    </div>`;
  }).join("");
  const more = rest > 0
    ? `<div class="cat-more">… ${rest} more · <a href="${COCKPIT_URL}/providers/add" target="_blank" rel="noopener">see all in Cockpit ↗</a></div>`
    : "";
  el.innerHTML = `<div class="catalog">
    <div class="catalog-head">
      <div class="catalog-title">Available to add</div>
      <div class="catalog-sub">from catalog</div>
    </div>
    ${rows}
    ${more}
  </div>`;
}

// ── Skipped (credential missing) ──────────────────────────────────────
function renderSkipped(skipped) {
  const el = document.getElementById("skipped");
  if (!skipped || skipped.length === 0) { el.innerHTML = ""; return; }
  const lines = skipped.map(x => {
    const brand = escapeHtml(x.brand || x.provider_group || "?");
    const pid = escapeHtml(x.package_id || "");
    const req = escapeHtml(x.requires || "?");
    return `<li><strong>${brand}</strong> · <code>${pid}</code> — needs <code>${req}</code></li>`;
  }).join("");
  el.innerHTML = `<div class="skipped">
    <strong>Hidden (${skipped.length})</strong> — no credential resolvable:
    <ul>${lines}</ul>
  </div>`;
}

// ── Main refresh loop ────────────────────────────────────────────────
async function refresh() {
  try {
    const r = await fetch("/api/quotas");
    const data = await r.json();
    const grid = document.getElementById("grid");
    const summary = document.getElementById("summary");

    if (!data.packages || data.packages.length === 0) {
      grid.innerHTML = '<div class="empty">No packages configured. Set <code>FAIGATE_PROVIDER_METADATA_DIR</code> and drop a <code>packages/catalog.v1.json</code> to get started.</div>';
      summary.innerHTML = "";
      renderCatalog(data.catalog_suggestions || []);
      renderSkipped(data.skipped_packages || []);
      return;
    }

    const byAlert = data.by_alert || {};
    summary.innerHTML = ALERT_ORDER
      .filter(a => byAlert[a])
      .map(a => `<span class="pill${a === "use_or_lose" || a === "exhausted" ? " urgent" : ""}">${EMOJI[a] || "·"} ${a}: ${byAlert[a]}</span>`)
      .join("");

    // Group by brand_slug (fallback to provider_group → provider_id)
    const groups = new Map();
    const labels = new Map();
    for (const s of data.packages) {
      const key = s.brand_slug || s.provider_group || s.provider_id || "unknown";
      if (!groups.has(key)) {
        groups.set(key, []);
        labels.set(key, s.brand || s.provider_group || s.provider_id || key);
      }
      groups.get(key).push(s);
    }
    // Sort groups by worst alert level so urgent brands bubble to the top.
    const entries = [...groups.entries()].sort((a, b) => {
      return (ALERT_RANK[worstAlert(a[1])] ?? 99) - (ALERT_RANK[worstAlert(b[1])] ?? 99);
    });
    grid.innerHTML = entries.map(([k, s]) => renderBrandCard(labels.get(k), s)).join("");

    renderCatalog(data.catalog_suggestions || []);
    renderSkipped(data.skipped_packages || []);
  } catch (e) {
    document.getElementById("grid").innerHTML = `<div class="empty">Error: ${e.message}</div>`;
  }
}

loadSettings().then(refresh);
setInterval(refresh, 60000);
</script>
</body>
</html>
"""


# ─────────────────────────────────────────────────────────────────────────────
# Per-brand detail view — served at ``/dashboard/quotas/<brand_slug>``. Shares
# the visual vocabulary of the overview (same CSS variables, same bar/pace
# look) so operators don't have to retrain their eyes when drilling in.
#
# Design-Thinking note (see docs/GATE-BAR-DESIGN.md §3):
#   - Quick-view: quota card, clients, routes, small analytics chart.
#   - Read-only: every write path links out to the Cockpit.
#   - Glance-before-read: totals row up top, tables below.
# ─────────────────────────────────────────────────────────────────────────────
_QUOTAS_BRAND_DETAIL_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>faigate · Brand detail</title>
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <style>
    :root {
      --bg: #0f1117; --fg: #e6e9ef; --dim: #8a93a6; --mid: #b9c1d1;
      --card: #1a1d27; --border: #2a2f3d; --track: #262a36;
      --ok: #4ade80; --watch: #fbbf24; --topup: #fb923c;
      --uol: #ef4444; --exhausted: #7f1d1d;
      --accent: #8b5cf6;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 24px 28px 40px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg); color: var(--fg); line-height: 1.45;
    }
    a { color: #60a5fa; text-decoration: none; }
    a:hover { text-decoration: underline; }
    .crumbs { font-size: 12px; color: var(--dim); margin-bottom: 10px; }
    h1 { font-size: 20px; margin: 0 0 4px; }
    .sub { color: var(--dim); font-size: 13px; margin-bottom: 18px; }
    .head-actions { display: flex; gap: 8px; align-items: baseline;
      justify-content: space-between; flex-wrap: wrap; }
    .head-actions .right { display: flex; gap: 10px; }
    .cockpit-link {
      font-size: 12px; padding: 4px 10px; border-radius: 6px;
      background: var(--card); border: 1px solid var(--border);
    }

    .panels {
      display: grid; gap: 14px; grid-template-columns: 1fr;
      max-width: 1400px;
    }
    @media (min-width: 1100px) {
      .panels { grid-template-columns: minmax(320px, 1fr) 2fr; }
    }

    .panel {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 10px; padding: 14px 16px 12px;
    }
    .panel h2 {
      font-size: 13px; text-transform: uppercase; letter-spacing: .6px;
      color: var(--dim); font-weight: 600; margin: 0 0 10px;
    }

    /* Quota card (reuses overview look) */
    .brand-identity {
      color: var(--dim); font-size: 11px; font-feature-settings: "tnum";
      margin-bottom: 10px;
    }
    .pkg-row { padding: 8px 0 2px; border-top: 1px dashed var(--border); }
    .pkg-row:first-of-type { border-top: none; padding-top: 0; }
    .pkg-head {
      display: flex; justify-content: space-between; align-items: baseline;
      gap: 8px; margin-bottom: 4px;
    }
    .pkg-title { font-weight: 500; font-size: 12.5px; color: var(--mid); }
    .pkg-pct {
      color: var(--fg); font-size: 12px; font-weight: 600;
      font-feature-settings: "tnum";
    }
    .bar-wrap { position: relative; }
    .bar {
      height: 8px; background: var(--track); border-radius: 4px; overflow: hidden;
    }
    .bar-fill { height: 100%; background: var(--ok); }
    .bar-fill.watch { background: var(--watch); }
    .bar-fill.topup { background: var(--topup); }
    .bar-fill.urgent { background: var(--uol); }
    .bar-fill.exhausted { background: var(--exhausted); }
    .bar-pace {
      position: absolute; top: -2px; height: 12px; width: 2px;
      background: var(--accent);
    }
    .meta {
      display: flex; justify-content: space-between; gap: 8px;
      margin-top: 4px; color: var(--dim); font-size: 11px;
      font-feature-settings: "tnum";
    }

    /* Totals strip */
    .totals {
      display: grid; gap: 10px;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      margin-bottom: 0;
    }
    .stat {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 8px; padding: 10px 12px;
    }
    .stat .label {
      color: var(--dim); font-size: 11px; text-transform: uppercase;
      letter-spacing: .5px;
    }
    .stat .value {
      font-size: 18px; font-weight: 600; margin-top: 2px;
      font-feature-settings: "tnum";
    }

    /* Tables */
    table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
    th, td {
      text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border);
      font-feature-settings: "tnum";
    }
    th { color: var(--dim); font-weight: 500; font-size: 11px;
      text-transform: uppercase; letter-spacing: .4px; }
    td.num, th.num { text-align: right; }

    /* Sparkline */
    svg.spark { width: 100%; height: 60px; display: block; }
    svg.spark path.line { fill: none; stroke: var(--accent); stroke-width: 1.5; }
    svg.spark path.area { fill: var(--accent); opacity: 0.12; stroke: none; }

    .empty { color: var(--dim); font-size: 12px; font-style: italic; padding: 6px 0; }
    .err   { color: var(--uol); font-size: 12px; padding: 6px 0; }
  </style>
</head>
<body>

<div class="crumbs"><a href="/dashboard/quotas">← Back to overview</a></div>

<div class="head-actions">
  <div>
    <h1 id="title">Loading…</h1>
    <div class="sub" id="subtitle">Fetching brand context…</div>
  </div>
  <div class="right">
    <button class="cockpit-link" id="pinBtn" style="cursor:pointer" onclick="togglePin()">Pin as Home</button>
    <a class="cockpit-link" id="cockpit" href="#" target="_blank" rel="noopener">
      Open in Cockpit ↗
    </a>
  </div>
</div>

<div class="totals" id="totals">
  <div class="stat"><div class="label">Requests (24h)</div><div class="value" id="t-req">—</div></div>
  <div class="stat"><div class="label">Failures</div><div class="value" id="t-fail">—</div></div>
  <div class="stat"><div class="label">Tokens</div><div class="value" id="t-tok">—</div></div>
  <div class="stat"><div class="label">Cost</div><div class="value" id="t-cost">—</div></div>
</div>

<div style="height: 14px"></div>

<div class="panels">
  <section class="panel" id="panel-quota">
    <h2>Quota</h2>
    <div id="quota-body"><div class="empty">Loading…</div></div>
  </section>

  <section class="panel" id="panel-analytics">
    <h2>Activity (last 24h)</h2>
    <svg class="spark" id="spark" viewBox="0 0 600 60" preserveAspectRatio="none">
      <path class="area" d="" />
      <path class="line" d="" />
    </svg>
    <div class="empty" id="spark-empty" style="display:none">No requests in the last 24 hours.</div>
  </section>

  <section class="panel" id="panel-clients" style="grid-column: 1/-1">
    <h2>Clients</h2>
    <div id="clients-body"><div class="empty">Loading…</div></div>
  </section>

  <section class="panel" id="panel-routes" style="grid-column: 1/-1">
    <h2>Routes &amp; lanes</h2>
    <div id="routes-body"><div class="empty">Loading…</div></div>
  </section>
</div>

<script>
const BRAND_SLUG = "__BRAND_SLUG__";
const COCKPIT_URL = "__COCKPIT_URL__";

// Home-pin state mirrored from /api/dashboard/settings. The pin button
// in the header toggles ``default_view`` between ``brand:<slug>`` and
// ``overview`` so operators can promote / demote this view with one
// click. See docs/GATE-BAR-DESIGN.md §Default Landing View.
let PIN_SETTINGS = {default_view: "overview", pinned_brand_slug: ""};

async function loadPinSettings() {
  try {
    const r = await fetch("/api/dashboard/settings");
    if (r.ok) PIN_SETTINGS = await r.json();
  } catch (_) { /* keep defaults */ }
  renderPinButton();
}

function renderPinButton() {
  const btn = document.getElementById("pinBtn");
  if (!btn) return;
  const pinned = PIN_SETTINGS.default_view === `brand:${BRAND_SLUG}`;
  if (pinned) {
    btn.textContent = "📌 Home (click to unpin)";
    btn.style.borderColor = "var(--accent)";
    btn.style.color = "var(--accent)";
  } else {
    btn.textContent = "Pin as Home";
    btn.style.borderColor = "var(--border)";
    btn.style.color = "var(--fg)";
  }
}

async function togglePin() {
  const pinned = PIN_SETTINGS.default_view === `brand:${BRAND_SLUG}`;
  const target = pinned ? "overview" : `brand:${BRAND_SLUG}`;
  try {
    const r = await fetch("/api/dashboard/settings", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({default_view: target})
    });
    if (r.ok) {
      PIN_SETTINGS = await r.json();
      renderPinButton();
    }
  } catch (e) {
    console.error("togglePin failed:", e);
  }
}
window.togglePin = togglePin;

function fmtPct(v) { return (v * 100).toFixed(1).replace(/\\.0$/, "") + "%"; }
function fmtNum(v) { if (v === null || v === undefined) return "—";
  if (v >= 1e6) return (v / 1e6).toFixed(1) + "M";
  if (v >= 1e3) return (v / 1e3).toFixed(1) + "k";
  return String(Math.round(v));
}
function fmtUSD(v) { if (!v) return "$0"; return "$" + v.toFixed(4).replace(/0+$/, "").replace(/\\.$/, ""); }

function classify(pct) {
  if (pct >= 1.0) return "exhausted";
  if (pct >= 0.9) return "urgent";
  if (pct >= 0.7) return "topup";
  if (pct >= 0.5) return "watch";
  return "ok";
}

function renderQuotaRow(s) {
  const pct = Math.max(0, Math.min(1, s.used_ratio || 0));
  const cls = classify(pct);
  let paceHTML = "";
  if (s.pace_delta !== null && s.pace_delta !== undefined
      && s.elapsed_ratio !== null && s.elapsed_ratio !== undefined) {
    const left = Math.max(0, Math.min(1, s.elapsed_ratio)) * 100;
    paceHTML = `<div class="bar-pace" style="left:calc(${left}% - 1px)"></div>`;
  }
  const reset = s.reset_at
    ? `resets ${new Date(s.reset_at).toLocaleString()}`
    : (s.projected_days_left !== null && s.projected_days_left !== undefined
        ? `~${s.projected_days_left}d left at current pace`
        : "");
  return `
    <div class="pkg-row">
      <div class="pkg-head">
        <div class="pkg-title">${s.package_name || s.package_id}</div>
        <div class="pkg-pct">${fmtPct(pct)}</div>
      </div>
      <div class="bar-wrap">
        <div class="bar"><div class="bar-fill ${cls}" style="width:${pct * 100}%"></div></div>
        ${paceHTML}
      </div>
      <div class="meta">
        <span>${s.used_display || ""} / ${s.total_display || ""}</span>
        <span>${reset}</span>
      </div>
    </div>`;
}

function renderQuotaPanel(brand, identity, statuses) {
  const idLine = identity
    ? `<div class="brand-identity">${identity.login_method}: <code>${identity.credential}</code></div>`
    : "";
  if (!statuses || !statuses.length) {
    return idLine + `<div class="empty">No active packages for this brand.</div>`;
  }
  return idLine + statuses.map(renderQuotaRow).join("");
}

function renderClients(rows) {
  if (!rows || !rows.length) return `<div class="empty">No client activity yet.</div>`;
  const head = `<tr><th>Profile</th><th>Tag</th><th class="num">Requests</th>
    <th class="num">Success</th><th class="num">Tokens</th><th class="num">Cost</th></tr>`;
  const body = rows.map(r => `
    <tr>
      <td>${r.client_profile || "—"}</td>
      <td>${r.client_tag || "—"}</td>
      <td class="num">${fmtNum(r.requests)}</td>
      <td class="num">${(r.success_pct ?? 0).toFixed(1)}%</td>
      <td class="num">${fmtNum(r.total_tokens)}</td>
      <td class="num">${fmtUSD(r.cost_usd || 0)}</td>
    </tr>`).join("");
  return `<table>${head}${body}</table>`;
}

function renderRoutes(lanes) {
  if (!lanes || !lanes.length) return `<div class="empty">No routing activity yet.</div>`;
  const head = `<tr><th>Lane family</th><th class="num">Requests</th>
    <th class="num">Providers</th><th class="num">Cost</th>
    <th class="num">Cooldown</th><th class="num">Degraded</th></tr>`;
  const body = lanes.map(r => `
    <tr>
      <td>${r.lane_family || "—"}</td>
      <td class="num">${fmtNum(r.requests)}</td>
      <td class="num">${r.providers || 0}</td>
      <td class="num">${fmtUSD(r.cost_usd || 0)}</td>
      <td class="num">${fmtNum(r.cooldown_requests)}</td>
      <td class="num">${fmtNum(r.degraded_requests)}</td>
    </tr>`).join("");
  return `<table>${head}${body}</table>`;
}

function renderSpark(hourly) {
  const svg = document.getElementById("spark");
  const emptyEl = document.getElementById("spark-empty");
  const line = svg.querySelector("path.line");
  const area = svg.querySelector("path.area");
  if (!hourly || !hourly.length) {
    line.setAttribute("d", ""); area.setAttribute("d", "");
    emptyEl.style.display = "";
    return;
  }
  emptyEl.style.display = "none";
  const W = 600, H = 60, PAD = 2;
  const xs = hourly.map(r => r.hour_offset);
  const ys = hourly.map(r => r.requests || 0);
  const xmin = Math.min(...xs), xmax = Math.max(...xs);
  const ymax = Math.max(1, ...ys);
  const sx = x => {
    if (xmax === xmin) return W / 2;
    return PAD + (x - xmin) * (W - 2 * PAD) / (xmax - xmin);
  };
  const sy = y => H - PAD - y * (H - 2 * PAD) / ymax;
  const pts = hourly.map(r => `${sx(r.hour_offset).toFixed(1)},${sy(r.requests || 0).toFixed(1)}`);
  line.setAttribute("d", "M " + pts.join(" L "));
  area.setAttribute("d", "M " + pts[0]
    + " L " + pts.slice(1).join(" L ")
    + ` L ${sx(xmax).toFixed(1)},${H} L ${sx(xmin).toFixed(1)},${H} Z`);
}

function renderTotals(totals) {
  document.getElementById("t-req").textContent  = fmtNum(totals.total_requests || 0);
  document.getElementById("t-fail").textContent = fmtNum(totals.total_failures || 0);
  const tok = (totals.total_prompt_tokens || 0) + (totals.total_compl_tokens || 0);
  document.getElementById("t-tok").textContent  = fmtNum(tok);
  document.getElementById("t-cost").textContent = fmtUSD(totals.total_cost_usd || 0);
}

async function refresh() {
  const cockpit = document.getElementById("cockpit");
  cockpit.href = `${COCKPIT_URL}/providers/${encodeURIComponent(BRAND_SLUG)}`;

  try {
    const [quotasRes, clientsRes, routesRes, analyticsRes] = await Promise.all([
      fetch("/api/quotas"),
      fetch(`/api/quotas/${encodeURIComponent(BRAND_SLUG)}/clients`),
      fetch(`/api/quotas/${encodeURIComponent(BRAND_SLUG)}/routes`),
      fetch(`/api/quotas/${encodeURIComponent(BRAND_SLUG)}/analytics`),
    ]);

    if (clientsRes.status === 404) {
      document.getElementById("title").textContent = "Brand not found";
      document.getElementById("subtitle").innerHTML =
        `<code>${BRAND_SLUG}</code> has no active packages on this gate.`;
      document.getElementById("quota-body").innerHTML = "";
      document.getElementById("clients-body").innerHTML = "";
      document.getElementById("routes-body").innerHTML = "";
      return;
    }

    const quotas = await quotasRes.json();
    const clients = await clientsRes.json();
    const routes = await routesRes.json();
    const analytics = await analyticsRes.json();

    const statuses = (quotas.packages || []).filter(p => p.brand_slug === BRAND_SLUG);
    const brand = clients.brand || BRAND_SLUG;
    const identity = statuses.length ? statuses[0].identity : null;

    document.getElementById("title").textContent = brand;
    const providerList = (clients.providers || []).join(", ");
    document.getElementById("subtitle").textContent =
      `${statuses.length} active package${statuses.length === 1 ? "" : "s"} · providers: ${providerList || "—"}`;

    document.getElementById("quota-body").innerHTML =
      renderQuotaPanel(brand, identity, statuses);

    renderTotals(analytics.totals || {});
    renderSpark(analytics.hourly || []);
    document.getElementById("clients-body").innerHTML = renderClients(clients.clients);
    document.getElementById("routes-body").innerHTML = renderRoutes(routes.lane_families);
  } catch (e) {
    document.getElementById("subtitle").innerHTML =
      `<span class="err">Error: ${e.message}</span>`;
  }
}

loadPinSettings();
refresh();
setInterval(refresh, 60000);
</script>
</body>
</html>
"""


def _cockpit_base_url() -> str:
    """Resolve the Operator Cockpit base URL the widget links out to.

    Read order: ``FAIGATE_COCKPIT_URL`` env var → public default. Trailing
    slash is stripped so deep links compose cleanly (``${base}/providers/…``).
    """
    url = os.environ.get("FAIGATE_COCKPIT_URL") or "https://cockpit.fusionaize.ai"
    return url.rstrip("/")


@app.get("/dashboard/quotas", response_class=HTMLResponse)
async def dashboard_quotas(request: Request):
    """Self-contained quotas page. Polls /api/quotas every 60s.

    Honors ``dashboard.quotas.default_view`` from config.yaml:

      - ``"overview"`` — render the grid (default).
      - ``"brand:<slug>"`` — 302 to ``/dashboard/quotas/<slug>``.
      - ``"cockpit"`` — 302 to the Operator Cockpit.

    ``?view=overview`` always forces the grid, so a pinned brand card
    can link back home without the redirect fighting the user.
    """
    override = (request.query_params.get("view") or "").strip().lower()
    if override == "overview":
        return HTMLResponse(_QUOTAS_DASHBOARD_HTML.replace("__COCKPIT_URL__", _cockpit_base_url()))

    from .dashboard_settings import get_settings

    try:
        settings = get_settings()
    except Exception as exc:  # noqa: BLE001 — never break the dashboard on a settings read
        logger.warning("dashboard_quotas: settings read failed, falling back to overview: %s", exc)
        settings = {"default_view": "overview", "pinned_brand_slug": ""}

    default_view = str(settings.get("default_view") or "overview")
    if default_view == "cockpit":
        return RedirectResponse(url=_cockpit_base_url(), status_code=302)
    if default_view.startswith("brand:"):
        slug = default_view[len("brand:") :]
        if slug:
            return RedirectResponse(url=f"/dashboard/quotas/{slug}", status_code=302)

    return HTMLResponse(_QUOTAS_DASHBOARD_HTML.replace("__COCKPIT_URL__", _cockpit_base_url()))


@app.get("/api/dashboard/settings")
async def api_dashboard_settings_get():
    """Read-only view of ``dashboard.quotas.*`` settings.

    Used by the overview HTML (to show "pinned" state on a card) and by
    the Gate Bar menubar app (to decide which page "Open Dashboard" should
    land on — but we let the server-side redirect do the work, so the
    Gate Bar just opens ``/dashboard/quotas`` without branching logic).
    """
    from .dashboard_settings import get_settings

    try:
        return get_settings()
    except Exception as exc:  # noqa: BLE001
        logger.warning("api_dashboard_settings_get failed: %s", exc)
        return {"default_view": "overview", "pinned_brand_slug": ""}


@app.post("/api/dashboard/settings")
async def api_dashboard_settings_post(request: Request):
    """Update ``dashboard.quotas.default_view``.

    Body (JSON): ``{"default_view": "overview" | "cockpit" | "brand:<slug>"}``.
    Returns the canonical settings dict after the write, or 400 on bad
    input. Config file writes go through an atomic rename; comments and
    key order in ``config.yaml`` are preserved via ruamel.yaml.
    """
    from .dashboard_settings import set_default_view, validate_default_view

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    if not isinstance(payload, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)

    raw_view = payload.get("default_view")
    if not isinstance(raw_view, str):
        return JSONResponse({"error": "default_view must be a string"}, status_code=400)

    try:
        validate_default_view(raw_view)
    except ValueError:
        # Don't echo the raw exception text — it may contain user-supplied
        # fragments that a future refactor could forward to a templated
        # error page. Keep the surface message static; the real cause is
        # knowable from the client (it just sent the value).
        return JSONResponse({"error": "default_view is not a valid view identifier"}, status_code=400)

    try:
        return set_default_view(raw_view)
    except FileNotFoundError:
        logger.exception("api_dashboard_settings_post: config.yaml missing")
        return JSONResponse({"error": "config.yaml not found"}, status_code=500)
    except Exception:  # noqa: BLE001
        logger.exception("api_dashboard_settings_post: write failed")
        return JSONResponse({"error": "write failed"}, status_code=500)


def _brand_context(brand_slug: str) -> dict[str, Any] | None:
    """Resolve a ``brand_slug`` to the runtime providers feeding it.

    Returns ``None`` when the brand is unknown or has no active packages on
    this machine — the endpoints then 404 rather than silently returning
    empty payloads, so the widget can distinguish "typo in URL" from
    "brand exists but no traffic yet".

    The returned dict has:
      - ``brand``: display name (e.g. ``"Claude"``)
      - ``brand_slug``: echoed back for the client
      - ``providers``: sorted list of ``provider_id`` strings feeding this
        brand (the ``requests.provider`` column values to filter on)
      - ``packages``: the list of active package dicts (for the detail
        header — package names, tiers, pace markers)
    """
    from .provider_catalog import get_packages_catalog
    from .quota_tracker import _derive_brand, _slugify_brand

    slug = (brand_slug or "").strip().lower()
    if not slug:
        return None

    try:
        raw_packages = get_packages_catalog() or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("get_packages_catalog failed in _brand_context: %s", exc)
        raw_packages = {}

    filtered_packages, _ = _filter_packages_by_credentials(raw_packages)

    providers: set[str] = set()
    packages: list[dict[str, Any]] = []
    brand_name = ""
    for pkg in filtered_packages.values():
        pkg_brand = str(pkg.get("brand") or _derive_brand(pkg.get("provider_group") or ""))
        pkg_slug = str(pkg.get("brand_slug") or _slugify_brand(pkg_brand))
        if pkg_slug != slug:
            continue
        if not brand_name:
            brand_name = pkg_brand
        pid = str(pkg.get("provider_id") or "").strip()
        if pid:
            providers.add(pid)
        packages.append(pkg)

    if not packages:
        return None

    return {
        "brand": brand_name or slug.title(),
        "brand_slug": slug,
        "providers": sorted(providers),
        "packages": packages,
    }


@app.get("/api/quotas/{brand_slug}/clients")
async def api_quota_brand_clients(brand_slug: str):
    """Clients (profile + tag) that hit this brand's providers.

    Read-only aggregation over the SQLite ``requests`` table, scoped to the
    providers feeding the given brand. Used by the per-brand detail view
    (``/dashboard/quotas/<slug>``). Returns ``404`` when the brand has no
    active packages — consistent with the widget's "active-first" story.
    """
    ctx = _brand_context(brand_slug)
    if ctx is None:
        return JSONResponse({"error": {"message": "Unknown brand"}}, status_code=404)

    if not ctx["providers"]:
        return {
            "brand": ctx["brand"],
            "brand_slug": ctx["brand_slug"],
            "providers": [],
            "clients": [],
            "client_totals": [],
        }

    filters = {"providers": ctx["providers"]}
    return {
        "brand": ctx["brand"],
        "brand_slug": ctx["brand_slug"],
        "providers": ctx["providers"],
        "clients": _metrics.get_client_breakdown(**filters),
        "client_totals": _metrics.get_client_totals(**filters),
    }


@app.get("/api/quotas/{brand_slug}/routes")
async def api_quota_brand_routes(brand_slug: str):
    """Lane-family + routing breakdown for a brand's providers.

    Feeds the "Routes" panel in the per-brand detail view. Mirrors the shape
    of ``/api/stats.routing`` / ``.lane_families`` but scoped to a single
    brand so the widget can render a focused table without client-side
    filtering.
    """
    ctx = _brand_context(brand_slug)
    if ctx is None:
        return JSONResponse({"error": {"message": "Unknown brand"}}, status_code=404)

    if not ctx["providers"]:
        return {
            "brand": ctx["brand"],
            "brand_slug": ctx["brand_slug"],
            "providers": [],
            "lane_families": [],
            "routing": [],
            "selection_paths": [],
        }

    filters = {"providers": ctx["providers"]}
    return {
        "brand": ctx["brand"],
        "brand_slug": ctx["brand_slug"],
        "providers": ctx["providers"],
        "lane_families": _metrics.get_lane_family_breakdown(**filters),
        "routing": _metrics.get_routing_breakdown(**filters),
        "selection_paths": _metrics.get_selection_path_breakdown(**filters),
    }


@app.get("/api/quotas/{brand_slug}/analytics")
async def api_quota_brand_analytics(brand_slug: str, hours: int = 24, days: int = 14):
    """Time-series + totals for a brand's providers.

    Returns ``totals``, ``providers`` (per-provider summary), ``hourly``
    (last N hours), and ``daily`` (last N days) — enough for the detail
    view's sparkline + the single-number summary cards. Defaults cover a
    2-week window so most operators see a meaningful chart on first load.
    """
    ctx = _brand_context(brand_slug)
    if ctx is None:
        return JSONResponse({"error": {"message": "Unknown brand"}}, status_code=404)

    # Clamp to sane ranges so a typo can't hammer the DB with a 100-year
    # scan. These are pulled straight from the widget's controls, so the
    # upper bounds match the UI options we expose.
    hours = max(1, min(int(hours or 24), 24 * 7))
    days = max(1, min(int(days or 14), 90))

    if not ctx["providers"]:
        return {
            "brand": ctx["brand"],
            "brand_slug": ctx["brand_slug"],
            "providers": [],
            "totals": {},
            "provider_summary": [],
            "hourly": [],
            "daily": [],
        }

    filters = {"providers": ctx["providers"]}
    return {
        "brand": ctx["brand"],
        "brand_slug": ctx["brand_slug"],
        "providers": ctx["providers"],
        "totals": _metrics.get_totals(**filters),
        "provider_summary": _metrics.get_provider_summary(**filters),
        "hourly": _metrics.get_hourly_series(hours, **filters),
        "daily": _metrics.get_daily_totals(days, **filters),
    }


@app.get("/dashboard/quotas/{brand_slug}", response_class=HTMLResponse)
async def dashboard_quota_brand(brand_slug: str):
    """Per-brand detail view — single-brand quota card + clients + routes + analytics.

    Renders the same shell for every brand; JS pulls the four data sources
    (``/api/quotas``, ``/api/quotas/<slug>/{clients,routes,analytics}``) on
    load and every 60s. Unknown-brand 404s are handled client-side by
    showing the "Back to overview" link.
    """
    slug = (brand_slug or "").strip().lower()
    # Strict whitelist: the slug is spliced into an HTML template below via
    # str.replace, so anything outside this grammar would be a reflected-XSS
    # vector. Valid catalog slugs (claude/codex/gemini/…) all fit.
    if not slug or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug):
        return JSONResponse({"error": {"message": "Unknown brand"}}, status_code=404)
    # Belt-and-suspenders: even though the regex above already guarantees the
    # slug is safe, run it through html.escape so CodeQL's taint tracker
    # (which doesn't recognise arbitrary regex sanitisers) can prove it.
    safe_slug = html_lib.escape(slug, quote=True)
    html = _QUOTAS_BRAND_DETAIL_HTML
    html = html.replace("__COCKPIT_URL__", _cockpit_base_url())
    html = html.replace("__BRAND_SLUG__", safe_slug)
    return html


@app.get("/dashboard/assets/{asset_kind}/{asset_name:path}")
async def dashboard_asset(asset_kind: str, asset_name: str):
    """Serve packaged dashboard assets such as fonts."""
    safe_kind = asset_kind.strip()
    if safe_kind not in {"brand", "fonts"}:
        return JSONResponse({"error": {"message": "Asset kind not found"}}, status_code=404)
    asset_path = (_DASHBOARD_ASSETS_DIR / safe_kind / asset_name).resolve()
    try:
        asset_path.relative_to((_DASHBOARD_ASSETS_DIR / safe_kind).resolve())
    except ValueError:
        return JSONResponse({"error": {"message": "Asset path is invalid"}}, status_code=404)
    if not asset_path.is_file():
        return JSONResponse({"error": {"message": "Asset not found"}}, status_code=404)
    media_type, _ = mimetypes.guess_type(str(asset_path))
    return FileResponse(asset_path, media_type=media_type)


# ── Main completion endpoint ───────────────────────────────────


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    """
    OpenAI-compatible chat completion endpoint.

    If model is "auto" or omitted: routes through the 3-layer engine.
    If model matches a provider name: routes directly to that provider.
    """
    try:
        body = await _read_json_body(request, operation="Chat completions")
    except PayloadTooLargeError as exc:
        return _payload_too_large_response(
            "Chat completion request is too large",
            exc=exc,
            model_id=getattr(exc, "model_id", None),
        )
    except ValueError as exc:
        return _invalid_request_response("Invalid chat completion request", exc=exc)

    headers = _collect_routing_headers(request)
    requested_model_id = str(body.get("model", "auto") or "auto")
    if not _is_known_model_identity(requested_model_id, _config):
        return _client_error_response(
            f"Model '{requested_model_id}' not found",
            error_type="model_not_found",
            status_code=404,
        )

    try:
        execution = await _execute_chat_completion_body(body, headers)
    except HookExecutionError as exc:
        return _request_hook_error_response(exc)

    if isinstance(execution, _ChatExecutionFailure):
        return JSONResponse(execution.body, status_code=execution.status_code)

    circuit_state = (
        str(breaker_registry.get(execution.provider_name).state)
        if breaker_registry.get(execution.provider_name)
        else "unknown"
    )

    if execution.stream:
        return StreamingResponse(
            _safe_openai_sse_stream(
                execution.result,
                provider_name=execution.provider_name,
                trace_id=execution.trace_id,
                record_on_finish=execution.record_on_finish,
            ),
            media_type="text/event-stream",
            headers={
                "X-faigate-Provider": execution.provider_name,
                "X-faigate-Profile": execution.client_profile,
                "X-faigate-Circuit": circuit_state,
                "X-faigate-Hooks": ",".join(execution.hook_state.applied_hooks),
                "X-faigate-Hook-Errors": str(len(execution.hook_state.errors)),
                "x-faigate-trace-id": execution.trace_id or str(uuid.uuid4()),
            },
        )

    resp = JSONResponse(execution.result)
    resp.headers["X-faigate-Provider"] = execution.provider_name
    resp.headers["X-faigate-Profile"] = execution.client_profile
    resp.headers["X-faigate-Circuit"] = circuit_state
    if execution.resolved_mode:
        resp.headers["X-faigate-Mode"] = execution.resolved_mode
    if execution.resolved_shortcut:
        resp.headers["X-faigate-Shortcut"] = execution.resolved_shortcut
    resp.headers["X-faigate-Layer"] = execution.decision.layer
    resp.headers["X-faigate-Rule"] = _header_safe(execution.decision.rule_name)
    resp.headers["X-faigate-Hooks"] = ",".join(execution.hook_state.applied_hooks)
    resp.headers["X-faigate-Hook-Errors"] = str(len(execution.hook_state.errors))
    resp.headers["x-faigate-trace-id"] = execution.trace_id or str(uuid.uuid4())
    return resp


@app.post("/v1/messages")
async def anthropic_messages(request: Request):
    """Anthropic-compatible messages endpoint, kept intentionally small for v1."""

    if not _anthropic_bridge_surface_enabled():
        return _anthropic_error_response(
            "Anthropic bridge is disabled",
            error_type="not_found_error",
            status_code=404,
        )

    try:
        body = await _read_json_body(request, operation="Anthropic messages")
    except PayloadTooLargeError:
        return _anthropic_error_response(
            "Anthropic messages request is too large",
            error_type="request_too_large",
            status_code=413,
        )
    except ValueError:
        return _anthropic_error_response(
            "Invalid Anthropic messages request",
            error_type="invalid_request_error",
            status_code=400,
        )

    headers = _collect_anthropic_bridge_headers(request)
    try:
        wire_request = parse_anthropic_messages_request(body)
        canonical_request = anthropic_request_to_canonical(wire_request, headers=headers)
        canonical_request = _resolve_anthropic_requested_model(canonical_request)
        execution = await _execute_chat_completion_body(canonical_request.to_openai_body(), headers)
    except AnthropicBridgeError as exc:
        return _anthropic_error_response(
            str(exc),
            error_type="invalid_request_error",
            status_code=400,
        )
    except HookExecutionError as exc:
        logger.warning("Anthropic bridge request hook processing failed: %s", exc)
        return _anthropic_error_response(
            "Request hook processing failed",
            error_type="request_hook_error",
            status_code=500,
        )

    if isinstance(execution, _ChatExecutionFailure):
        message = str(execution.body.get("error", {}).get("message", "Anthropic bridge request failed"))
        raw_error_type = str(execution.body.get("error", {}).get("type", "api_error"))
        return _anthropic_error_response(
            message,
            error_type=_anthropic_error_type_for_status(execution.status_code, raw_error_type),
            status_code=execution.status_code,
        )

    bridge_headers = _anthropic_bridge_response_headers(
        source=str(canonical_request.metadata.get("source") or "claude-code"),
        requested_model=str(canonical_request.metadata.get("requested_model_original") or wire_request.model),
        resolved_model=str(canonical_request.requested_model or wire_request.model),
        anthropic_version=str(headers.get("anthropic-version") or "") or None,
        anthropic_beta=str(headers.get("anthropic-beta") or "") or None,
    )

    if execution.stream:
        return StreamingResponse(
            openai_sse_to_anthropic(
                _safe_openai_sse_stream(
                    execution.result,
                    provider_name=execution.provider_name,
                    trace_id=execution.trace_id,
                    record_on_finish=execution.record_on_finish,
                ),
                requested_model=str(canonical_request.metadata.get("requested_model_original") or wire_request.model),
                resolved_model=str(canonical_request.requested_model or wire_request.model),
            ),
            media_type="text/event-stream",
            headers={
                "X-faigate-Provider": execution.provider_name,
                "X-faigate-Profile": execution.client_profile,
                "X-faigate-Layer": execution.decision.layer,
                "X-faigate-Rule": _header_safe(execution.decision.rule_name),
                "X-faigate-Hooks": ",".join(execution.hook_state.applied_hooks),
                "X-faigate-Hook-Errors": str(len(execution.hook_state.errors)),
                "x-faigate-trace-id": execution.trace_id or str(uuid.uuid4()),
                **bridge_headers,
            },
        )
    if not isinstance(execution.result, dict):
        return _anthropic_error_response(
            "Anthropic bridge returned an unsupported upstream response shape",
            error_type="api_error",
            status_code=502,
        )

    canonical_response = _openai_result_to_canonical_response(execution.result)
    response = JSONResponse(
        asdict(
            canonical_response_to_anthropic(
                canonical_response,
                requested_model=canonical_request.requested_model,
            )
        )
    )
    response.headers["X-faigate-Provider"] = execution.provider_name
    response.headers["X-faigate-Profile"] = execution.client_profile
    response.headers["X-faigate-Layer"] = execution.decision.layer
    response.headers["X-faigate-Rule"] = _header_safe(execution.decision.rule_name)
    response.headers["X-faigate-Hooks"] = ",".join(execution.hook_state.applied_hooks)
    response.headers["X-faigate-Hook-Errors"] = str(len(execution.hook_state.errors))
    response.headers["x-faigate-trace-id"] = execution.trace_id or str(uuid.uuid4())
    for key, value in bridge_headers.items():
        response.headers[key] = value
    return response


@app.post("/v1/messages/count_tokens")
async def anthropic_count_tokens(request: Request):
    """Anthropic-compatible token counting endpoint.

    v1 uses a deterministic local estimate. The JSON body stays compatible with
    Anthropic's minimal response shape, while headers make the approximation
    explicit.
    """

    if not _anthropic_bridge_surface_enabled():
        return _anthropic_error_response(
            "Anthropic bridge is disabled",
            error_type="not_found_error",
            status_code=404,
        )

    try:
        body = await _read_json_body(request, operation="Anthropic count_tokens")
    except PayloadTooLargeError:
        return _anthropic_error_response(
            "Anthropic count_tokens request is too large",
            error_type="request_too_large",
            status_code=413,
        )
    except ValueError:
        return _anthropic_error_response(
            "Invalid Anthropic count_tokens request",
            error_type="invalid_request_error",
            status_code=400,
        )

    headers = _collect_anthropic_bridge_headers(request)
    try:
        result, extra_headers = dispatch_anthropic_count_tokens(payload=body, headers=headers)
    except AnthropicBridgeError as exc:
        return _anthropic_error_response(
            str(exc),
            error_type="invalid_request_error",
            status_code=400,
        )
    bridge_headers = _anthropic_bridge_response_headers(
        source=str(headers.get("x-faigate-client") or "claude-code"),
        requested_model=str(body.get("model") or "unknown"),
        anthropic_version=str(headers.get("anthropic-version") or "") or None,
        anthropic_beta=str(headers.get("anthropic-beta") or "") or None,
    )
    return JSONResponse(asdict(result), headers={**extra_headers, **bridge_headers})


# ── CLI entry point ────────────────────────────────────────────


def main():
    """Run with: python -m faigate"""
    import uvicorn

    parser = argparse.ArgumentParser(
        prog="faigate",
        description="Run the fusionAIze Gate gateway service.",
    )
    parser.add_argument(
        "--config",
        help="Path to config.yaml. Also accepted via FAIGATE_CONFIG_FILE.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", help="Subcommands")
    cockpit_parser = subparsers.add_parser("cockpit", help="Launch terminal cockpit")
    cockpit_parser.add_argument(
        "--agent",
        nargs="?",
        const="health",
        choices=["health", "providers", "circuits", "stats", "routes"],
        help="Agent mode: output JSON for the given endpoint",
    )

    args = parser.parse_args()

    if args.command == "cockpit":
        from .cockpit_tui import agent_json_output, run_tui

        agent_value = getattr(args, "agent", None)
        if agent_value:
            agent_json_output(agent_value)
        else:
            run_tui()
        return

    if args.config:
        os.environ["FAIGATE_CONFIG_FILE"] = args.config

    config = load_config()
    uvicorn.run(
        "faigate.main:app",
        host=config.server.get("host", "127.0.0.1"),
        port=config.server.get("port", 8090),
        log_level=config.server.get("log_level", "info"),
        reload=False,
    )


# ── Dashboard HTML ─────────────────────────────────────────────


def _inline_asset_hash(tag_name: str, html: str) -> str:
    """Return the CSP hash token for one inline dashboard asset."""
    match = re.search(rf"<{tag_name}>(.*?)</{tag_name}>", html, re.DOTALL)
    if not match:
        return ""
    digest = sha256(match.group(1).encode("utf-8")).digest()
    return f"'sha256-{b64encode(digest).decode('ascii')}'"


if __name__ == "__main__":
    main()


def _dashboard_csp() -> str:
    """Return the restrictive CSP for the built-in no-build dashboard."""
    style_hash = _inline_asset_hash("style", _DASHBOARD_HTML)
    script_hash = _inline_asset_hash("script", _DASHBOARD_HTML)
    return (
        "default-src 'self'; "
        f"style-src 'self' {style_hash}; "
        f"script-src 'self' {script_hash}; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>fusionAIze Gate</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{font-family:system-ui,-apple-system,sans-serif;background:#0a0a0f;color:#e0e0e0;padding:20px}
h1{font-size:1.4em;color:#7af;margin-bottom:4px}
.sub{color:#888;font-size:.85em}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:16px;flex-wrap:wrap}
.actions{display:flex;gap:8px;align-items:center}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:24px}
.card,.filters,.sect{background:#14141f;border:1px solid #222;border-radius:10px}
.card{padding:16px}
.card .label{font-size:.75em;color:#888;text-transform:uppercase;letter-spacing:.5px}
.card .value{font-size:1.8em;font-weight:700;color:#7af;margin-top:2px}
.card .value.cost{color:#5e5}
.card .value.err{color:#f66}
.card .detail{font-size:.75em;color:#666;margin-top:4px}
.filters{padding:14px 16px;margin-bottom:16px}
.filters h2,.sect h2{font-size:1em;color:#aaa;margin-bottom:10px}
.filters .summary{margin-top:8px;color:#7f8aa3;font-size:.8em}
.filters-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px}
label{display:flex;flex-direction:column;gap:6px;font-size:.75em;color:#888;text-transform:uppercase;letter-spacing:.5px}
input,select{background:#0f1117;color:#e0e0e0;border:1px solid #2a2d38;border-radius:8px;padding:8px 10px;font-size:.9em}
button{background:#222;color:#ddd;border:1px solid #333;border-radius:8px;padding:8px 12px;cursor:pointer;font-size:.85em}
button:hover{background:#2a2a3a}
.filters-actions{display:flex;gap:8px;margin-top:12px;flex-wrap:wrap}
.sect{padding:14px 16px;margin-bottom:16px}
table{width:100%;border-collapse:collapse;font-size:.85em}
th{text-align:left;padding:8px 10px;border-bottom:2px solid #333;color:#888;font-weight:600;text-transform:uppercase;font-size:.7em;letter-spacing:.5px}
td{padding:7px 10px;border-bottom:1px solid #1a1a2a;vertical-align:top}
tr:hover td{background:#1a1a2a}
.mono{font-family:'SF Mono',Consolas,monospace;font-size:.8em}
.tag{display:inline-block;padding:2px 8px;border-radius:999px;font-size:.72em;font-weight:600}
.tag-policy{background:#243247;color:#9fc3ff}
.tag-static{background:#2a2a4a;color:#99f}
.tag-heuristic{background:#203726;color:#9f9}
.tag-hook{background:#3b2c1d;color:#ffcf8a}
.tag-profile{background:#2a2140;color:#d5b3ff}
.tag-direct{background:#3a3a2a;color:#ff9}
.tag-fallback{background:#3a2222;color:#f99}
.tag-llm-classify{background:#1d3b3b;color:#9ff}
.tag-healthy{background:#203726;color:#9f9}
.tag-unhealthy{background:#3a2222;color:#f99}
.pill{display:inline-block;padding:2px 6px;border-radius:6px;background:#1c2230;color:#9db2d1;font-size:.72em}
#status{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.empty{color:#666;padding:8px 0}
.note{color:#666;font-size:.78em}
</style>
</head>
<body>
<div class="topbar">
  <div>
    <h1><span id="status"></span>fusionAIze Gate</h1>
    <div class="sub">Local AI Gateway Dashboard</div>
  </div>
  <div class="actions">
    <button type="button" onclick="applyFilters()">Apply Filters</button>
    <button type="button" onclick="resetFilters()">Clear</button>
    <button type="button" onclick="load()">Refresh</button>
    <span id="ago" class="mono note"></span>
  </div>
</div>

<div class="filters">
  <h2>Filters</h2>
  <div class="filters-grid">
    <label>Provider<input id="filter-provider" placeholder="local-worker"></label>
    <label>Modality
      <select id="filter-modality">
        <option value="">All modalities</option>
        <option value="chat">chat</option>
        <option value="image_generation">image_generation</option>
        <option value="image_editing">image_editing</option>
      </select>
    </label>
    <label>Client Profile<input id="filter-profile" placeholder="openclaw"></label>
    <label>Client Tag<input id="filter-client" placeholder="codex"></label>
    <label>Layer
      <select id="filter-layer">
        <option value="">All layers</option>
        <option value="policy">policy</option>
        <option value="static">static</option>
        <option value="heuristic">heuristic</option>
        <option value="hook">hook</option>
        <option value="profile">profile</option>
        <option value="llm-classify">llm-classify</option>
        <option value="fallback">fallback</option>
        <option value="direct">direct</option>
      </select>
    </label>
    <label>Status
      <select id="filter-success">
        <option value="">All</option>
        <option value="true">Success</option>
        <option value="false">Failure</option>
      </select>
    </label>
  </div>
  <div class="filters-actions">
    <span class="note">Filters apply to stats, traces, and recent requests.</span>
  </div>
  <div id="filter-summary" class="summary"></div>
</div>

<div class="grid" id="cards"></div>

<div class="sect">
  <h2>Provider Health</h2>
  <table id="health"><thead><tr>
    <th>Provider</th><th>Status</th><th>Contract</th><th>Tier</th><th>Capabilities</th><th>Context</th><th>Limits</th><th>Cache</th><th>Latency</th><th>Last Error</th>
  </tr></thead><tbody></tbody></table>
</div>

<div class="sect">
  <h2>Capability Coverage</h2>
  <table id="coverage"><thead><tr>
    <th>Capability</th><th>Healthy</th><th>Total</th><th>Healthy Providers</th><th>All Providers</th>
  </tr></thead><tbody></tbody></table>
</div>

<div class="sect">
  <h2>Client Totals</h2>
  <table id="client-totals"><thead><tr>
    <th>Profile</th><th>Client Tag</th><th>Requests</th><th>Failures</th><th>Success</th><th>Tokens</th><th>Cost</th><th>Cost / Request</th><th>Avg Latency</th><th>Modalities</th><th>Providers</th>
  </tr></thead><tbody></tbody></table>
</div>

<div class="sect">
  <h2>Client Breakdown</h2>
  <table id="clients"><thead><tr>
    <th>Modality</th><th>Profile</th><th>Client Tag</th><th>Provider</th><th>Layer</th><th>Requests</th><th>Failures</th><th>Success</th><th>Tokens</th><th>Cost</th><th>Cost / Request</th><th>Avg Latency</th>
  </tr></thead><tbody></tbody></table>
</div>

<div class="sect">
  <h2>Modality Breakdown</h2>
  <table id="modalities"><thead><tr>
    <th>Modality</th><th>Provider</th><th>Layer</th><th>Requests</th><th>Cost</th><th>Avg Latency</th>
  </tr></thead><tbody></tbody></table>
</div>

<div class="sect">
  <h2>Routing Rules</h2>
  <table id="routing"><thead><tr>
    <th>Layer</th><th>Rule</th><th>Provider</th><th>Requests</th><th>Cost</th><th>Avg Latency</th>
  </tr></thead><tbody></tbody></table>
</div>

<div class="sect">
  <h2>Operator Actions</h2>
  <table id="operators"><thead><tr>
    <th>Event</th><th>Action</th><th>Client</th><th>Status</th><th>Update Type</th><th>Eligible</th><th>Events</th>
  </tr></thead><tbody></tbody></table>
</div>

<div class="sect">
  <h2>Route Traces</h2>
  <table id="traces"><thead><tr>
    <th>Time</th><th>Provider</th><th>Profile</th><th>Client</th><th>Layer</th><th>Reason</th><th>Confidence</th><th>Attempts</th>
  </tr></thead><tbody></tbody></table>
</div>

<div class="sect">
  <h2>Recent Requests</h2>
  <table id="recent"><thead><tr>
    <th>Time</th><th>Provider</th><th>Layer</th><th>Rule</th><th>Tokens</th><th>Cost</th><th>Latency</th><th>Status</th>
  </tr></thead><tbody></tbody></table>
</div>

<script>
const $ = s => document.querySelector(s);
const fmt = (n,d=2) => n!=null ? Number(n).toLocaleString('en',{minimumFractionDigits:d,maximumFractionDigits:d}) : '—';
const fmtUsd = n => n!=null ? '$'+fmt(n,4) : '—';
const fmtTok = n => n!=null ? (n>=1e6?(n/1e6).toFixed(1)+'M':n>=1e3?(n/1e3).toFixed(1)+'K':''+n) : '0';
const fmtMs = n => n!=null ? fmt(n,0)+'ms' : '—';
const ago = ts => {if(!ts)return '—';const s=Date.now()/1000-ts;return s<60?Math.round(s)+'s ago':s<3600?Math.round(s/60)+'m ago':Math.round(s/3600)+'h ago';};
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',\"'\":'&#39;'}[ch]));
const layerTag = l => `<span class="tag tag-${esc((l||'unknown').toLowerCase())}">${esc(l||'unknown')}</span>`;
const statusTag = ok => ok ? '<span class="tag tag-healthy">healthy</span>' : '<span class="tag tag-unhealthy">unhealthy</span>';

function currentFilters(){
  const params = new URLSearchParams();
  const mapping = {
    provider: $('#filter-provider').value.trim(),
    modality: $('#filter-modality').value.trim(),
    client_profile: $('#filter-profile').value.trim(),
    client_tag: $('#filter-client').value.trim(),
    layer: $('#filter-layer').value.trim(),
    success: $('#filter-success').value.trim(),
  };
  Object.entries(mapping).forEach(([key, value]) => {
    if (value) params.set(key, value);
  });
  return params;
}

function syncFiltersFromUrl(){
  const params = new URLSearchParams(window.location.search);
  $('#filter-provider').value = params.get('provider') || '';
  $('#filter-modality').value = params.get('modality') || '';
  $('#filter-profile').value = params.get('client_profile') || '';
  $('#filter-client').value = params.get('client_tag') || '';
  $('#filter-layer').value = params.get('layer') || '';
  $('#filter-success').value = params.get('success') || '';
}

function describeFilters(params){
  const entries = [];
  for (const [key, value] of params.entries()){
    entries.push(`${key}=${value}`);
  }
  $('#filter-summary').textContent = entries.length
    ? `Active filters: ${entries.join(', ')}`
    : 'No active filters';
}

function persistFilters(params){
  const qs = params.toString();
  const next = qs ? `${window.location.pathname}?${qs}` : window.location.pathname;
  window.history.replaceState({}, '', next);
  describeFilters(params);
}

function applyFilters(){ load(); }

function resetFilters(){
  ['#filter-provider','#filter-modality','#filter-profile','#filter-client','#filter-layer','#filter-success'].forEach(sel => {
    $(sel).value = '';
  });
  load();
}

function emptyRow(colspan, label){
  return `<tr><td colspan="${colspan}" class="empty">${esc(label)}</td></tr>`;
}

function formatLimits(provider){
  const limits = provider?.limits || {};
  const parts = [];
  if (limits.max_input_tokens) parts.push(`in ${fmtTok(limits.max_input_tokens)}`);
  if (limits.max_output_tokens) parts.push(`out ${fmtTok(limits.max_output_tokens)}`);
  return parts.length ? esc(parts.join(' / ')) : '—';
}

function formatCapabilities(provider){
  const capabilities = Object.entries(provider?.capabilities || {})
    .filter(([, value]) => value === true)
    .map(([name]) => `<span class="pill">${esc(name)}</span>`);
  return capabilities.length ? capabilities.join(' ') : '—';
}

async function load(){
  try{
    const query = currentFilters();
    persistFilters(query);
    const queryStr = query.toString();
    const suffix = queryStr ? `?${queryStr}` : '';
    const [health, stats, traces, rec, update, inventory, operatorEvents] = await Promise.all([
      fetch('/health').then(r=>r.json()),
      fetch(`/api/stats${suffix}`).then(r=>r.json()),
      fetch(`/api/traces${suffix}${suffix ? '&' : '?'}limit=20`).then(r=>r.json()),
      fetch(`/api/recent${suffix}${suffix ? '&' : '?'}limit=20`).then(r=>r.json()),
      fetch('/api/update').then(r=>r.json()).catch(() => ({enabled:false,status:'unavailable'})),
      fetch('/api/providers').then(r=>r.json()),
      fetch('/api/operator-events?limit=20').then(r=>r.json()).catch(() => ({events: []})),
    ]);

    const totals = stats.totals || {};
    const providers = inventory.providers || Object.values(health.providers || {});
    const healthyProviders = (health.summary && health.summary.providers_healthy) || providers.filter(provider => provider.healthy).length;
    const unhealthyProviders = (health.summary && health.summary.providers_unhealthy) || (providers.length - healthyProviders);
    const modalityRows = stats.modalities || [];
    const topModality = modalityRows.length ? modalityRows[0].modality : '—';
    const capabilityCoverage = inventory.coverage || health.coverage || {};
    const coverageEntries = Object.entries(capabilityCoverage);
    $('#status').style.background = '#5e5';
    $('#ago').textContent = ago(totals.last_request);

    const operatorRows = stats.operator_actions || [];
    const clientTotalRows = stats.client_totals || [];
    const clientHighlights = stats.client_highlights || {};
    const latestOperatorEvent = (operatorEvents.events || [])[0] || null;
    const topClient = clientHighlights.top_requests || (clientTotalRows.length ? clientTotalRows[0] : null);
    const topTokenClient = clientHighlights.top_tokens || null;
    const topCostClient = clientHighlights.top_cost || null;
    const highestFailureClient = clientHighlights.highest_failure_rate || null;
    const slowestClient = clientHighlights.slowest_client || null;
    $('#cards').innerHTML = `
      <div class="card"><div class="label">Requests</div><div class="value">${fmtTok(totals.total_requests || 0)}</div></div>
      <div class="card"><div class="label">Cost</div><div class="value cost">${fmtUsd(totals.total_cost_usd || 0)}</div></div>
      <div class="card"><div class="label">Tokens</div><div class="value">${fmtTok((totals.total_prompt_tokens||0)+(totals.total_compl_tokens||0))}</div><div class="detail">${fmtTok(totals.total_prompt_tokens||0)} in / ${fmtTok(totals.total_compl_tokens||0)} out</div></div>
      <div class="card"><div class="label">Avg Latency</div><div class="value">${fmtMs(totals.avg_latency_ms || 0)}</div></div>
      <div class="card"><div class="label">Cache Hit Rate</div><div class="value cost">${fmt(totals.cache_hit_pct || 0,1)}%</div><div class="detail">${fmtTok(totals.total_cache_hit || 0)} hit / ${fmtTok(totals.total_cache_miss || 0)} miss</div></div>
      <div class="card"><div class="label">Failures</div><div class="value ${(totals.total_failures||0)>0?'err':''}">${totals.total_failures || 0}</div></div>
      <div class="card"><div class="label">Healthy Providers</div><div class="value">${healthyProviders}/${providers.length}</div><div class="detail">${unhealthyProviders} unhealthy</div></div>
      <div class="card"><div class="label">Capability Coverage</div><div class="value">${coverageEntries.length}</div><div class="detail">${coverageEntries.map(([name]) => name).slice(0,3).join(', ') || 'none'}</div></div>
      <div class="card"><div class="label">Top Modality</div><div class="value">${esc(topModality)}</div><div class="detail">${modalityRows.length} modality groups</div></div>
      <div class="card"><div class="label">Top Client</div><div class="value">${esc(topClient ? (topClient.client_tag || topClient.client_profile || 'generic') : '—')}</div><div class="detail">${topClient ? `${fmtTok(topClient.requests || 0)} requests / ${fmtTok(topClient.total_tokens || 0)} tokens` : 'No client traffic yet'}</div></div>
      <div class="card"><div class="label">Top Token Client</div><div class="value">${esc(topTokenClient ? (topTokenClient.client_tag || topTokenClient.client_profile || 'generic') : '—')}</div><div class="detail">${topTokenClient ? `${fmtTok(topTokenClient.total_tokens || 0)} tokens / ${fmtUsd(topTokenClient.cost_usd || 0)}` : 'No client token data yet'}</div></div>
      <div class="card"><div class="label">Top Cost Client</div><div class="value ${topCostClient && (topCostClient.cost_usd || 0) > 0 ? 'cost' : ''}">${esc(topCostClient ? (topCostClient.client_tag || topCostClient.client_profile || 'generic') : '—')}</div><div class="detail">${topCostClient ? `${fmtUsd(topCostClient.cost_usd || 0)} total / ${fmtUsd(topCostClient.cost_per_request_usd || 0)} per request` : 'No client cost data yet'}</div></div>
      <div class="card"><div class="label">Highest Failure Client</div><div class="value ${(highestFailureClient && (highestFailureClient.failures || 0) > 0) ? 'err' : ''}">${esc(highestFailureClient ? (highestFailureClient.client_tag || highestFailureClient.client_profile || 'generic') : '—')}</div><div class="detail">${highestFailureClient ? `${fmt(100 - (highestFailureClient.success_pct || 0), 1)}% fail / ${highestFailureClient.failures || 0} failures` : 'No client failures yet'}</div></div>
      <div class="card"><div class="label">Slowest Client</div><div class="value">${esc(slowestClient ? (slowestClient.client_tag || slowestClient.client_profile || 'generic') : '—')}</div><div class="detail">${slowestClient ? `${fmtMs(slowestClient.avg_latency_ms || 0)} avg / ${fmtTok(slowestClient.requests || 0)} requests` : 'No client latency data yet'}</div></div>
      <div class="card"><div class="label">Release Status</div><div class="value ${(update.alert_level === 'critical' || update.alert_level === 'warning') ? 'err' : update.update_available ? 'cost' : ''}">${esc(update.latest_version || update.current_version || 'n/a')}</div><div class="detail">${update.enabled ? (update.status === 'ok' ? `${esc(update.release_channel || 'stable')} / ${esc(update.update_type || 'current')} / ${esc(update.recommended_action || (update.update_available ? 'Upgrade recommended' : 'No action needed'))}${update.auto_update && update.auto_update.enabled ? ` / ring: ${esc(update.auto_update.rollout_ring || 'early')} / auto: ${esc(update.auto_update.eligible ? 'eligible' : (update.auto_update.blocked_reason || 'blocked'))}` : ''}` : esc(update.recommended_action || 'Update check unavailable')) : 'Update checks disabled'}</div></div>
      <div class="card"><div class="label">Operator Actions</div><div class="value">${fmtTok((operatorEvents.events || []).length)}</div><div class="detail">${latestOperatorEvent ? `${esc(latestOperatorEvent.action || 'update-check')} / ${esc(latestOperatorEvent.status || 'unknown')}` : 'No recent operator events'}</div></div>
    `;

    const providerRows = providers.map(provider => `<tr>
      <td><strong>${esc(provider.name)}</strong></td>
      <td>${statusTag(provider.healthy)}</td>
      <td>${esc(provider.contract || 'generic')}</td>
      <td>${esc(provider.tier || 'default')}</td>
      <td>${formatCapabilities(provider)}</td>
      <td class="mono">${provider.context_window ? fmtTok(provider.context_window) : '—'}</td>
      <td class="mono">${formatLimits(provider)}</td>
      <td><span class="pill">${esc((provider.cache && provider.cache.mode) || 'none')}</span></td>
      <td class="mono">${fmtMs(provider.avg_latency_ms)}</td>
      <td class="mono">${esc(provider.last_error || '—')}</td>
    </tr>`);
    $('#health tbody').innerHTML = providerRows.length ? providerRows.join('') : emptyRow(10, 'No provider health data');

    const coverageRows = coverageEntries.map(([capability, data]) => `<tr>
      <td><span class="pill">${esc(capability)}</span></td>
      <td>${data.healthy || 0}</td>
      <td>${data.total || 0}</td>
      <td class="mono">${esc((data.healthy_providers || []).join(', ') || '—')}</td>
      <td class="mono">${esc((data.providers || []).join(', ') || '—')}</td>
    </tr>`);
    $('#coverage tbody').innerHTML = coverageRows.length ? coverageRows.join('') : emptyRow(5, 'No capability coverage data');

    const clientTotalsRows = clientTotalRows.map(row => `<tr>
      <td>${esc(row.client_profile || 'generic')}</td>
      <td>${esc(row.client_tag || '—')}</td>
      <td>${row.requests}</td>
      <td>${row.failures || 0}</td>
      <td class="mono">${fmt(row.success_pct || 0, 1)}%</td>
      <td class="mono">${fmtTok(row.total_tokens || 0)}<div class="detail">${fmtTok(row.prompt_tokens || 0)} in / ${fmtTok(row.compl_tokens || 0)} out</div></td>
      <td class="mono">${fmtUsd(row.cost_usd)}</td>
      <td class="mono">${fmtUsd(row.cost_per_request_usd)}</td>
      <td class="mono">${fmtMs(row.avg_latency_ms)}</td>
      <td>${esc(row.modalities || '—')}</td>
      <td class="mono">${esc(row.providers || '—')}</td>
    </tr>`);
    $('#client-totals tbody').innerHTML = clientTotalsRows.length ? clientTotalsRows.join('') : emptyRow(11, 'No client totals for the current filter set');

    const clientRows = (stats.clients || []).map(row => `<tr>
      <td><span class="pill">${esc(row.modality || 'chat')}</span></td>
      <td>${esc(row.client_profile || 'generic')}</td>
      <td>${esc(row.client_tag || '—')}</td>
      <td>${esc(row.provider)}</td>
      <td>${layerTag(row.layer)}</td>
      <td>${row.requests}</td>
      <td>${row.failures || 0}</td>
      <td class="mono">${fmt(row.success_pct || 0, 1)}%</td>
      <td class="mono">${fmtTok(row.total_tokens || 0)}<div class="detail">${fmtTok(row.prompt_tokens || 0)} in / ${fmtTok(row.compl_tokens || 0)} out</div></td>
      <td class="mono">${fmtUsd(row.cost_usd)}</td>
      <td class="mono">${fmtUsd(row.cost_per_request_usd)}</td>
      <td class="mono">${fmtMs(row.avg_latency_ms)}</td>
    </tr>`);
    $('#clients tbody').innerHTML = clientRows.length ? clientRows.join('') : emptyRow(12, 'No client rows for the current filter set');

    const modalityRowsHtml = modalityRows.map(row => `<tr>
      <td><span class="pill">${esc(row.modality || 'chat')}</span></td>
      <td>${esc(row.provider)}</td>
      <td>${layerTag(row.layer)}</td>
      <td>${row.requests}</td>
      <td class="mono">${fmtUsd(row.cost_usd)}</td>
      <td class="mono">${fmtMs(row.avg_latency_ms)}</td>
    </tr>`);
    $('#modalities tbody').innerHTML = modalityRowsHtml.length ? modalityRowsHtml.join('') : emptyRow(6, 'No modality rows for the current filter set');

    const routingRows = (stats.routing || []).map(row => `<tr>
      <td>${layerTag(row.layer)}</td>
      <td class="mono">${esc(row.rule_name)}</td>
      <td>${esc(row.provider)}</td>
      <td>${row.requests}</td>
      <td class="mono">${fmtUsd(row.cost_usd)}</td>
      <td class="mono">${fmtMs(row.avg_latency_ms)}</td>
    </tr>`);
    $('#routing tbody').innerHTML = routingRows.length ? routingRows.join('') : emptyRow(6, 'No routing rows for the current filter set');

    const operatorBreakdownRows = operatorRows.map(row => `<tr>
      <td><span class="pill">${esc(row.event_type || 'update')}</span></td>
      <td>${esc(row.action || 'update-check')}</td>
      <td>${esc(row.client_tag || 'operator')}</td>
      <td>${esc(row.status || 'unknown')}</td>
      <td>${esc(row.update_type || '—')}</td>
      <td>${row.eligible ? '<span class="tag tag-healthy">yes</span>' : '<span class="tag tag-unhealthy">no</span>'}</td>
      <td>${row.events}</td>
    </tr>`);
    $('#operators tbody').innerHTML = operatorBreakdownRows.length ? operatorBreakdownRows.join('') : emptyRow(7, 'No operator events recorded yet');

    const traceRows = (traces.traces || []).map(row => `<tr>
      <td class="mono">${ago(row.timestamp)}</td>
      <td>${esc(row.provider)}</td>
      <td>${esc(row.client_profile || 'generic')} <span class="pill">${esc(row.modality || 'chat')}</span></td>
      <td>${esc(row.client_tag || '—')}</td>
      <td>${layerTag(row.layer)}</td>
      <td class="mono">${esc(row.decision_reason || row.rule_name)}</td>
      <td class="mono">${fmt(row.confidence || 0, 2)}</td>
      <td class="mono">${esc((row.attempt_order || []).join(' -> ') || '—')}</td>
    </tr>`);
    $('#traces tbody').innerHTML = traceRows.length ? traceRows.join('') : emptyRow(8, 'No traces for the current filter set');

    const recentRows = (rec.requests || []).map(row => `<tr>
      <td class="mono">${ago(row.timestamp)}</td>
      <td>${esc(row.provider)}</td>
      <td>${layerTag(row.layer)} <span class="pill">${esc(row.modality || 'chat')}</span></td>
      <td class="mono">${esc(row.rule_name)}</td>
      <td class="mono">${fmtTok((row.prompt_tok||0)+(row.compl_tok||0))}</td>
      <td class="mono">${fmtUsd(row.cost_usd)}</td>
      <td class="mono">${fmtMs(row.latency_ms)}</td>
      <td>${row.success ? 'yes' : 'no'}</td>
    </tr>`);
    $('#recent tbody').innerHTML = recentRows.length ? recentRows.join('') : emptyRow(8, 'No recent requests for the current filter set');
  }catch(e){
    $('#status').style.background = '#f66';
    $('#filter-summary').textContent = 'Failed to load dashboard data';
    console.error(e);
  }
}
syncFiltersFromUrl();
load();
setInterval(load, 30000);
</script>
</body></html>"""

# Keep the runtime wired to the extracted operator cockpit UI.
_DASHBOARD_HTML = DASHBOARD_HTML
