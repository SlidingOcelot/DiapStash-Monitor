"""Diagnostics for DiapStash: what to attach to a bug report.

Tokens, the DPoP key and free-text fields are redacted; the rest describes the
polling state and the shape of the latest API data.
"""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .coordinator import DiapStashConfigEntry

TO_REDACT = {
    "access_token",
    "refresh_token",
    "id_token",
    "dpop_jwk",
    "note",
    "tags",
    "unique_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: DiapStashConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    coordinator = entry.runtime_data
    data = coordinator.data or {}
    history = data.get("history") or {}
    token = entry.data.get("token", {})
    return {
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
            "has_account_id": entry.unique_id is not None,
            "token_type": token.get("token_type"),
            "uses_dpop": coordinator.uses_dpop,
            "token_expires_at": token.get("expires_at"),
        },
        "polling": {
            "last_update_success": coordinator.last_update_success,
            "configured_interval_s": coordinator.configured_interval.total_seconds(),
            "current_interval_s": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
            "ratelimit": coordinator.ratelimit,
        },
        "data": {
            "latest_change": async_redact_data(data.get("latest_change") or {}, TO_REDACT),
            "wearing": data.get("current_change") is not None,
            "accidents_fetched": len(data.get("accidents") or []),
            "accidents_for_change": len(data.get("accidents_for_change") or []),
            "accidents_outside_change": len(data.get("accidents_outside_change") or []),
            "history_fetched_at": (
                history["fetched_at"].isoformat() if history.get("fetched_at") else None
            ),
            "history_changes": len(history.get("changes") or []),
            "stats": history.get("stats"),
            "streak": history.get("streak"),
        },
    }
