"""Round trip of the scrape catalog file: unpriced stays unpriced."""

from __future__ import annotations

import json

from faigate.catalog_sources.base import EntryPricing, NormalizedEntry
from faigate.catalog_sources.merge import SourceInput, merge_catalogs
from faigate.catalog_sources.scrape_io import read_overlay, serialize_entry


def _roundtrip(entries):
    text = json.dumps({"entries": [serialize_entry(e) for e in entries]})
    return read_overlay(json.loads(text))


def test_null_pricing_stays_none_through_write_and_read():
    (back,) = _roundtrip([NormalizedEntry("p", "m", pricing=None)])
    assert back.pricing is None


def test_missing_pricing_key_reads_as_none():
    (back,) = read_overlay({"entries": [{"provider_id": "p", "model_id": "m"}]})
    assert back.pricing is None


def test_real_zero_price_stays_zero():
    free = NormalizedEntry("p", "free", pricing=EntryPricing(0.0, 0.0, 0.0))
    (back,) = _roundtrip([free])
    assert back.pricing == EntryPricing(0.0, 0.0, 0.0)


def test_overlay_null_pricing_merges_to_litellm_price():
    (overlay,) = _roundtrip([NormalizedEntry("p", "m", pricing=None)])
    litellm = NormalizedEntry("p", "m", pricing=EntryPricing(3.0, 15.0, 0.3))
    result = merge_catalogs([SourceInput("overlay", [overlay]), SourceInput("litellm", [litellm])])
    (merged,) = result.entries
    assert merged.pricing == EntryPricing(3.0, 15.0, 0.3)
