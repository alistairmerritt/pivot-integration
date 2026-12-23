"""Diagnostics for a Pivot entry: what support needs, in one download.

Covers the device link, the firmware the device reports, which sync actions
Home Assistant knows for it, and every Pivot entity's state. Nothing here is
secret: Pivot stores no credentials, and the ESPHome entry's data (which
holds the API key) is never read, only the device registry's public fields.
"""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .button import get_button_event_entity
from .compat import MIN_FIRMWARE, check_firmware, version_text
from .const import CONF_DEVICE_ID, CONF_DEVICE_SUFFIX
from .device_sync import SYNC_ACTION, SYNC_ACTION_V2, live_esphome_name
from .identity import reported_suffix


def _state(hass: HomeAssistant, entity_id: str | None) -> dict[str, Any] | None:
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return {"entity_id": entity_id, "state": None}
    return {
        "entity_id": entity_id,
        "state": state.state,
        "last_changed": state.last_changed.isoformat(),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a Pivot config entry."""
    suffix = entry.data.get(CONF_DEVICE_SUFFIX, "")
    device_id = entry.data.get(CONF_DEVICE_ID)

    device_info: dict[str, Any] | None = None
    device = dr.async_get(hass).async_get(device_id) if device_id else None
    firmware = check_firmware(device)
    if device is not None:
        # getattr: Home Assistant 2026.10+ can hand back a child device entry,
        # which has none of these fields.
        device_info = {
            "name": getattr(device, "name_by_user", None) or getattr(device, "name", None),
            "manufacturer": getattr(device, "manufacturer", None),
            "model": getattr(device, "model", None),
            # Pivot firmware reports its version here (esphome: project:).
            "sw_version": getattr(device, "sw_version", None),
        }

    node = live_esphome_name(hass, device_id)
    actions: dict[str, bool] = {}
    if node:
        prefix = node.replace("-", "_")
        for action in (SYNC_ACTION, SYNC_ACTION_V2):
            actions[action] = hass.services.has_service("esphome", f"{prefix}_{action}")

    ent_reg = er.async_get(hass)
    entities = []
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        item = _state(hass, reg_entry.entity_id) or {}
        item["disabled_by"] = reg_entry.disabled_by
        entities.append(item)

    return {
        "entry": {
            "title": entry.title,
            "version": entry.version,
            "data": dict(entry.data),
            "options": dict(entry.options),
        },
        "suffix": suffix,
        # The suffix the firmware was built with (Pivot firmware 0.0.38+);
        # anything but `suffix` means the knob can't reach Pivot's entities.
        "firmware_suffix": reported_suffix(hass, device_id),
        "linked_device": device_info,
        # Whether the device's firmware is one this release works with.
        "firmware": {
            "status": firmware.status,
            "found": firmware.found,
            "minimum": version_text(MIN_FIRMWARE),
        },
        "esphome_node_name": node,
        "sync_actions_registered": actions,
        "button_event_entity": _state(
            hass, get_button_event_entity(hass, device_id) if device_id else None
        ),
        "entities": sorted(entities, key=lambda item: item.get("entity_id", "")),
    }
