"""Regression tests: Claude 5.x sampling params, request-error cooldowns, header encoding."""

import asyncio

from starlette.responses import JSONResponse

from faigate.adaptation import AdaptiveRouteState, RoutePressure
from faigate.main import _header_safe
from faigate.providers import ProviderBackend


def _cfg(**over):
    cfg = {
        "base_url": "https://api.anthropic.com/v1",
        "api_key": "k",
        "model": "claude-sonnet-5-5",
        "backend": "anthropic-compat",
    }
    cfg.update(over)
    return cfg


class _Resp:
    status_code = 200
    headers: dict = {}

    def json(self):
        return {"model": "m", "choices": [], "usage": {}}


def _sent_body(cfg, **kwargs):
    backend = ProviderBackend("p", cfg)
    captured = {}

    class _Client:
        async def post(self, url, json=None, headers=None):
            captured.update(json)
            return _Resp()

    backend._client = _Client()
    asyncio.run(backend.complete([{"role": "user", "content": "hi"}], **kwargs))
    return captured


def test_claude_5x_omits_temperature_by_default():
    body = _sent_body(_cfg(), temperature=0.2, extra_body={"top_p": 0.9})
    assert "temperature" not in body
    assert "top_p" not in body


def test_other_models_keep_temperature():
    assert _sent_body(_cfg(model="claude-sonnet-4-5"), temperature=0.2)["temperature"] == 0.2
    assert _sent_body(_cfg(backend="openai-compat", model="gpt-5-mini"), temperature=0.2)["temperature"] == 0.2


def test_omit_sampling_params_explicit_override():
    assert "temperature" not in _sent_body(
        _cfg(backend="openai-compat", model="x", omit_sampling_params=True), temperature=0.2
    )
    assert _sent_body(_cfg(omit_sampling_params=False), temperature=0.2)["temperature"] == 0.2


def test_request_rejected_400_does_not_cooldown():
    detail = '{"type":"invalid_request_error","message":"`temperature` is deprecated for this model."}'
    state = AdaptiveRouteState()
    state.record_failure("anthropic-sonnet", error=detail, status=400)
    snap = state.provider_snapshot("anthropic-sonnet")
    assert snap["last_issue_type"] == "request-rejected"
    assert snap["window_state"] == "clear"
    assert snap["request_blocked"] is False


def test_real_unavailability_still_cools_down():
    route = RoutePressure(provider_name="p")
    route.record_failure("model not found", status=404)
    assert route.to_dict()["window_state"] == "cooldown"
    route = RoutePressure(provider_name="p")
    route.record_failure("forbidden", status=403)
    assert route.to_dict()["last_issue_type"] == "auth-invalid"


def test_rule_name_header_is_latin1_safe():
    value = _header_safe("static/explicit-anthropic-sonnet→fallback")
    assert value == "static/explicit-anthropic-sonnet->fallback"
    resp = JSONResponse({})
    resp.headers["X-faigate-Rule"] = _header_safe("a→b é中")
    resp.headers["X-faigate-Rule"].encode("latin-1")
