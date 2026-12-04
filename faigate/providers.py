"""Provider backends – unified async interface to LLM APIs."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .lane_registry import get_provider_transport_binding

# OAuthBackend is imported lazily in create_provider_backend() to avoid
# a circular import: oauth/backend.py imports ProviderBackend from this module.
OAuthBackend = None

logger = logging.getLogger("faigate.providers")
_UNRESOLVED_ENV_RE = re.compile(r"\$\{[^}]+}")

_CODEX_PLAN_TIER_CACHE: str | None = None


def _detect_codex_chatgpt_plan_tier() -> str:
    """Detect ChatGPT plan tier from ~/.codex/auth.json id_token.

    Returns 'pro', 'plus', 'free', or 'unknown'. Result is cached for the process
    lifetime so we never re-parse the JWT on every Codex request.
    """
    global _CODEX_PLAN_TIER_CACHE
    if _CODEX_PLAN_TIER_CACHE is not None:
        return _CODEX_PLAN_TIER_CACHE
    plan = "unknown"
    try:
        import base64
        import pathlib

        auth_path = pathlib.Path.home() / ".codex" / "auth.json"
        data = json.loads(auth_path.read_text(encoding="utf-8"))
        id_token = str(data.get("tokens", {}).get("id_token") or "")
        parts = id_token.split(".")
        if len(parts) >= 2:
            payload_b64 = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64))
            claim = payload.get("https://api.openai.com/auth", {}) or {}
            raw_plan = str(claim.get("chatgpt_plan_type") or "").strip().lower()
            if raw_plan:
                plan = raw_plan
    except Exception as exc:
        logger.debug("Codex plan-tier detection failed: %s", exc)
    _CODEX_PLAN_TIER_CACHE = plan
    return plan


_CLAUDE_5X_MODEL_RE = re.compile(r"^claude-.*-5-")
_SAMPLING_PARAMS = ("temperature", "top_p", "top_k")


def classify_runtime_issue(
    *,
    status: int,
    detail: str,
    fallback: Callable[[str], tuple[str, str]] | None = None,
) -> str:
    """Classify runtime failures without requiring a full ProviderBackend instance."""

    lowered = str(detail or "").lower()
    if status in {401, 403}:
        return "auth-invalid"
    if status == 429:
        if any(token in lowered for token in ("quota", "insufficient_quota", "billing", "credit")):
            return "quota-exhausted"
        return "rate-limited"
    if status == 404 and "model" in lowered:
        return "model-unavailable"
    if callable(fallback):
        return str(fallback(detail)[0])
    if status == 0:
        if "timeout" in lowered:
            return "timeout"
        if "connection error" in lowered:
            return "connection_error"
        return "transport_error"
    if 400 <= status < 500:
        return "upstream_client_error"
    if status >= 500:
        return "upstream_server_error"
    return "degraded"


def create_provider_backend(
    name: str,
    cfg: dict,
    *,
    addressable_names: Iterable[str] | None = None,
) -> ProviderBackend:
    """Create a provider backend instance, handling OAuth wrapping if needed.

    ``addressable_names`` is the set of provider keys the routing contract can
    address, computed by the runtime from the whole contract (see
    :func:`faigate.reachability.addressable_provider_names`). The readiness ladder
    reports ``not-addressable`` for a key outside that set.

    It must be the caller — the runtime that owns the full contract — that
    answers this, never the backend itself: a backend asking "can a request reach
    me?" while computing its own readiness would answer the question it is
    supposed to report.

    ``None`` (the default) means "no contract was supplied": the caller is not
    making an addressability claim, so the backend keeps the historical ready
    state instead of reporting every provider not-addressable.
    """
    backend_type = cfg.get("backend", "openai-compat")
    if backend_type == "oauth":
        try:
            from .oauth.backend import OAuthBackend as _OAuthBackend
        except ImportError as exc:
            raise ImportError(
                "OAuth backend requested but faigate.oauth.backend could not be imported. "
                "Make sure optional OAuth dependencies are installed."
            ) from exc
        backend: ProviderBackend = _OAuthBackend(name, cfg)
    else:
        backend = ProviderBackend(name, cfg)
    if addressable_names is not None:
        backend._addressable = str(name).strip() in {str(n).strip() for n in addressable_names}
    return backend


@dataclass
class ProviderHealth:
    """Tracks health state for a single provider."""

    name: str
    healthy: bool = True
    consecutive_failures: int = 0
    last_check: float = 0.0
    last_error: str = ""
    avg_latency_ms: float = 0.0
    _latencies: list[float] = field(default_factory=list)

    def record_success(self, latency_ms: float) -> None:
        self.healthy = True
        self.consecutive_failures = 0
        self.last_check = time.time()
        self.last_error = ""
        self._latencies.append(latency_ms)
        if len(self._latencies) > 20:
            self._latencies = self._latencies[-20:]
        self.avg_latency_ms = sum(self._latencies) / len(self._latencies)

    def record_failure(self, error: str, max_failures: int = 3) -> None:
        self.consecutive_failures += 1
        self.last_check = time.time()
        self.last_error = error
        if self.consecutive_failures >= max_failures:
            self.healthy = False
            logger.warning(
                "Provider %s marked unhealthy after %d failures: %s",
                self.name,
                self.consecutive_failures,
                error,
            )

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "healthy": self.healthy,
            "consecutive_failures": self.consecutive_failures,
            "avg_latency_ms": round(self.avg_latency_ms, 1),
            "last_error": self.last_error,
        }


class ProviderBackend:
    """Calls an OpenAI-compatible or Google GenAI endpoint."""

    def __init__(self, name: str, cfg: dict):
        self.name = name
        self.cfg = cfg  # stored for OAuthBackend._create_wrapped_backend()
        self.contract = cfg.get("contract", "generic")
        self.backend_type = cfg.get("backend", "openai-compat")
        self.base_url = cfg["base_url"].rstrip("/")
        self.api_key = cfg.get("api_key", "")
        self.model = cfg["model"]
        self.max_tokens = cfg.get("max_tokens", 8000)
        self.tier = cfg.get("tier", "default")
        self.capabilities = dict(cfg.get("capabilities", {}))
        self.context_window = cfg.get("context_window")
        # The catalog's evidence block for self.context_window, copied verbatim
        # (see _enrich_window_and_limits_from_catalog). None when the window came
        # from the operator config or when the catalog tagged it with no
        # recognised level — both mean "the catalog does not vouch for this".
        self.context_window_evidence: dict[str, Any] | None = None
        self.limits = dict(cfg.get("limits", {}))
        self._enrich_window_and_limits_from_catalog()
        self.cache = dict(cfg.get("cache", {}))
        self.image = dict(cfg.get("image", {}))
        self.lane = dict(cfg.get("lane", {}))
        self.default_extra_body = dict(cfg.get("extra_body", {}) or {})
        self.default_extra_headers = dict(cfg.get("extra_headers", {}) or {})
        self.omit_sampling_params = self._resolve_omit_sampling_params(cfg)
        self.transport = {
            **get_provider_transport_binding(
                name,
                backend=self.backend_type,
                contract=self.contract,
            ),
            **dict(cfg.get("transport", {})),
        }
        self.health = ProviderHealth(name=name)
        # Whether this provider name is an address a request can reach. The
        # runtime derives it from the whole routing contract and passes it to
        # create_provider_backend(); a bare ProviderBackend is treated as
        # addressable so direct construction keeps the historical ready state —
        # see create_provider_backend() and faigate.reachability.
        self._addressable: bool = True
        self._last_probe_strategy = ""
        self._last_probe_payload = ""
        self._last_probe_verified = False
        self._last_probe_model = ""

        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=10.0),
            limits=httpx.Limits(max_connections=20),
        )

    def _enrich_window_and_limits_from_catalog(self) -> None:
        """Backfill native context_window and max_input_tokens cap from the curated catalog.

        The catalog declaratively owns each provider's native context window
        (e.g. 1048576 for deepseek) and its uniform input cap (262144). Config
        normalisation leaves these fields absent when the operator does not
        declare them, so `/v1/models` and the 413 payload-too-large path would
        otherwise report nulls. This wires the catalog values into the backend
        object without touching provider_catalog.py or catalog.v1.json.

        Operator-declared values win; the catalog only fills gaps.

        The catalog tags each window with a ``context_evidence`` block whose
        ``level`` says how well the number is known (``confirmed`` /
        ``plausible`` / ``unconfirmed``). This method carries that level onto
        :attr:`context_window_evidence` so the display surfaces can say whether
        the number they print is a fact or an operating assumption. The level is
        copied, never re-derived: the catalog is the only judge of its own
        facts, and a second judgement here would be a second truth.

        ``context_window_evidence`` describes the *catalog* value. It stays
        ``None`` when the operator declared the window (the catalog was not
        consulted, so it has no opinion) and when the entry carries no
        recognised level (an untagged fact is unverified, never confirmed).
        """
        try:
            from .provider_catalog import get_provider_catalog_entry

            entry = get_provider_catalog_entry(self.name)
        except ImportError as exc:  # pragma: no cover - defensive import guard
            logger.debug("catalog window/limits enrich skipped for %s: %s", self.name, exc)
            return

        if not entry:
            return

        native_ctx = entry.get("context_window")
        if native_ctx is not None and not self.context_window:
            self.context_window = int(native_ctx)
            evidence = entry.get("context_evidence")
            if isinstance(evidence, dict) and evidence:
                self.context_window_evidence = dict(evidence)

        cat_limits = entry.get("limits") or {}
        cap = cat_limits.get("max_input_tokens")
        if cap is not None and "max_input_tokens" not in self.limits:
            self.limits = {**self.limits, "max_input_tokens": int(cap)}

    async def close(self) -> None:
        await self._client.aclose()

    def _transport_path(self, key: str, default: str = "") -> str:
        if key in self.transport:
            return str(self.transport.get(key, "") or "").strip()
        return str(default).strip()

    def _transport_url(self, path: str) -> str:
        cleaned = str(path or "").strip()
        if not cleaned:
            return self.base_url
        return f"{self.base_url}{cleaned}"

    def _authorization_headers(self, *, content_type: str | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        auth_mode = str(self.transport.get("auth_mode", "bearer") or "bearer").strip().lower()
        if auth_mode == "bearer" and self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if content_type:
            headers["Content-Type"] = content_type
        if "openrouter" in self.base_url:
            headers["HTTP-Referer"] = "https://faigate.local"
            headers["X-Title"] = "fusionAIze Gate"
        if self.default_extra_headers:
            headers.update(self.default_extra_headers)
        return headers

    def _uses_codex_responses_api(self) -> bool:
        """Return whether this provider targets the ChatGPT Codex responses API."""
        return str(self.transport.get("profile", "") or "").strip().lower() == "oauth-codex"

    def _flatten_text_content(self, content: Any) -> str:
        """Collapse OpenAI-style message content into plain text for upstreams."""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        parts.append(str(item.get("text") or ""))
                    elif item.get("type") == "input_text":
                        parts.append(str(item.get("text") or ""))
            return " ".join(part for part in parts if part).strip()
        return str(content or "")

    def _codex_effective_model(self, model: str) -> str:
        """Map Gate-facing Codex aliases onto currently accepted upstream models.

        The ChatGPT-auth Codex backend gates models by plan tier: Pro accounts may
        request `gpt-5-codex` directly; Plus accounts must request `gpt-5-codex-mini`;
        unknown/free accounts get the raw model name and let the upstream reject it
        explicitly (avoids hard-coding a wrong default that breaks paid users).
        """
        normalized = str(model or "").strip()
        if normalized == "gpt-5.4":
            plan = _detect_codex_chatgpt_plan_tier()
            if plan == "pro":
                return "gpt-5-codex"
            if plan == "plus":
                return "gpt-5-codex-mini"
            return normalized
        if normalized in {"gpt-5.3-codex-high", "gpt-5.3-codex-xhigh", "gpt-5.3-codex-low"}:
            return "gpt-5.3-codex"
        return normalized

    def _codex_reasoning_config(
        self,
        *,
        extra_body: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Translate Gate reasoning hints into the Codex responses schema."""
        source = {**self.default_extra_body, **dict(extra_body or {})}
        effort = str(source.get("reasoning_effort", "") or "").strip().lower()
        if not effort:
            return None
        effort_map = {
            "extra_high": "high",
            "xhigh": "high",
            "high": "high",
            "medium": "medium",
            "low": "low",
            "minimal": "low",
            "none": "low",
        }
        mapped = effort_map.get(effort)
        if not mapped:
            return None
        return {"effort": mapped}

    def _build_codex_request_body(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        stream: bool,
        tools: list[dict[str, Any]] | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a ChatGPT Codex responses payload from OpenAI-style messages."""
        instructions_parts: list[str] = []
        input_messages: list[dict[str, Any]] = []
        for msg in messages:
            role = str(msg.get("role", "user") or "user")
            text = self._flatten_text_content(msg.get("content"))
            tool_calls = list(msg.get("tool_calls") or [])
            if role == "system":
                if text:
                    instructions_parts.append(text)
                continue
            if role == "assistant" and not text and tool_calls:
                rendered_calls: list[str] = []
                for call in tool_calls:
                    fn = dict(call.get("function") or {})
                    name = str(fn.get("name") or call.get("name") or "tool")
                    arguments = str(fn.get("arguments") or call.get("arguments") or "").strip()
                    rendered_calls.append(f"{name}({arguments})" if arguments else name)
                if rendered_calls:
                    text = "Tool calls: " + "; ".join(rendered_calls)
            if role == "tool":
                tool_name = str(msg.get("name") or "tool")
                tool_call_id = str(msg.get("tool_call_id") or "").strip()
                label = f"Tool result ({tool_name})"
                if tool_call_id:
                    label = f"{label} [{tool_call_id}]"
                text = f"{label}:\n{text}" if text else label
                role = "user"
            elif role not in {"assistant", "developer", "user"}:
                role = "user"
            if not text:
                continue
            input_messages.append({"role": role, "content": text})

        body: dict[str, Any] = {
            "model": self._codex_effective_model(model),
            "instructions": "\n\n".join(instructions_parts),
            "input": input_messages,
            "store": False,
            "stream": True,
        }
        codex_tools = self._codex_tools(tools)
        if codex_tools:
            body["tools"] = codex_tools
        codex_tool_choice = self._codex_tool_choice(extra_body=extra_body)
        if codex_tool_choice not in (None, "", [], {}):
            body["tool_choice"] = codex_tool_choice
        reasoning = self._codex_reasoning_config(extra_body=extra_body)
        if reasoning:
            body["reasoning"] = reasoning
        return body

    def _codex_tools(self, tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        """Translate OpenAI chat tools into Codex responses tools."""
        if not tools:
            return []
        translated: list[dict[str, Any]] = []
        for tool in tools:
            if str(tool.get("type") or "") != "function":
                continue
            fn = dict(tool.get("function") or {})
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            entry: dict[str, Any] = {"type": "function", "name": name}
            description = str(fn.get("description") or "").strip()
            if description:
                entry["description"] = description
            parameters = fn.get("parameters")
            if isinstance(parameters, dict):
                entry["parameters"] = parameters
            translated.append(entry)
        return translated

    def _codex_tool_choice(self, *, extra_body: dict[str, Any] | None = None) -> Any:
        """Translate OpenAI chat tool_choice into Codex responses shape."""
        if not extra_body:
            return None
        choice = extra_body.get("tool_choice")
        if isinstance(choice, str):
            return choice
        if not isinstance(choice, dict):
            return None
        if str(choice.get("type") or "") != "function":
            return choice
        fn = dict(choice.get("function") or {})
        name = str(fn.get("name") or "").strip()
        if not name:
            return "auto"
        return {"type": "function", "name": name}

    def _iter_sse_events(self, payload: str) -> list[dict[str, Any]]:
        """Parse one completed SSE payload into JSON event objects."""
        events: list[dict[str, Any]] = []
        data_lines: list[str] = []
        for raw_line in payload.splitlines():
            line = raw_line.strip()
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
                continue
            if line:
                continue
            if not data_lines:
                continue
            data_blob = "\n".join(data_lines)
            data_lines = []
            try:
                event = json.loads(data_blob)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                events.append(event)
        if data_lines:
            try:
                event = json.loads("\n".join(data_lines))
            except json.JSONDecodeError:
                event = None
            if isinstance(event, dict):
                events.append(event)
        return events

    def _codex_completion_from_sse(
        self,
        payload: str,
        *,
        requested_model: str,
        latency_ms: float,
    ) -> dict[str, Any]:
        """Translate a completed Codex SSE transcript into one chat completion."""
        events = self._iter_sse_events(payload)
        response_meta: dict[str, Any] = {}
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for event in events:
            event_type = str(event.get("type", "") or "")
            if event_type == "response.output_text.delta":
                text_parts.append(str(event.get("delta") or ""))
            elif event_type == "response.output_text.done" and not text_parts:
                text_parts.append(str(event.get("text") or ""))
            elif event_type == "response.output_item.done":
                item = dict(event.get("item") or {})
                if str(item.get("type") or "") == "function_call":
                    tool_calls.append(
                        {
                            "id": str(item.get("call_id") or item.get("id") or ""),
                            "type": "function",
                            "function": {
                                "name": str(item.get("name") or ""),
                                "arguments": str(item.get("arguments") or "{}"),
                            },
                        }
                    )
            elif event_type == "response.completed":
                response_meta = dict(event.get("response") or {})

        usage = dict(response_meta.get("usage") or {})
        prompt_tokens = int(usage.get("input_tokens") or 0)
        completion_tokens = int(usage.get("output_tokens") or 0)
        total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
        content = "".join(text_parts).strip()

        finish_reason = "tool_calls" if tool_calls else "stop"
        effective_model = self._codex_effective_model(requested_model)
        return {
            "id": response_meta.get("id") or f"chatcmpl-{int(time.time() * 1000)}",
            "object": "chat.completion",
            "created": int(response_meta.get("created_at") or time.time()),
            "model": response_meta.get("model") or effective_model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": content,
                        **({"tool_calls": tool_calls} if tool_calls else {}),
                    },
                    "finish_reason": finish_reason,
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            },
            "_faigate": {
                "provider": self.name,
                "model": response_meta.get("model") or effective_model,
                "latency_ms": round(latency_ms, 1),
                "cache_hit_tokens": 0,
                "cache_miss_tokens": 0,
            },
        }

    def _openai_sse_chunk(self, payload: dict[str, Any]) -> bytes:
        """Encode one OpenAI-style SSE chunk."""
        return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()

    async def _stream_codex_response(
        self,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        *,
        requested_model: str,
        t0: float,
    ) -> AsyncIterator[bytes]:
        """Translate Codex responses SSE into OpenAI-compatible chat chunks."""
        async with self._client.stream("POST", url, json=body, headers=headers) as resp:
            if resp.status_code >= 400:
                error_text = await resp.aread()
                self.health.record_failure(f"HTTP {resp.status_code}")
                raise ProviderError(self.name, resp.status_code, error_text.decode()[:500])

            completion_id = f"chatcmpl-{int(time.time() * 1000)}"
            created = int(time.time())
            model_name = self._codex_effective_model(requested_model)
            emitted_role = False
            data_lines: list[str] = []
            saw_content = False
            saw_tool_calls = False

            async for raw_line in resp.aiter_lines():
                line = raw_line.strip()
                if line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                    continue
                if line:
                    continue
                if not data_lines:
                    continue
                payload_blob = "\n".join(data_lines)
                data_lines = []
                try:
                    event = json.loads(payload_blob)
                except json.JSONDecodeError:
                    continue

                event_type = str(event.get("type", "") or "")
                if event_type == "response.created":
                    response = dict(event.get("response") or {})
                    completion_id = str(response.get("id") or completion_id)
                    created = int(response.get("created_at") or created)
                    model_name = str(response.get("model") or model_name)
                    continue

                if event_type == "response.output_text.delta":
                    delta = str(event.get("delta") or "")
                    if not delta:
                        continue
                    if not emitted_role:
                        yield self._openai_sse_chunk(
                            {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": model_name,
                                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                            }
                        )
                        emitted_role = True
                    saw_content = True
                    self.health.record_success((time.time() - t0) * 1000)
                    yield self._openai_sse_chunk(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model_name,
                            "choices": [{"index": 0, "delta": {"content": delta}, "finish_reason": None}],
                        }
                    )
                    continue

                if event_type == "response.output_item.done":
                    item = dict(event.get("item") or {})
                    if str(item.get("type") or "") != "function_call":
                        continue
                    saw_tool_calls = True
                    if not emitted_role:
                        yield self._openai_sse_chunk(
                            {
                                "id": completion_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": model_name,
                                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                            }
                        )
                        emitted_role = True
                    yield self._openai_sse_chunk(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model_name,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": str(item.get("call_id") or item.get("id") or ""),
                                                "type": "function",
                                                "function": {
                                                    "name": str(item.get("name") or ""),
                                                    "arguments": str(item.get("arguments") or "{}"),
                                                },
                                            }
                                        ]
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        }
                    )
                    continue

                if event_type == "response.completed":
                    response = dict(event.get("response") or {})
                    completion_id = str(response.get("id") or completion_id)
                    model_name = str(response.get("model") or model_name)
                    finish_reason = "tool_calls" if saw_tool_calls else "stop"
                    for output_item in list(response.get("output") or []):
                        if str(dict(output_item).get("type") or "") == "function_call":
                            finish_reason = "tool_calls"
                            break
                    if not saw_content:
                        self.health.record_success((time.time() - t0) * 1000)
                    yield self._openai_sse_chunk(
                        {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": int(response.get("created_at") or created),
                            "model": model_name,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                        }
                    )
                    yield b"data: [DONE]\n\n"
                    return

            self.health.record_success((time.time() - t0) * 1000)
            yield self._openai_sse_chunk(
                {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model_name,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
            )
            yield b"data: [DONE]\n\n"

    def _classify_request_readiness_issue(self, detail: str) -> tuple[str, str]:
        lowered = str(detail or "").lower()
        if not lowered:
            return "degraded", "runtime reported an unspecified provider issue"
        if "quota" in lowered or "insufficient_quota" in lowered:
            return "quota-exhausted", "quota appears exhausted for this route"
        if "rate limit" in lowered or "429" in lowered:
            return "rate-limited", "rate-limit pressure is active on this route"
        if (
            "auth" in lowered
            or "unauthorized" in lowered
            or "forbidden" in lowered
            or "invalid api key" in lowered
            or "incorrect api key" in lowered
        ):
            return "auth-invalid", "authentication failed for this route"
        if "model" in lowered and ("unavailable" in lowered or "not found" in lowered):
            return "model-unavailable", "the configured model is not currently available"
        if "not found" in lowered or "unknown url" in lowered or "unsupported path" in lowered:
            return "endpoint-mismatch", "the configured endpoint path does not look compatible"
        if "timeout" in lowered:
            return "timeout", "upstream timed out recently"
        if "connection error" in lowered or "transport" in lowered:
            return "transport-error", "the route is reachable by config but not transport-ready"
        return "degraded", detail[:160]

    def _request_readiness_action(self, status: str) -> str:
        normalized = str(status or "").strip().lower()
        if normalized in {"ready", "ready-verified"}:
            return "route can carry live traffic"
        if normalized == "ready-compat":
            return "keep the route available, but revalidate it periodically"
        if normalized == "missing-key":
            return "add the missing API key before routing traffic here"
        if normalized == "unresolved-key":
            return "resolve the ${ENV_VAR} placeholder in the runtime environment"
        if normalized == "auth-invalid":
            return "rotate or fix the API key before retrying this route"
        if normalized == "endpoint-mismatch":
            return "review the configured base URL and transport paths for this route"
        if normalized == "model-unavailable":
            return "switch models or reroute within the same lane if possible"
        if normalized in {"quota-exhausted", "rate-limited"}:
            return "deprioritize this route until quota or rate pressure recovers"
        if normalized == "transport-error":
            return "treat this route as degraded until connectivity recovers"
        if normalized == "addressability-mismatch":
            return "the endpoint answered, but the responding model does not match the catalog entry"
        if normalized == "not-addressable":
            return (
                "no routing layer addresses this provider; add a static rule, "
                "a mode selector, or route its name explicitly"
            )
        return "inspect the last route error before relying on this provider"

    def _check_addressability(self) -> dict[str, Any] | None:
        """Check that the probe response model matches the catalog claim.

        Returns a readiness-style dict when the model mismatch means the catalog
        entry is not addressable at this endpoint. Returns None when the check
        passes, the catalog has no model claim, or there is no probe model to
        compare against.
        """
        observed = self._last_probe_model
        if not observed:
            return None

        try:
            from .provider_catalog import get_provider_catalog_entry
            from .reachability import model_is_concrete, reachability_model_matches

            entry = get_provider_catalog_entry(self.name)
        except ImportError:
            return None

        if not entry:
            return None

        claimed = str(entry.get("model") or "").strip()
        if not claimed or not model_is_concrete(claimed):
            return None

        if reachability_model_matches(entry, observed):
            return None

        return {
            "ready": False,
            "status": "addressability-mismatch",
            "reason": (
                f"the endpoint answered with model '{observed}', "
                f"but the catalog entry for '{self.name}' claims model '{claimed}'"
            ),
        }

    def _probe_payload_preview(self) -> str:
        payload_kind = str(self.transport.get("probe_payload_kind", "default") or "default")
        payload_text = str(self.transport.get("probe_payload_text", "ping") or "ping")
        payload_max_tokens = int(self.transport.get("probe_payload_max_tokens", 1) or 1)
        text_preview = payload_text if len(payload_text) <= 24 else payload_text[:21] + "..."
        return f"{payload_kind} | user='{text_preview}' | max_tokens={payload_max_tokens}"

    def _mark_probe_success(self, strategy: str, latency_ms: float, *, model: str = "") -> None:
        self._last_probe_strategy = strategy
        self._last_probe_payload = self._probe_payload_preview()
        self._last_probe_verified = True
        self._last_probe_model = str(model or "").strip()
        self.health.record_success(latency_ms)

    def _mark_probe_failure(self, detail: str) -> None:
        self._last_probe_verified = False
        self.health.record_failure(detail)

    async def _probe_via_models(self, *, timeout_seconds: float) -> bool:
        url = self._transport_url(self._transport_path("models_path", "/models"))
        headers = self._authorization_headers()
        t0 = time.time()
        resp = await self._client.get(url, headers=headers, timeout=timeout_seconds)
        latency = (time.time() - t0) * 1000
        if resp.status_code >= 400:
            raise ProviderError(self.name, resp.status_code, resp.text[:500])
        self._mark_probe_success("models", latency)
        return True

    def _build_chat_probe_body(self) -> dict[str, Any]:
        probe_text = str(self.transport.get("probe_payload_text", "ping") or "ping")
        return {
            "model": self.model,
            "messages": [{"role": "user", "content": probe_text}],
            "max_tokens": int(self.transport.get("probe_payload_max_tokens", 1) or 1),
            "stream": False,
        }

    async def _probe_via_chat(self, *, timeout_seconds: float) -> bool:
        url = self._transport_url(self._transport_path("chat_path", "/chat/completions"))
        headers = self._authorization_headers(content_type="application/json")
        body = self._build_chat_probe_body()
        t0 = time.time()
        resp = await self._client.post(url, json=body, headers=headers, timeout=timeout_seconds)
        latency = (time.time() - t0) * 1000
        if resp.status_code >= 400:
            raise ProviderError(self.name, resp.status_code, resp.text[:500])
        observed_model = ""
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                observed_model = str(payload.get("model") or "").strip()
        except (ValueError, TypeError, AttributeError):
            pass
        self._mark_probe_success("chat", latency, model=observed_model)
        return True

    def request_readiness(self) -> dict[str, Any]:
        """Return operator-facing request-readiness for one configured route."""
        requires_api_key = bool(self.transport.get("requires_api_key", True))
        probe_strategy = str(self.transport.get("probe_strategy", "models") or "models")
        probe_strategy = probe_strategy.replace("-", "_")
        compatibility = str(self.transport.get("compatibility", "native") or "native")
        profile = str(self.transport.get("profile", "") or "")
        billing_mode = str(self.transport.get("billing_mode", "") or "")
        probe_confidence = str(self.transport.get("probe_confidence", "medium") or "medium")
        quota_group = str(self.transport.get("quota_group", "") or "")
        quota_isolated = bool(self.transport.get("quota_isolated", False))
        notes = list(self.transport.get("notes", []) or [])
        verified_via = self._last_probe_strategy or ""
        probe_payload = self._last_probe_payload or self._probe_payload_preview()

        if requires_api_key and not self.api_key:
            status = "missing-key"
            return {
                "ready": False,
                "status": status,
                "reason": "provider is configured without an API key",
                "probe_strategy": probe_strategy,
                "compatibility": compatibility,
                "profile": profile,
                "billing_mode": billing_mode,
                "probe_confidence": probe_confidence,
                "quota_group": quota_group,
                "quota_isolated": quota_isolated,
                "notes": notes,
                "probe_payload": probe_payload,
                "verified_via": verified_via,
                "operator_hint": self._request_readiness_action(status),
            }
        if requires_api_key and _UNRESOLVED_ENV_RE.search(self.api_key or ""):
            status = "unresolved-key"
            return {
                "ready": False,
                "status": status,
                "reason": "provider still carries an unresolved ${ENV_VAR} placeholder",
                "probe_strategy": probe_strategy,
                "compatibility": compatibility,
                "profile": profile,
                "billing_mode": billing_mode,
                "probe_confidence": probe_confidence,
                "quota_group": quota_group,
                "quota_isolated": quota_isolated,
                "notes": notes,
                "probe_payload": probe_payload,
                "verified_via": verified_via,
                "operator_hint": self._request_readiness_action(status),
            }
        if self.health.last_error:
            status, reason = self._classify_request_readiness_issue(self.health.last_error)
            recovered = self.health.healthy and status == "degraded"
            final_status = "ready" if recovered else status
            return {
                "ready": recovered,
                "status": final_status,
                "reason": "route responded successfully" if recovered else reason,
                "probe_strategy": probe_strategy,
                "compatibility": compatibility,
                "profile": profile,
                "billing_mode": billing_mode,
                "probe_confidence": probe_confidence,
                "quota_group": quota_group,
                "quota_isolated": quota_isolated,
                "notes": notes,
                "probe_payload": probe_payload,
                "verified_via": verified_via,
                "operator_hint": self._request_readiness_action(final_status),
            }
        # Addressability gates every success state: a provider that has a key, a
        # clean transport record and even a passing probe may still be
        # unreachable if no routing rule can send a request to its name. It must
        # therefore be checked before the probe branch, or a probe would flip a
        # not-addressable provider to ready-verified. Naming it here keeps
        # 'ready' meaning "this route accepts requests", separate from the
        # key/endpoint failures above and stable regardless of probe order.
        if not self._addressable:
            return {
                "ready": False,
                "status": "not-addressable",
                "reason": f"provider '{self.name}' is configured but no routing layer addresses this provider name",
                "probe_strategy": probe_strategy,
                "compatibility": compatibility,
                "profile": profile,
                "billing_mode": billing_mode,
                "probe_confidence": probe_confidence,
                "quota_group": quota_group,
                "quota_isolated": quota_isolated,
                "notes": notes,
                "probe_payload": probe_payload,
                "verified_via": verified_via,
                "operator_hint": self._request_readiness_action("not-addressable"),
            }
        if self._last_probe_verified:
            addressability = self._check_addressability()
            if addressability:
                return {
                    **addressability,
                    "probe_strategy": probe_strategy,
                    "compatibility": compatibility,
                    "profile": profile,
                    "billing_mode": billing_mode,
                    "probe_confidence": "high",
                    "quota_group": quota_group,
                    "quota_isolated": quota_isolated,
                    "notes": notes,
                    "probe_payload": probe_payload,
                    "verified_via": verified_via or probe_strategy,
                    "operator_hint": self._request_readiness_action("addressability-mismatch"),
                }
            status = "ready-verified"
            return {
                "ready": True,
                "status": status,
                "reason": f"route passed a live {verified_via or probe_strategy} probe recently",
                "probe_strategy": probe_strategy,
                "compatibility": compatibility,
                "profile": profile,
                "billing_mode": billing_mode,
                "probe_confidence": "high",
                "quota_group": quota_group,
                "quota_isolated": quota_isolated,
                "notes": notes,
                "probe_payload": probe_payload,
                "verified_via": verified_via or probe_strategy,
                "operator_hint": self._request_readiness_action(status),
            }
        # Addressability is checked before the probe branch above.
        if compatibility != "native" and probe_confidence != "high":
            status = "ready-compat"
            return {
                "ready": True,
                "status": status,
                "reason": (
                    "route looks request-ready, but this transport profile is still based on "
                    f"{probe_confidence}-confidence compatibility assumptions"
                ),
                "probe_strategy": probe_strategy,
                "compatibility": compatibility,
                "profile": profile,
                "billing_mode": billing_mode,
                "probe_confidence": probe_confidence,
                "quota_group": quota_group,
                "quota_isolated": quota_isolated,
                "notes": notes,
                "probe_payload": probe_payload,
                "verified_via": verified_via,
                "operator_hint": self._request_readiness_action(status),
            }
        status = "ready"
        return {
            "ready": True,
            "status": status,
            "reason": "route looks request-ready from config and recent runtime state",
            "probe_strategy": probe_strategy,
            "compatibility": compatibility,
            "profile": profile,
            "billing_mode": billing_mode,
            "probe_confidence": probe_confidence,
            "quota_group": quota_group,
            "quota_isolated": quota_isolated,
            "notes": notes,
            "probe_payload": probe_payload,
            "verified_via": verified_via,
            "operator_hint": self._request_readiness_action(status),
        }

    def classify_runtime_issue(self, *, status: int, detail: str) -> str:
        """Classify one runtime failure into a readiness-style issue label."""

        return classify_runtime_issue(
            status=status,
            detail=detail,
            fallback=self._classify_request_readiness_issue,
        )

    async def probe_health(self, timeout_seconds: float = 10.0) -> bool:
        """Probe a provider without sending a completion request.

        For OpenAI-compatible providers this uses GET /models. For Google GenAI,
        which does not expose a compatible models listing here, probing is skipped.
        """
        if self.backend_type in ("google-genai", "google-codeassist"):
            return self.health.healthy
        strategy = str(self.transport.get("probe_strategy", "models") or "models").strip().lower()
        strategy = strategy.replace("-", "_")
        if strategy == "none":
            return self.health.healthy
        try:
            if strategy == "chat":
                return await self._probe_via_chat(timeout_seconds=timeout_seconds)
            if strategy == "models_or_chat":
                try:
                    return await self._probe_via_models(timeout_seconds=timeout_seconds)
                except ProviderError as exc:
                    status, _reason = self._classify_request_readiness_issue(exc.detail)
                    if status not in {"endpoint-mismatch", "model-unavailable", "degraded"}:
                        raise
                    return await self._probe_via_chat(timeout_seconds=timeout_seconds)
            if not self.transport.get("supports_models_probe", True):
                return self.health.healthy
            return await self._probe_via_models(timeout_seconds=timeout_seconds)
        except ProviderError as e:
            self._mark_probe_failure(f"Probe HTTP {e.status}: {e.detail}")
            return False
        except httpx.TimeoutException as e:
            self._mark_probe_failure(f"Probe timeout: {e}")
            return False
        except httpx.ConnectError as e:
            self._mark_probe_failure(f"Probe connection error: {e}")
            return False

    async def generate_image(
        self,
        prompt: str,
        *,
        model_override: str | None = None,
        n: int = 1,
        size: str | None = None,
        quality: str | None = None,
        response_format: str | None = None,
        style: str | None = None,
        background: str | None = None,
        user: str | None = None,
        extra_body: dict[str, Any] | None = None,
    ) -> dict:
        """Send an OpenAI-compatible image generation request."""
        if self.backend_type != "openai-compat":
            raise ProviderError(
                self.name,
                0,
                f"Image generation is not implemented for backend '{self.backend_type}'",
            )

        model = model_override or self.model
        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": n,
        }
        if size:
            body["size"] = size
        if quality:
            body["quality"] = quality
        if response_format:
            body["response_format"] = response_format
        if style:
            body["style"] = style
        if background:
            body["background"] = background
        if user:
            body["user"] = user
        if extra_body:
            body.update(extra_body)

        headers = self._authorization_headers(content_type="application/json")
        url = self._transport_url(self._transport_path("image_generation_path", "/images/generations"))
        t0 = time.time()

        try:
            resp = await self._client.post(url, json=body, headers=headers)
            latency = (time.time() - t0) * 1000

            if resp.status_code >= 400:
                error_text = resp.text[:500]
                self.health.record_failure(f"HTTP {resp.status_code}: {error_text}")
                raise ProviderError(self.name, resp.status_code, error_text)

            self.health.record_success(latency)
            data = resp.json()
            data["_faigate"] = {
                "provider": self.name,
                "model": model,
                "latency_ms": round(latency, 1),
                "modality": "image_generation",
            }
            return data

        except httpx.TimeoutException as e:
            self.health.record_failure(f"Timeout: {e}")
            raise ProviderError(self.name, 0, f"Timeout: {e}") from e
        except httpx.ConnectError as e:
            self.health.record_failure(f"Connection error: {e}")
            raise ProviderError(self.name, 0, f"Connection error: {e}") from e

    async def edit_image(
        self,
        prompt: str,
        *,
        image: dict[str, Any],
        mask: dict[str, Any] | None = None,
        model_override: str | None = None,
        n: int = 1,
        size: str | None = None,
        response_format: str | None = None,
        user: str | None = None,
        extra_fields: dict[str, Any] | None = None,
    ) -> dict:
        """Send an OpenAI-compatible image editing request."""
        if self.backend_type != "openai-compat":
            raise ProviderError(
                self.name,
                0,
                f"Image editing is not implemented for backend '{self.backend_type}'",
            )

        model = model_override or self.model
        data: dict[str, str] = {
            "model": model,
            "prompt": prompt,
            "n": str(n),
        }
        if size:
            data["size"] = size
        if response_format:
            data["response_format"] = response_format
        if user:
            data["user"] = user
        if extra_fields:
            for key, value in extra_fields.items():
                if value is None:
                    continue
                data[key] = str(value)

        files = [
            (
                "image",
                (
                    image["filename"],
                    image["content"],
                    image.get("content_type") or "application/octet-stream",
                ),
            )
        ]
        if mask:
            files.append(
                (
                    "mask",
                    (
                        mask["filename"],
                        mask["content"],
                        mask.get("content_type") or "application/octet-stream",
                    ),
                )
            )

        headers = self._authorization_headers()
        url = self._transport_url(self._transport_path("image_edit_path", "/images/edits"))
        t0 = time.time()

        try:
            resp = await self._client.post(url, data=data, files=files, headers=headers)
            latency = (time.time() - t0) * 1000

            if resp.status_code >= 400:
                error_text = resp.text[:500]
                self.health.record_failure(f"HTTP {resp.status_code}: {error_text}")
                raise ProviderError(self.name, resp.status_code, error_text)

            self.health.record_success(latency)
            data = resp.json()
            data["_faigate"] = {
                "provider": self.name,
                "model": model,
                "latency_ms": round(latency, 1),
                "modality": "image_editing",
            }
            return data

        except httpx.TimeoutException as e:
            self.health.record_failure(f"Timeout: {e}")
            raise ProviderError(self.name, 0, f"Timeout: {e}") from e
        except httpx.ConnectError as e:
            self.health.record_failure(f"Connection error: {e}")
            raise ProviderError(self.name, 0, f"Connection error: {e}") from e

    @staticmethod
    def _resolve_omit_sampling_params(cfg: dict) -> bool:
        """Decide whether sampling params (temperature, top_p, top_k) are dropped.

        An explicit ``omit_sampling_params`` boolean on the provider wins.
        Otherwise it defaults to True for ``backend: anthropic-compat`` models
        matching ``claude-*-5-*``, which reject ``temperature`` with HTTP 400.
        """
        explicit = cfg.get("omit_sampling_params")
        if isinstance(explicit, bool):
            return explicit
        if cfg.get("backend") != "anthropic-compat":
            return False
        return bool(_CLAUDE_5X_MODEL_RE.match(str(cfg.get("model", "")).lower()))

    # ── OpenAI-compatible completion ───────────────────────────

    async def complete(
        self,
        messages: list[dict],
        *,
        model_override: str | None = None,
        stream: bool = False,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        extra_body: dict | None = None,
    ) -> dict | AsyncIterator[bytes]:
        """Send a chat completion request. Returns the full JSON response."""

        model = model_override or self.model
        t0 = time.time()

        if self.backend_type == "google-genai":
            return await self._complete_google(
                messages,
                model=model,
                stream=stream,
                temperature=temperature,
                max_tokens=max_tokens,
            )

        if self.backend_type == "google-codeassist":
            return await self._complete_codeassist(
                messages,
                model=model,
                stream=stream,
                temperature=temperature,
                max_tokens=max_tokens,
            )

        if self._uses_codex_responses_api():
            body = self._build_codex_request_body(
                messages,
                model=model,
                stream=stream,
                tools=tools,
                extra_body=extra_body,
            )
            headers = self._authorization_headers(content_type="application/json")
            url = self._transport_url(self._transport_path("chat_path", "/chat/completions"))
            try:
                if stream:
                    return self._stream_codex_response(
                        url,
                        headers,
                        body,
                        requested_model=model,
                        t0=t0,
                    )

                resp = await self._client.post(url, json=body, headers=headers)
                latency = (time.time() - t0) * 1000
                if resp.status_code >= 400:
                    error_text = resp.text[:500]
                    self.health.record_failure(f"HTTP {resp.status_code}: {error_text}")
                    raise ProviderError(self.name, resp.status_code, error_text)

                self.health.record_success(latency)
                try:
                    from .quota_headers import record_response_headers

                    record_response_headers(self.name, dict(resp.headers))
                except Exception:  # noqa: BLE001
                    pass
                return self._codex_completion_from_sse(
                    resp.text,
                    requested_model=model,
                    latency_ms=latency,
                )
            except httpx.TimeoutException as e:
                self.health.record_failure(f"Timeout: {e}")
                raise ProviderError(self.name, 0, f"Timeout: {e}") from e
            except httpx.ConnectError as e:
                self.health.record_failure(f"Connection error: {e}")
                raise ProviderError(self.name, 0, f"Connection error: {e}") from e

        # OpenAI-compatible path (DeepSeek, OpenRouter, etc.)
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens or self.max_tokens,
        }
        if temperature is not None:
            body["temperature"] = temperature
        if tools:
            body["tools"] = tools
        if stream:
            body["stream"] = True

        # DeepSeek V4 thinking-mode safeguard. V4 requires `reasoning_content`
        # round-trip on assistant messages when thinking is active; clients that
        # don't track it (OpenCode, Codenomad, generic openai-compat) would break
        # on every follow-up turn with HTTP 400. Auto-disable thinking when prior
        # assistant turns lack reasoning_content so multi-turn keeps working,
        # while single-turn reasoning is still available. The DeepSeek V4 API
        # accepts an Anthropic-style ThinkingOptions struct, not a boolean —
        # `{"thinking": {"type": "disabled"}}`. Explicit overrides via provider
        # extra_body or request extra_body always win because they are merged
        # in after this auto-set.
        if self.lane.get("family") == "deepseek" and isinstance(messages, list):
            has_unreasoned_assistant = any(
                isinstance(m, dict) and m.get("role") == "assistant" and not m.get("reasoning_content")
                for m in messages
            )
            if has_unreasoned_assistant:
                body["thinking"] = {"type": "disabled"}

        if self.default_extra_body:
            body.update(self.default_extra_body)
        if extra_body:
            body.update(extra_body)
        if self.omit_sampling_params:
            for key in _SAMPLING_PARAMS:
                body.pop(key, None)

        headers = self._authorization_headers(content_type="application/json")
        url = self._transport_url(self._transport_path("chat_path", "/chat/completions"))

        try:
            if stream:
                return self._stream_response(url, headers, body, t0)

            resp = await self._client.post(url, json=body, headers=headers)
            latency = (time.time() - t0) * 1000

            if resp.status_code >= 400:
                error_text = resp.text[:500]
                self.health.record_failure(f"HTTP {resp.status_code}: {error_text}")
                raise ProviderError(self.name, resp.status_code, error_text)

            self.health.record_success(latency)
            data = resp.json()

            # Passive quota signal: mine rate-limit headers into the catalog.
            # No-op for providers without recognised headers; never raises.
            try:
                from .quota_headers import record_response_headers

                record_response_headers(self.name, dict(resp.headers))
            except Exception:  # noqa: BLE001 — observer must not break the request
                pass

            # Extract cache metrics from DeepSeek/OpenAI responses
            usage = data.get("usage", {})
            cache_hit = usage.get("prompt_cache_hit_tokens", 0)
            cache_miss = usage.get("prompt_cache_miss_tokens", 0)

            # Tag the response with routing metadata. The answering-model identity
            # must reflect the true upstream answerer, not the requested alias: prefer
            # the model echoed by the provider, falling back to the requested model only
            # when the upstream omits it (SW-CN-001 / SW-CN-002).
            data["_faigate"] = {
                "provider": self.name,
                "model": data.get("model") or model,
                "latency_ms": round(latency, 1),
                "cache_hit_tokens": cache_hit,
                "cache_miss_tokens": cache_miss,
            }
            return data

        except httpx.TimeoutException as e:
            self.health.record_failure(f"Timeout: {e}")
            raise ProviderError(self.name, 0, f"Timeout: {e}") from e
        except httpx.ConnectError as e:
            self.health.record_failure(f"Connection error: {e}")
            raise ProviderError(self.name, 0, f"Connection error: {e}") from e

    async def _stream_response(self, url: str, headers: dict, body: dict, t0: float) -> AsyncIterator[bytes]:
        """Yield SSE chunks for streaming responses."""
        async with self._client.stream("POST", url, json=body, headers=headers) as resp:
            if resp.status_code >= 400:
                error_text = await resp.aread()
                self.health.record_failure(f"HTTP {resp.status_code}")
                raise ProviderError(self.name, resp.status_code, error_text.decode()[:500])

            first_chunk = True
            try:
                async for line in resp.aiter_lines():
                    if first_chunk:
                        self.health.record_success((time.time() - t0) * 1000)
                        first_chunk = False
                    yield (line + "\n").encode()
            except httpx.HTTPError as e:
                self.health.record_failure(f"Stream error: {e}")
                raise ProviderError(self.name, 0, f"Stream error: {e}") from e
            except Exception as e:
                self.health.record_failure(f"Stream error: {e}")
                raise ProviderError(self.name, 0, f"Stream error: {e}") from e

    # ── Google GenAI path ──────────────────────────────────────

    async def _complete_google(
        self,
        messages: list[dict],
        model: str,
        stream: bool,
        temperature: float | None,
        max_tokens: int | None,
    ) -> dict:
        """Convert OpenAI format → Google GenAI format → back."""

        # Convert messages to Google format.
        # Google rejects payloads where parts[*].text is null/None, so we
        # coerce content=None (valid in OpenAI tool/assistant messages) → "".
        contents = []
        system_instruction = None
        for msg in messages:
            role = msg.get("role", "user")
            text = msg.get("content") or ""  # coerce None → ""
            if isinstance(text, list):
                # Multimodal content array → flatten to plain text for Gemini
                text = " ".join(part.get("text") or "" for part in text if isinstance(part, dict))
            if role == "system":
                system_instruction = text
            elif role == "assistant":
                contents.append({"role": "model", "parts": [{"text": text}]})
            else:
                contents.append({"role": "user", "parts": [{"text": text}]})

        body: dict[str, Any] = {"contents": contents}
        if system_instruction:
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}

        gen_config: dict[str, Any] = {}
        if max_tokens:
            gen_config["maxOutputTokens"] = max_tokens
        if temperature is not None:
            gen_config["temperature"] = temperature
        if gen_config:
            body["generationConfig"] = gen_config

        url = f"{self.base_url}/models/{model}:generateContent?key={self.api_key}"
        t0 = time.time()

        try:
            resp = await self._client.post(url, json=body)
            latency = (time.time() - t0) * 1000

            if resp.status_code >= 400:
                error_text = resp.text[:500]
                self.health.record_failure(f"HTTP {resp.status_code}: {error_text}")
                raise ProviderError(self.name, resp.status_code, error_text)

            self.health.record_success(latency)
            google_data = resp.json()

            # Convert Google response → OpenAI format
            return self._google_to_openai(google_data, model, latency)

        except httpx.TimeoutException as e:
            self.health.record_failure(f"Timeout: {e}")
            raise ProviderError(self.name, 0, f"Timeout: {e}") from e

    async def _complete_codeassist(
        self,
        messages: list[dict],
        model: str,
        stream: bool,
        temperature: float | None,
        max_tokens: int | None,
    ) -> dict:
        """Send a request to cloudcode-pa.googleapis.com/v1internal (Google Code Assist).

        This API wraps the standard Gemini request in {model, project, request: <gemini_body>}.
        The Bearer token is injected via Authorization header (set via OAuthBackend).
        Required config fields: base_url, project (google_project), model.
        """
        import uuid

        # Build Gemini-format contents from OpenAI messages
        contents = []
        system_instruction = None
        for msg in messages:
            role = msg.get("role", "user")
            text = msg.get("content") or ""
            if isinstance(text, list):
                text = " ".join(part.get("text") or "" for part in text if isinstance(part, dict))
            if role == "system":
                system_instruction = text
            elif role == "assistant":
                contents.append({"role": "model", "parts": [{"text": text}]})
            else:
                contents.append({"role": "user", "parts": [{"text": text}]})

        gemini_request: dict[str, Any] = {"contents": contents}
        if system_instruction:
            gemini_request["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        gen_config: dict[str, Any] = {}
        if max_tokens:
            gen_config["maxOutputTokens"] = max_tokens
        if temperature is not None:
            gen_config["temperature"] = temperature
        if gen_config:
            gemini_request["generationConfig"] = gen_config

        project = self.cfg.get("google_project", "")
        body = {
            "model": model,
            "project": project,
            "user_prompt_id": str(uuid.uuid4()),
            "request": gemini_request,
        }

        headers = self._authorization_headers(content_type="application/json")
        url = f"{self.base_url}:generateContent"
        t0 = time.time()

        try:
            resp = await self._client.post(url, json=body, headers=headers)
            latency = (time.time() - t0) * 1000

            if resp.status_code >= 400:
                error_text = resp.text[:500]
                self.health.record_failure(f"HTTP {resp.status_code}: {error_text}")
                raise ProviderError(self.name, resp.status_code, error_text)

            self.health.record_success(latency)
            # cloudcode-pa wraps response: {"response": <gemini_response>}
            outer = resp.json()
            google_data = outer.get("response", outer)
            return self._google_to_openai(google_data, model, latency)

        except httpx.TimeoutException as e:
            self.health.record_failure(f"Timeout: {e}")
            raise ProviderError(self.name, 0, f"Timeout: {e}") from e

    def _google_to_openai(self, data: dict, model: str, latency: float) -> dict:
        """Convert Google GenAI response to OpenAI chat completion format."""
        candidates = data.get("candidates", [{}])
        content = ""
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            content = "".join(p.get("text", "") for p in parts)

        usage_meta = data.get("usageMetadata", {})
        cached = usage_meta.get("cachedContentTokenCount", 0)

        return {
            "id": f"faigate-google-{int(time.time())}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": usage_meta.get("promptTokenCount", 0),
                "completion_tokens": usage_meta.get("candidatesTokenCount", 0),
                "total_tokens": usage_meta.get("totalTokenCount", 0),
            },
            "_faigate": {
                "provider": self.name,
                "model": model,
                "latency_ms": round(latency, 1),
                "cache_hit_tokens": cached,
                "cache_miss_tokens": max(0, usage_meta.get("promptTokenCount", 0) - cached),
            },
        }


class ProviderError(Exception):
    """Raised when a provider returns an error."""

    def __init__(self, provider: str, status: int, detail: str):
        self.provider = provider
        self.status = status
        self.detail = detail
        super().__init__(f"[{provider}] HTTP {status}: {detail}")
