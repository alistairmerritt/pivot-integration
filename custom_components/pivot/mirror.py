"""Mirror light colour listeners for Pivot bank LEDs."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event

from .const import BANK_COLORS_HEX, CONF_DEVICE_SUFFIX, NUM_BANKS
from .const import entity_id as make_entity_id

_LOGGER = logging.getLogger(__name__)


def rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{r:02X}{g:02X}{b:02X}"


def setup_mirror_listeners(hass: HomeAssistant, entry: ConfigEntry) -> list:
    """Watch assigned lights and mirror switches; write hex colour to bank color entities."""
    suffix = entry.data[CONF_DEVICE_SUFFIX]
    unsubs = []

    def _apply_mirror_for_bank(bank: int, reassigned: bool = False) -> None:
        """Check mirror state for one bank and write hex to color text entity.

        A mirrored colour belongs to the light it came from. With the bank
        `reassigned` (pointed at another entity), it is not kept while the
        new light is off or has no colour: the bank shows its own colour.
        """
        mirror_switch_id = make_entity_id("switch", suffix, f"bank_{bank + 1}_mirror_light")
        bank_entity_id = make_entity_id("text", suffix, f"bank_{bank + 1}_entity")
        color_text_id = make_entity_id("text", suffix, f"bank_{bank + 1}_color")
        configured_text_id = make_entity_id("text", suffix, f"bank_{bank + 1}_configured_color")

        color_light_id = make_entity_id("light", suffix, f"bank_{bank + 1}_color_light")
        color_light_state = hass.states.get(color_light_id)
        rgb = color_light_state.attributes.get("rgb_color") if color_light_state else None
        if rgb and len(rgb) == 3:
            configured_hex = rgb_to_hex(int(rgb[0]), int(rgb[1]), int(rgb[2]))
        else:
            configured_hex = BANK_COLORS_HEX[bank]
        current_configured = hass.states.get(configured_text_id)
        if not current_configured or current_configured.state.upper() != configured_hex.upper():
            entry.async_create_background_task(
                hass,
                hass.services.async_call(
                    "text", "set_value",
                    {"entity_id": configured_text_id, "value": configured_hex},
                    blocking=False,
                ),
                name="pivot_mirror_write",
            )

        @callback
        def _show_configured() -> None:
            current = hass.states.get(color_text_id)
            if not current or current.state.upper() != configured_hex.upper():
                _LOGGER.debug("Pivot mirror: bank %d showing its own color %s", bank, configured_hex)
                entry.async_create_background_task(
                    hass,
                    hass.services.async_call(
                        "text", "set_value",
                        {"entity_id": color_text_id, "value": configured_hex},
                        blocking=False,
                    ),
                    name="pivot_mirror_write",
                )

        bank_entity_state = hass.states.get(bank_entity_id)
        assigned = bank_entity_state.state if bank_entity_state else ""
        mirror_state = hass.states.get(mirror_switch_id)
        if not mirror_state or mirror_state.state != "on" or not assigned.startswith("light."):
            # Mirror off, or nothing to mirror: the bank's own colour. Not a
            # light any more (reassigned) included: the card shows no mirror
            # switch then, so a mirrored colour would be stuck.
            _show_configured()
            return

        light_state = hass.states.get(assigned)
        rgb = light_state.attributes.get("rgb_color") if light_state else None
        if not light_state or light_state.state != "on" or not rgb or len(rgb) != 3:
            # Off, or no colour to show: keep the colour the light last had,
            # unless the bank has just been pointed at it.
            if reassigned:
                _show_configured()
            return

        hex_color = rgb_to_hex(int(rgb[0]), int(rgb[1]), int(rgb[2]))

        current = hass.states.get(color_text_id)
        if current and current.state.upper() == hex_color.upper():
            return

        _LOGGER.debug("Pivot mirror: bank %d writing %s to %s", bank, hex_color, color_text_id)
        entry.async_create_background_task(
            hass,
            hass.services.async_call(
                "text", "set_value",
                {"entity_id": color_text_id, "value": hex_color},
                blocking=False,
            ),
            name="pivot_mirror_write",
        )

    @callback
    def _on_any_change(event) -> None:
        for bank in range(NUM_BANKS):
            _apply_mirror_for_bank(bank)

    # Bank entity (text) changes are handled by _on_bank_entity_change below,
    # which also re-registers the light watchers. Listing them here too ran
    # every reassignment twice.
    watch_entities = [
        make_entity_id("switch", suffix, f"bank_{bank + 1}_mirror_light")
        for bank in range(NUM_BANKS)
    ]

    unsubs.append(
        async_track_state_change_event(hass, watch_entities, _on_any_change)
    )

    def _get_assigned_lights() -> list[str]:
        lights = []
        for bank in range(NUM_BANKS):
            bank_entity_id = make_entity_id("text", suffix, f"bank_{bank + 1}_entity")
            state = hass.states.get(bank_entity_id)
            if state and state.state.startswith("light."):
                lights.append(state.state)
        return lights

    for bank in range(NUM_BANKS):
        _apply_mirror_for_bank(bank)

    _light_unsubs = []

    def _register_light_watchers() -> None:
        for u in _light_unsubs:
            u()
        _light_unsubs.clear()
        lights = _get_assigned_lights()
        if lights:
            _light_unsubs.append(
                async_track_state_change_event(hass, lights, _on_any_change)
            )

    @callback
    def _on_bank_entity_change(event) -> None:
        _register_light_watchers()
        changed = event.data.get("entity_id")
        for bank in range(NUM_BANKS):
            _apply_mirror_for_bank(
                bank,
                reassigned=changed == make_entity_id("text", suffix, f"bank_{bank + 1}_entity"),
            )

    bank_entity_ids = [
        make_entity_id("text", suffix, f"bank_{bank + 1}_entity")
        for bank in range(NUM_BANKS)
    ]
    unsubs.append(
        async_track_state_change_event(hass, bank_entity_ids, _on_bank_entity_change)
    )

    _register_light_watchers()
    unsubs.append(lambda: [u() for u in _light_unsubs])

    return unsubs
