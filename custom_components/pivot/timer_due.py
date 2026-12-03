"""Tell the Timer Control blueprint the moment a Pivot timer is due.

The blueprint used to find out on its next 30-second gauge update, so an
alarm rang up to 30 seconds late. Automations cannot wait for a time held
in a text entity, and a template trigger using now() is only re-checked once
a minute, so Pivot schedules the end time itself and fires
`pivot_timer_due` then. The blueprint's finish branch does the rest, exactly
as it does on a gauge update.

Older blueprints ignore the event and keep finishing on the 30-second update.
"""
from __future__ import annotations

import logging
from datetime import datetime

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.util import dt as dt_util

from .const import CONF_DEVICE_SUFFIX

_LOGGER = logging.getLogger(__name__)

EVENT_TIMER_DUE = "pivot_timer_due"


def parse_timer_end(value: str | None) -> datetime | None:
    """Return the end time of a running timer, or None.

    `text.<suffix>_timer_end` holds an ISO 8601 end time while running,
    `P<seconds>` while paused and "" while idle.
    """
    if not value or value in ("unknown", "unavailable") or value.startswith("P"):
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(parsed)


def setup_timer_due(hass: HomeAssistant, entry: ConfigEntry) -> list[CALLBACK_TYPE]:
    """Fire `pivot_timer_due` when this device's running timer reaches its end.

    Returns a list of unsubscribe callbacks.
    """
    suffix = entry.data[CONF_DEVICE_SUFFIX]
    end_entity_id = f"text.{suffix}_timer_end"
    state_entity_id = f"select.{suffix}_timer_state"
    cancel_scheduled: CALLBACK_TYPE | None = None

    @callback
    def _cancel() -> None:
        nonlocal cancel_scheduled
        if cancel_scheduled is not None:
            cancel_scheduled()
            cancel_scheduled = None

    @callback
    def _schedule(end_value: str | None) -> None:
        nonlocal cancel_scheduled
        _cancel()
        end = parse_timer_end(end_value)
        if end is None:
            return

        @callback
        def _due(_now: datetime) -> None:
            nonlocal cancel_scheduled
            cancel_scheduled = None
            # Only if nothing moved on meanwhile: a pause, cancel or new end
            # time reschedules or clears this before it fires, but check anyway.
            end_state = hass.states.get(end_entity_id)
            timer_state = hass.states.get(state_entity_id)
            if end_state is None or end_state.state != end_value:
                return
            if timer_state is None or timer_state.state != "running":
                return
            _LOGGER.debug("Pivot: %s timer is due", suffix)
            hass.bus.async_fire(EVENT_TIMER_DUE, {"suffix": suffix})

        # A timer already past its end (Home Assistant was down when it was
        # due) is due now: point-in-time tracking fires straight away.
        cancel_scheduled = async_track_point_in_utc_time(hass, _due, end)

    @callback
    def _on_end_changed(event: Event[EventStateChangedData]) -> None:
        new_state = event.data.get("new_state")
        _schedule(new_state.state if new_state is not None else None)

    @callback
    def _on_timer_state_changed(event: Event[EventStateChangedData]) -> None:
        # Back to running with the same end time (no text change) still needs
        # a schedule; anything else is handled by the end time changing.
        new_state = event.data.get("new_state")
        if new_state is not None and new_state.state == "running" and cancel_scheduled is None:
            end_state = hass.states.get(end_entity_id)
            _schedule(end_state.state if end_state is not None else None)

    initial = hass.states.get(end_entity_id)
    _schedule(initial.state if initial is not None else None)

    return [
        async_track_state_change_event(hass, [end_entity_id], _on_end_changed),
        async_track_state_change_event(hass, [state_entity_id], _on_timer_state_changed),
        _cancel,
    ]
