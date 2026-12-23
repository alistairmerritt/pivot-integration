"""TTS announcement helpers for Pivot."""
from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant

from .entity_mappings import climate_target, cover_is_open_close_only, number_target

_LOGGER = logging.getLogger(__name__)

# Domains that support continuous value announcements (e.g. "Brightness 70 percent").
# Passive domains (scene, script, switch, input_boolean) are excluded — their
# knob position has no meaningful value to announce.
ANNOUNCEABLE_DOMAINS: frozenset[str] = frozenset(
    ("light", "fan", "climate", "media_player", "cover", "number", "input_number")
)


def format_value_announcement(hass: HomeAssistant, bank_entity: str, bank_value: float) -> str | None:
    """Build a TTS message for a value change. Uses knob position, not entity state."""
    if not bank_entity or "." not in bank_entity:
        return None
    domain = bank_entity.split(".")[0]
    if domain not in ANNOUNCEABLE_DOMAINS:
        return None
    entity_state = hass.states.get(bank_entity)
    if entity_state is None or entity_state.state in ("unavailable", "unknown"):
        return None
    if domain == "climate":
        # The temperature the knob set, step and all: 21.5, not 21 or 22.
        target = climate_target(entity_state, bank_value)
        if target is None:
            return None
        return f"Temperature {target:g} degrees."
    if domain == "cover":
        if cover_is_open_close_only(entity_state):
            # Open/close-only: passive bank, the knob does nothing — say nothing.
            return None
        pos = round(bank_value)
        if pos == 0:
            return "Closing."
        if pos == 100:
            return "Opening."
        return f"{pos} percent open."
    if domain == "light":
        return f"Brightness {round(bank_value)} percent."
    if domain == "media_player":
        return f"Volume {round(bank_value)} percent."
    if domain == "fan":
        return f"Speed {round(bank_value)} percent."
    if domain in ("number", "input_number"):
        # The value the knob set, as for climate. The entity's own state can
        # still be the old value when this is spoken (a slow device), and an
        # input_number's state reads "47.0", which is spoken as "47 point 0".
        target = number_target(entity_state, bank_value)
        if target is None:
            return None
        unit = entity_state.attributes.get("unit_of_measurement") or ""
        return f"Set to {target:g}{' ' + unit if unit else ''}."
    return None


async def do_tts(hass: HomeAssistant, tts_entity: str, media_player: str, message: str) -> None:
    """Call tts.speak with the given message."""
    if not tts_entity or not media_player or not message:
        return
    try:
        await hass.services.async_call(
            "tts", "speak",
            {
                "entity_id": tts_entity,
                "media_player_entity_id": media_player,
                "message": message.strip(),
            },
            blocking=False,
        )
    except Exception as err:
        _LOGGER.debug("Pivot: TTS call failed (entity=%s message=%r): %s", tts_entity, message, err)
