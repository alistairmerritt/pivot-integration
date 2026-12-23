"""Stale or malformed state restored at startup.

Home Assistant restores Pivot's entities from its own state file. That file
can hold values an older release wrote, or values edited by hand. None of
them may stop Pivot's entities being added: a single entity that fails to
load takes the device's settings push down with it.
"""
import math

from homeassistant.core import State
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache,
    mock_restore_cache_with_extra_data,
)

from custom_components.pivot.const import DOMAIN

from .const import ENTRY_DATA, SUFFIX


async def _setup(hass):
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA), title="Test VPE")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_unreadable_saved_colour_keeps_the_default(hass):
    mock_restore_cache(hass, (
        State(f"light.{SUFFIX}_bank_1_color_light", "on", {"rgb_color": ["red", 0, 0]}),
        State(f"light.{SUFFIX}_bank_2_color_light", "on", {"rgb_color": [1, 2]}),
        State(f"light.{SUFFIX}_bank_3_color_light", "on", {"rgb_color": [300, -5, 7]}),
    ))
    await _setup(hass)

    # Every colour light is there, so the rest of the device still loads.
    one = hass.states.get(f"light.{SUFFIX}_bank_1_color_light")
    two = hass.states.get(f"light.{SUFFIX}_bank_2_color_light")
    three = hass.states.get(f"light.{SUFFIX}_bank_3_color_light")
    assert one is not None and tuple(one.attributes["rgb_color"]) == (40, 137, 255)
    assert two is not None and tuple(two.attributes["rgb_color"]) == (255, 125, 25)
    # Out of range: kept, but within 0-255.
    assert three is not None and tuple(three.attributes["rgb_color"]) == (255, 0, 7)
    # The device's other entities loaded too.
    assert hass.states.get(f"number.{SUFFIX}_active_bank") is not None


async def test_saved_numbers_outside_their_range_are_clamped(hass):
    mock_restore_cache_with_extra_data(hass, (
        (State(f"number.{SUFFIX}_bank_1_value", "250"),
         {"native_value": 250.0, "native_min_value": 0, "native_max_value": 100,
          "native_step": 1, "native_unit_of_measurement": "%"}),
        (State(f"number.{SUFFIX}_active_bank", "9"),
         {"native_value": 9.0, "native_min_value": 1, "native_max_value": 4,
          "native_step": 1, "native_unit_of_measurement": None}),
        (State(f"number.{SUFFIX}_bank_2_value", "nan"),
         {"native_value": math.nan, "native_min_value": 0, "native_max_value": 100,
          "native_step": 1, "native_unit_of_measurement": "%"}),
    ))
    await _setup(hass)
    assert float(hass.states.get(f"number.{SUFFIX}_bank_1_value").state) == 100
    assert float(hass.states.get(f"number.{SUFFIX}_active_bank").state) == 4
    assert float(hass.states.get(f"number.{SUFFIX}_bank_2_value").state) == 0


async def test_saved_timer_state_that_no_longer_exists_starts_idle(hass):
    mock_restore_cache(hass, (State(f"select.{SUFFIX}_timer_state", "counting"),))
    await _setup(hass)
    assert hass.states.get(f"select.{SUFFIX}_timer_state").state == "idle"


async def test_a_saved_fractional_active_bank_is_rounded(hass):
    mock_restore_cache_with_extra_data(hass, (
        (State(f"number.{SUFFIX}_active_bank", "2.5"),
         {"native_value": 2.5, "native_min_value": 1, "native_max_value": 4,
          "native_step": 1, "native_unit_of_measurement": None}),
    ))
    await _setup(hass)
    assert float(hass.states.get(f"number.{SUFFIX}_active_bank").state) == 3
