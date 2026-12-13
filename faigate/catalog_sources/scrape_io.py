"""Read and write the merged scrape catalog file.

The scrape workflow feeds its previous output back in as the overlay source.
Keeping the (de)serialisation here, instead of inline in the workflow, makes
the round trip testable: an entry without pricing data must stay ``None``
and must never turn into a free ``0.0`` price.
"""

from __future__ import annotations

from typing import Any

from .base import EntryPricing, NormalizedEntry


def serialize_entry(entry: NormalizedEntry) -> dict[str, Any]:
    """Return the JSON-ready mapping for one normalized entry."""
    return {
        "provider_id": entry.provider_id,
        "model_id": entry.model_id,
        "display_name": entry.display_name,
        "context_window": entry.context_window,
        "max_input_tokens": entry.max_input_tokens,
        "max_output_tokens": entry.max_output_tokens,
        "pricing": (
            None
            if entry.pricing is None
            else {
                "input": entry.pricing.input,
                "output": entry.pricing.output,
                "cache_read": entry.pricing.cache_read,
            }
        ),
        "modalities": list(entry.modalities),
        "capabilities": list(entry.capabilities),
        "source_url": entry.source_url,
    }


def entry_from_mapping(item: dict[str, Any]) -> NormalizedEntry:
    """Rebuild one entry from its serialized mapping.

    ``null`` or absent pricing stays ``None``; a present mapping, including
    an all-zero one for a free model, becomes an :class:`EntryPricing`.
    """
    pricing_raw = item.get("pricing")
    pricing = EntryPricing.from_mapping(pricing_raw) if isinstance(pricing_raw, dict) else None
    return NormalizedEntry(
        provider_id=item["provider_id"],
        model_id=item["model_id"],
        display_name=item.get("display_name"),
        context_window=item.get("context_window"),
        max_input_tokens=item.get("max_input_tokens"),
        max_output_tokens=item.get("max_output_tokens"),
        pricing=pricing,
        modalities=list(item.get("modalities") or []),
        capabilities=list(item.get("capabilities") or []),
        source_url=item.get("source_url"),
    )


def read_overlay(raw: dict[str, Any]) -> list[NormalizedEntry]:
    """Parse the catalog file's decoded JSON into overlay entries."""
    return [entry_from_mapping(item) for item in raw.get("entries", [])]
