"""Button press handling for Pivot."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from .announcements import do_tts
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_SUFFIX,
    CONF_ESPHOME_DEVICE_NAME,
)
from .timers import PivotTimer

_LOGGER = logging.getLogger(__name__)


async def do_bank_toggle(hass: HomeAssistant, suffix: str, bank_entity: str) -> None:
    """Toggle the entity assigned to the active bank."""
    if not bank_entity or bank_entity in ("unknown", "unavailable", "timer"):
        return
    domain = bank_entity.split(".")[0] if "." in bank_entity else ""
    try:
        if domain == "scene":
            await hass.services.async_call("scene", "turn_on", {"entity_id": bank_entity})
        elif domain == "script":
            await hass.services.async_call("script", "turn_on", {"entity_id": bank_entity})
        elif domain == "media_player":
            await hass.services.async_call("media_player", "media_play_pause", {"entity_id": bank_entity})
        elif domain == "cover":
            await hass.services.async_call("cover", "toggle", {"entity_id": bank_entity})
        elif domain == "group" or hass.services.has_service(domain, "toggle"):
            # Old-style groups have no group.toggle; homeassistant.toggle
            # expands them to their members.
            await hass.services.async_call("homeassistant", "toggle", {"entity_id": bank_entity})
        else:
            # A number, input_number, sensor and the like: nothing to toggle,
            # and homeassistant.toggle would log a warning on every press.
            # Automations can still act on the pivot_button_press event.
            _LOGGER.debug("Pivot: %s cannot be toggled; single press ignored", bank_entity)
    except Exception:
        _LOGGER.exception("Pivot: error toggling %s for %s", bank_entity, suffix)


def get_button_event_entity(hass: HomeAssistant, device_id: str) -> str | None:
    ent_reg = er.async_get(hass)
    fallback = None
    for entity in er.async_entries_for_device(ent_reg, device_id):
        if entity.domain != "event":
            continue
        if (entity.original_device_class or entity.device_class) == "button":
            return entity.entity_id
        fallback = entity.entity_id
    return fallback


def setup_button_event_listener(
    hass: HomeAssistant, entry: ConfigEntry,
    tts_entity: str = "",
    media_player: str = "",
    announce_enabled: bool = False,
    timers: PivotTimer | None = None,
) -> CALLBACK_TYPE | None:
    """Listen for VPE button press events and fire pivot_button_press on the HA bus."""
    suffix = entry.data[CONF_DEVICE_SUFFIX]
    device_id = entry.data.get(CONF_DEVICE_ID)

    # Older config entries may not have device_id stored — look it up by ESPHome device name.
    if not device_id:
        esphome_name = entry.data.get(CONF_ESPHOME_DEVICE_NAME)
        if esphome_name:
            # Through each ESPHome entry's devices: reading dev_reg.devices
            # as a mapping is deprecated since Home Assistant 2026.10.
            dev_reg = dr.async_get(hass)
            for cfg in hass.config_entries.async_entries("esphome"):
                name = (
                    cfg.data.get("device_name") or cfg.data.get("name") or cfg.data.get("host") or ""
                ).removesuffix(".local").strip()
                devices = dr.async_entries_for_config_entry(dev_reg, cfg.entry_id)
                if name == esphome_name and devices:
                    device_id = devices[0].id
                    break
        if not device_id:
            _LOGGER.warning(
                "Pivot: no device_id for %s — button toggle will not work. "
                "Re-add the integration entry to fix this.",
                suffix,
            )
            return None

    button_entity_id = get_button_event_entity(hass, device_id)
    if not button_entity_id:
        _LOGGER.warning(
            "Pivot: no button press event entity found for %s (device_id=%s) — "
            "button toggle will not work. Ensure the device is running Pivot firmware v0.0.15+.",
            suffix, device_id,
        )
        return None

    _LOGGER.debug("Pivot: watching %s for button presses on %s", button_entity_id, suffix)

    @callback
    def _on_button_press(event) -> None:
        new_state = event.data.get("new_state")
        if new_state is None:
            return

        # Skip reconnect transitions: a button that reconnects comes back from
        # unavailable still carrying its last press, which looks like a new
        # one. Not "unknown": that is a button with no last press to restore
        # (Home Assistant stopped while the VPE was offline), and the next
        # change after it is always a real press.
        old_state = event.data.get("old_state")
        if old_state is None or old_state.state == "unavailable":
            _LOGGER.debug(
                "Pivot: skipping %s button event for %s — reconnect transition "
                "(old_state=%s)",
                button_entity_id, suffix,
                old_state.state if old_state else None,
            )
            return
        # An event entity's state is the time of its last event, so a press
        # always changes it. The same time with new attributes is Home
        # Assistant rewriting the entity (renamed, new icon, device renamed),
        # not a press: acting on it toggled the active bank's entity.
        if old_state.state == new_state.state:
            return

        press_type = new_state.attributes.get("event_type")
        if not press_type:
            _LOGGER.debug("Pivot: %s fired with no event_type — ignoring", button_entity_id)
            return

        active_bank_state = hass.states.get(f"number.{suffix}_active_bank")
        try:
            bank_idx = int(float(active_bank_state.state)) - 1 if active_bank_state else 0
        except ValueError:
            bank_idx = 0

        text_state = hass.states.get(f"text.{suffix}_bank_{bank_idx + 1}_entity")
        bank_entity = (
            text_state.state
            if text_state and text_state.state not in ("", "unknown", "unavailable")
            else ""
        )

        control_mode_state = hass.states.get(f"switch.{suffix}_control_mode")
        control_mode = control_mode_state.state == "on" if control_mode_state else False

        _LOGGER.debug(
            "Pivot: %s press_type=%s control_mode=%s bank=%s bank_entity=%s",
            suffix, press_type, control_mode, bank_idx + 1, bank_entity or "(none)",
        )

        if bank_entity == "timer" and control_mode and timers is not None:
            # The timer bank: press to start, pause or resume; hold to cancel.
            # (A press while the alarm rings never gets here: the firmware
            # stops the alarm and sends no event.)
            if press_type == "single_press":
                entry.async_create_background_task(
                    hass, timers.async_press(), name="pivot_timer_press"
                )
            elif press_type == "long_press":
                entry.async_create_background_task(
                    hass, timers.async_cancel(), name="pivot_timer_cancel"
                )
        elif press_type == "single_press" and control_mode and bank_entity:
            entry.async_create_background_task(
                hass, do_bank_toggle(hass, suffix, bank_entity),
                name="pivot_bank_toggle",
            )

        hass.bus.async_fire(
            "pivot_button_press",
            {
                "suffix": suffix,
                "bank": bank_idx + 1,  # 1-based
                "bank_entity": bank_entity,
                "press_type": press_type,
                "control_mode": control_mode,
            },
        )

        if (press_type == "triple_press"
                and announce_enabled and tts_entity and media_player
                and bank_entity and "." in bank_entity):
            _mute = hass.states.get(f"switch.{suffix}_mute_announcements")
            if not (_mute and _mute.state == "on"):
                _es = hass.states.get(bank_entity)
                _name = (_es.attributes.get("friendly_name") if _es else None) or bank_entity
                entry.async_create_background_task(
                    hass, do_tts(hass, tts_entity, media_player, _name),
                    name="pivot_tts",
                )

    return async_track_state_change_event(hass, [button_entity_id], _on_button_press)
