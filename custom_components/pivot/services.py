"""Timer actions for the Pivot dashboard cards and automations.

`pivot.timer_toggle` and `pivot.timer_cancel` press the timer bank the way the
physical button does: they make the timer bank active, then start, pause,
resume or stop the alarm (toggle), or cancel the timer on the ring (cancel).
"""
from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .const import CONF_DEVICE_SUFFIX, DOMAIN, NUM_BANKS

_LOGGER = logging.getLogger(__name__)

SERVICE_TIMER_TOGGLE = "timer_toggle"
SERVICE_TIMER_CANCEL = "timer_cancel"
ATTR_DEVICE = "device"
ATTR_BANK = "bank"

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE): cv.string,
        vol.Optional(ATTR_BANK): vol.All(vol.Coerce(int), vol.Range(min=1, max=NUM_BANKS)),
    }
)


def _resolve(hass: HomeAssistant, call: ServiceCall):
    """Return (entry, suffix, timer bank) for a service call, or raise."""
    suffix: str = call.data[ATTR_DEVICE]
    entry = next(
        (
            e for e in hass.config_entries.async_entries(DOMAIN)
            if e.state is ConfigEntryState.LOADED and e.data.get(CONF_DEVICE_SUFFIX) == suffix
        ),
        None,
    )
    if entry is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_device",
            translation_placeholders={"device": suffix},
        )
    bank: int | None = call.data.get(ATTR_BANK)
    if bank is None:
        for n in range(1, NUM_BANKS + 1):
            text_state = hass.states.get(f"text.{suffix}_bank_{n}_entity")
            if text_state is not None and text_state.state.strip().lower() == "timer":
                bank = n
                break
    if bank is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="no_timer_bank",
            translation_placeholders={"device": suffix},
        )
    return entry, suffix, bank


async def _make_active(hass: HomeAssistant, suffix: str, bank: int, context: Context) -> None:
    """Make the timer bank the active bank, as a press on it would need.

    `context` is a Pivot sync context, so the bank's name isn't spoken on top
    of Pivot's own "timer started" (or anything else playing).
    """
    active_eid = f"number.{suffix}_active_bank"
    active = hass.states.get(active_eid)
    try:
        current = int(float(active.state)) if active is not None else None
    except ValueError:
        current = None
    if current != bank:
        await hass.services.async_call(
            "number", "set_value", {"entity_id": active_eid, "value": bank},
            blocking=True, context=context,
        )


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the timer services (once per Home Assistant run)."""
    if hass.services.has_service(DOMAIN, SERVICE_TIMER_TOGGLE):
        return

    async def _timer_toggle(call: ServiceCall) -> None:
        entry, suffix, bank = _resolve(hass, call)
        timers = entry.runtime_data.timers
        if timers is not None and timers.ringing():
            # Stop the alarm where it is: switching banks first would speak
            # the bank's name over it.
            await timers.async_press()
            return
        await _make_active(hass, suffix, bank, entry.runtime_data.sync_contexts.new_context())
        if timers is not None:
            await timers.async_press()

    async def _timer_cancel(call: ServiceCall) -> None:
        entry, suffix, bank = _resolve(hass, call)
        timers = entry.runtime_data.timers
        if timers is None or timers.shown().state not in ("running", "paused"):
            return
        await _make_active(hass, suffix, bank, entry.runtime_data.sync_contexts.new_context())
        await timers.async_cancel()

    hass.services.async_register(DOMAIN, SERVICE_TIMER_TOGGLE, _timer_toggle, schema=SERVICE_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_TIMER_CANCEL, _timer_cancel, schema=SERVICE_SCHEMA)
