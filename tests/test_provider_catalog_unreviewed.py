"""A catalog entry without a review date must not take the whole report down."""

from __future__ import annotations

from pathlib import Path

import faigate.provider_catalog as pc
from faigate.config import load_config
from faigate.provider_catalog import build_provider_catalog_report

_CONFIG = """
server:
  host: "127.0.0.1"
  port: 8090
providers:
  facts-only:
    backend: openai-compat
    base_url: "https://api.example.com/v1"
    api_key: "secret"
    model: "some-model"
fallback_chain: []
metrics:
  enabled: false
provider_catalog_check:
  enabled: true
  max_catalog_age_days: 30
"""


def _report(tmp_path: Path, monkeypatch, entry: dict):
    path = tmp_path / "config.yaml"
    path.write_text(_CONFIG, encoding="utf-8")
    monkeypatch.setattr(pc, "get_provider_catalog_entry", lambda name: dict(entry))
    return build_provider_catalog_report(load_config(path))


def test_entry_without_last_reviewed_is_reported_not_fatal(tmp_path: Path, monkeypatch):
    report = _report(tmp_path, monkeypatch, {"notes": "facts only", "pricing": {}})

    item = report["items"][0]
    assert item["status"] == "tracked"
    assert item["catalog_age_days"] is None
    assert item["last_reviewed"] == ""
    assert [a["code"] for a in report["alerts"]] == ["catalog-unreviewed"]


def test_entry_with_malformed_last_reviewed_is_reported_not_fatal(tmp_path: Path, monkeypatch):
    report = _report(tmp_path, monkeypatch, {"last_reviewed": "<missing>"})

    assert report["items"][0]["catalog_age_days"] is None
    assert "catalog-unreviewed" in [a["code"] for a in report["alerts"]]


def test_refresh_state_treats_malformed_last_reviewed_as_unknown():
    assert pc._refresh_state_from_review("<missing>") == ("unknown", -1)


def test_lane_freshness_treats_malformed_last_reviewed_as_unreviewed():
    from faigate.lane_registry import _freshness_state_from_review

    state = _freshness_state_from_review("<missing>")
    assert state["freshness_status"] == "unknown"
    assert state["review_age_days"] == -1
