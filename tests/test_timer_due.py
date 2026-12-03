"""pivot_timer_due: fired at a running timer's exact end, and only then."""
from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.pivot.timer_due import EVENT_TIMER_DUE, parse_timer_end

from .const import SUFFIX

END = f"text.{SUFFIX}_timer_end"
STATE = f"select.{SUFFIX}_timer_state"


@pytest.mark.parametrize("value", ["", "P125", "unknown", "unavailable", "not a time", None])
def test_parse_timer_end_ignores_anything_but_an_end_time(value):
    assert parse_timer_end(value) is None


def test_parse_timer_end_reads_an_iso_end_time():
    end = parse_timer_end("2026-12-03T10:01:00+11:00")
    assert end == dt_util.parse_datetime("2026-12-02T23:01:00+00:00")


# The timer helpers are disabled by default, and only their states matter
# here, so the tests write the states the Timer Control blueprint would.
async def _set(hass: HomeAssistant, end: str, option: str) -> None:
    hass.states.async_set(END, end)
    hass.states.async_set(STATE, option)
    await hass.async_block_till_done()


async def _start(hass: HomeAssistant, seconds: float) -> None:
    await _set(hass, (dt_util.now() + timedelta(seconds=seconds)).isoformat(), "running")


async def _advance(hass: HomeAssistant, freezer, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_due_event_fires_once_at_the_end(hass, setup_pivot, freezer):
    events = async_capture_events(hass, EVENT_TIMER_DUE)
    await _start(hass, 45)
    await _advance(hass, freezer, 44)
    assert events == []
    await _advance(hass, freezer, 2)
    assert [e.data for e in events] == [{"suffix": SUFFIX}]
    await _advance(hass, freezer, 60)
    assert len(events) == 1


@pytest.mark.parametrize(("end_value", "option"), [("P30", "paused"), ("", "idle")])
async def test_pause_or_cancel_before_the_end_fires_nothing(hass, setup_pivot, freezer, end_value, option):
    events = async_capture_events(hass, EVENT_TIMER_DUE)
    await _start(hass, 45)
    await _advance(hass, freezer, 10)
    await _set(hass, end_value, option)
    await _advance(hass, freezer, 60)
    assert events == []


async def test_a_new_end_time_replaces_the_old_one(hass, setup_pivot, freezer):
    events = async_capture_events(hass, EVENT_TIMER_DUE)
    await _start(hass, 30)
    await _start(hass, 90)
    await _advance(hass, freezer, 40)
    assert events == []
    await _advance(hass, freezer, 55)
    assert len(events) == 1


async def test_a_timer_due_while_pivot_was_unloaded_fires_on_setup(hass, setup_pivot, freezer):
    await _start(hass, 30)
    assert await hass.config_entries.async_unload(setup_pivot.entry_id)
    await _advance(hass, freezer, 60)
    events = async_capture_events(hass, EVENT_TIMER_DUE)
    assert await hass.config_entries.async_setup(setup_pivot.entry_id)
    await hass.async_block_till_done()
    await _advance(hass, freezer, 0)
    assert len(events) == 1


async def test_unload_cancels_the_schedule(hass, setup_pivot, freezer):
    events = async_capture_events(hass, EVENT_TIMER_DUE)
    await _start(hass, 30)
    assert await hass.config_entries.async_unload(setup_pivot.entry_id)
    await _advance(hass, freezer, 60)
    assert events == []
