"""Tests for how button presses are told apart from other button state writes.

An ESPHome event entity's state is the time of its last event, so every real
press gives it a new state. Home Assistant also rewrites the state with the
SAME time whenever only its attributes change: the entity is renamed, given
an icon, or its device is renamed. Pivot used to take any state_changed
event as a press, so renaming the Voice PE's button toggled whatever the
active bank controls.
"""
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)

from custom_components.pivot.const import CONF_DEVICE_ID, DOMAIN

from .const import ENTRY_DATA, SUFFIX
from .test_device_link import _button_entity_id, _esphome_device

PRESS_1 = "2026-01-01T00:01:00.000+00:00"
PRESS_2 = "2026-01-01T00:02:00.000+00:00"


async def _linked_entry(hass):
    device = await _esphome_device(hass, "home-assistant-voice-test1", "aa:bb:cc:00:09:00")
    entry = MockConfigEntry(
        domain=DOMAIN, data={**ENTRY_DATA, CONF_DEVICE_ID: device.id}, title="Test VPE"
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, _button_entity_id(hass, device)


async def _bank_1_switch_in_control_mode(hass) -> None:
    hass.states.async_set("switch.lamp", "off")
    await hass.services.async_call(
        "text", "set_value",
        {"entity_id": f"text.{SUFFIX}_bank_1_entity", "value": "switch.lamp"},
        blocking=True,
    )
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": f"switch.{SUFFIX}_control_mode"}, blocking=True
    )
    await hass.async_block_till_done()


def _press_attrs(**extra) -> dict:
    return {"device_class": "button", "event_type": "single_press", **extra}


async def test_a_press_toggles_the_active_bank(hass):
    _, button = await _linked_entry(hass)
    await _bank_1_switch_in_control_mode(hass)
    toggles = async_mock_service(hass, "homeassistant", "toggle")
    presses = async_capture_events(hass, "pivot_button_press")

    hass.states.async_set(button, PRESS_1, _press_attrs())
    await hass.async_block_till_done()

    assert len(presses) == 1
    assert len(toggles) == 1
    assert toggles[0].data["entity_id"] == "switch.lamp"


async def test_renaming_the_button_is_not_a_press(hass):
    _, button = await _linked_entry(hass)
    await _bank_1_switch_in_control_mode(hass)
    hass.states.async_set(button, PRESS_1, _press_attrs())
    await hass.async_block_till_done()

    toggles = async_mock_service(hass, "homeassistant", "toggle")
    presses = async_capture_events(hass, "pivot_button_press")

    # What Home Assistant writes when the entity is renamed: the same state
    # (the last press's time), with a new friendly_name.
    hass.states.async_set(button, PRESS_1, _press_attrs(friendly_name="Kitchen dial button"))
    await hass.async_block_till_done()

    assert presses == []
    assert toggles == []

    # The next real press still works.
    hass.states.async_set(button, PRESS_2, _press_attrs(friendly_name="Kitchen dial button"))
    await hass.async_block_till_done()
    assert len(presses) == 1
    assert len(toggles) == 1


async def test_an_attribute_change_after_a_triple_press_is_not_repeated(hass):
    """Automations on pivot_button_press must not see a phantom repeat either."""
    _, button = await _linked_entry(hass)
    hass.states.async_set(button, PRESS_1, _press_attrs(event_type="triple_press"))
    await hass.async_block_till_done()

    presses = async_capture_events(hass, "pivot_button_press")
    hass.states.async_set(
        button, PRESS_1, _press_attrs(event_type="triple_press", icon="mdi:gesture-tap")
    )
    await hass.async_block_till_done()
    assert presses == []
