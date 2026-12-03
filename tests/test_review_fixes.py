"""Regressions from the 0.0.95 review of the whole integration."""
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.pivot.button import do_bank_toggle
from custom_components.pivot.const import (
    CONF_MEDIA_PLAYER_ENTITY,
    CONF_TTS_ENTITY,
    DOMAIN,
)

from .const import ENTRY_DATA, SUFFIX
from .test_device_link import _dead_button_entry, _issue

BLUEPRINTS = Path(__file__).parent.parent / "blueprints" / "automation"


# --- A single press on a bank that cannot be toggled -------------------------

async def test_single_press_toggles_only_what_can_be_toggled(hass):
    """homeassistant.toggle warns on every press for a number or sensor bank."""
    toggles = async_mock_service(hass, "homeassistant", "toggle")
    async_mock_service(hass, "light", "toggle")
    for entity in ("input_number.volume", "number.progress", "sensor.tank"):
        await do_bank_toggle(hass, SUFFIX, entity)
    assert toggles == []
    for entity in ("light.desk", "group.downstairs"):
        await do_bank_toggle(hass, SUFFIX, entity)
    assert [c.data["entity_id"] for c in toggles] == ["light.desk", "group.downstairs"]


# --- Configure, with a bank outside the picker's domains ---------------------

async def test_configure_saves_with_a_bank_from_any_domain(hass):
    """A bank set to, say, a group used to make the Configure form unsavable."""
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA), title="Test VPE")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "text", "set_value",
        {"entity_id": f"text.{SUFFIX}_bank_1_entity", "value": "group.downstairs"},
        blocking=True,
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={})
    assert result["step_id"] == "banks"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"timer_banks": "none", "bank_0_entity": "group.downstairs"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get(f"text.{SUFFIX}_bank_1_entity").state == "group.downstairs"


# --- A dial on its timer bank, with a timer running ----------------------------

@pytest.fixture
async def running_timer(hass):
    """Control Mode on, the dial on its timer bank (4), a 25-minute timer running."""
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA), title="Test VPE")
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    for platform, key in (
        ("select", "timer_state"), ("number", "timer_duration"),
        ("text", "timer_end"),
    ):
        reg.async_get_or_create(
            platform, DOMAIN, f"pivot_{SUFFIX}_{key}", config_entry=entry, suggested_object_id=f"{SUFFIX}_{key}",
        )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    async def call(domain, service, data):
        await hass.services.async_call(domain, service, data, blocking=True)

    await call("text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_4_entity", "value": "timer"})
    await call("switch", "turn_on", {"entity_id": f"switch.{SUFFIX}_control_mode"})
    await call("number", "set_value", {"entity_id": f"number.{SUFFIX}_active_bank", "value": 4})
    await call("number", "set_value", {"entity_id": f"number.{SUFFIX}_timer_duration", "value": 25})
    await call("text", "set_value", {"entity_id": f"text.{SUFFIX}_timer_end", "value": "2030-01-01T00:00:00+00:00"})
    await call("select", "select_option", {"entity_id": f"select.{SUFFIX}_timer_state", "option": "running"})
    await call("number", "set_value", {"entity_id": f"number.{SUFFIX}_bank_4_value", "value": 60})
    await hass.async_block_till_done()
    return entry


# --- Automations are not the device ------------------------------------------

@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_time_triggered_automation_is_not_proof_the_device_is_online(hass, monkeypatch):
    """An automation's time-triggered writes carry a bare context, even with the VPE offline."""
    entry, _ = await _dead_button_entry(hass, monkeypatch, "aa:bb:cc:00:09:01")
    assert await async_setup_component(
        hass, "automation",
        {"automation": {
            "alias": "gauge",
            "trigger": {"trigger": "time_pattern", "seconds": "/5"},
            "action": {"action": "number.set_value", "target": {"entity_id": f"number.{SUFFIX}_active_bank"}, "data": {"value": 3}},
        }},
    )
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
    await hass.async_block_till_done()
    assert hass.states.get(f"number.{SUFFIX}_active_bank").state == "3.0"
    assert _issue(hass, entry) is None


# --- Re-pointing a bank at the timer ------------------------------------------

async def test_repointing_a_bank_at_the_timer_shows_its_duration(hass, running_timer):
    """Every other re-point updates the gauge at once; the timer was left showing the old value."""
    await hass.services.async_call(
        "select", "select_option", {"entity_id": f"select.{SUFFIX}_timer_state", "option": "idle"}, blocking=True,
    )
    hass.states.async_set("light.desk", "on", {"brightness": 153})
    await hass.services.async_call(
        "text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_2_entity", "value": "light.desk"}, blocking=True,
    )
    await hass.async_block_till_done()
    assert float(hass.states.get(f"number.{SUFFIX}_bank_2_value").state) == 60.0
    await hass.services.async_call(
        "text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_2_entity", "value": "timer"}, blocking=True,
    )
    await hass.async_block_till_done()
    # 25 minutes on the 1–60 scale, and the duration itself untouched.
    assert float(hass.states.get(f"number.{SUFFIX}_bank_2_value").state) == 41.0
    assert float(hass.states.get(f"number.{SUFFIX}_timer_duration").state) == 25.0


# --- Configure can clear what it shows ----------------------------------------
# Home Assistant's form sends nothing at all for a field the user cleared, so
# a field with a default could never be emptied: the default came back.

async def test_configure_can_clear_a_bank(hass, setup_pivot):
    await hass.services.async_call(
        "text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_1_entity", "value": "light.desk"}, blocking=True,
    )
    result = await hass.config_entries.options.async_init(setup_pivot.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={})
    # The form still opens with the bank filled in.
    shown = {str(key): key.description for key in result["data_schema"].schema}
    assert shown["bank_0_entity"] == {"suggested_value": "light.desk"}
    # What the form sends once Bank 1's picker is cleared.
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={"timer_banks": "none"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get(f"text.{SUFFIX}_bank_1_entity").state == ""


async def test_configure_can_clear_the_voice_entities(hass):
    data = {**ENTRY_DATA, CONF_TTS_ENTITY: "tts.cloud", CONF_MEDIA_PLAYER_ENTITY: "media_player.kitchen"}
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Test VPE")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(entry.entry_id)
    shown = {str(key): key.description for key in result["data_schema"].schema}
    assert shown[CONF_TTS_ENTITY] == {"suggested_value": "tts.cloud"}
    assert shown[CONF_MEDIA_PLAYER_ENTITY] == {"suggested_value": "media_player.kitchen"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={"announcements": False})
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={"timer_banks": "none"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_TTS_ENTITY] == ""
    assert entry.options[CONF_MEDIA_PLAYER_ENTITY] == ""


# --- An unavailable light is not a full one ------------------------------------

async def test_unavailable_light_leaves_the_gauge_alone(hass, setup_pivot):
    """An unavailable light has no brightness, which read as on at 100%."""
    gauge = f"number.{SUFFIX}_bank_1_value"
    hass.states.async_set("light.desk", "on", {"brightness": 51})
    await hass.services.async_call(
        "text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_1_entity", "value": "light.desk"}, blocking=True,
    )
    await hass.async_block_till_done()
    assert float(hass.states.get(gauge).state) == 20.0
    hass.states.async_set("light.desk", "unavailable")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": f"number.{SUFFIX}_active_bank", "value": 2}, blocking=True,
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": f"number.{SUFFIX}_active_bank", "value": 1}, blocking=True,
    )
    await hass.async_block_till_done()
    assert float(hass.states.get(gauge).state) == 20.0
