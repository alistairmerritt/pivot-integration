"""Tests for knob value application, bank switching, and loop prevention."""
from datetime import timedelta

from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.pivot.entity_mappings import sync_value_from_entity

from .const import SUFFIX


async def _assign_bank(hass, bank: int, entity_id: str) -> None:
    await hass.services.async_call(
        "text", "set_value",
        {"entity_id": f"text.{SUFFIX}_bank_{bank}_entity", "value": entity_id},
        blocking=True,
    )


async def _control_mode(hass, on: bool) -> None:
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off",
        {"entity_id": f"switch.{SUFFIX}_control_mode"},
        blocking=True,
    )


async def test_knob_turn_applies_to_light(hass, setup_pivot):
    hass.states.async_set("light.kitchen", "on", {"brightness": 100})
    await _assign_bank(hass, 1, "light.kitchen")
    await _control_mode(hass, True)
    calls = async_mock_service(hass, "light", "turn_on")
    events = async_capture_events(hass, "pivot_knob_turn")

    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{SUFFIX}_bank_1_value", "value": 40},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert len(calls) == 1
    assert calls[0].data == {"entity_id": "light.kitchen", "brightness_pct": 40}
    assert len(events) == 1
    assert events[0].data["bank"] == 1
    assert events[0].data["value"] == 40


async def test_knob_ignored_when_control_mode_off(hass, setup_pivot):
    hass.states.async_set("light.kitchen", "on", {"brightness": 100})
    await _assign_bank(hass, 1, "light.kitchen")
    calls = async_mock_service(hass, "light", "turn_on")

    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{SUFFIX}_bank_1_value", "value": 40},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert not calls


async def test_passive_bank_knob_does_nothing(hass, setup_pivot):
    await _assign_bank(hass, 1, "scene.movie")
    await _control_mode(hass, True)
    await hass.async_block_till_done()

    # Passive flag reflects the assignment
    assert hass.states.get(f"binary_sensor.{SUFFIX}_bank_1_passive").state == "on"

    calls = async_mock_service(hass, "scene", "turn_on")
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{SUFFIX}_bank_1_value", "value": 40},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert not calls


async def test_bank_switch_syncs_gauge_from_entity(hass, setup_pivot):
    hass.states.async_set("light.lamp", "on", {"brightness": 255})
    await _assign_bank(hass, 2, "light.lamp")
    events = async_capture_events(hass, "pivot_bank_changed")

    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{SUFFIX}_active_bank", "value": 2},
        blocking=True,
    )
    await hass.async_block_till_done()

    assert float(hass.states.get(f"number.{SUFFIX}_bank_2_value").state) == 100
    assert len(events) == 1
    assert events[0].data["bank_entity"] == "light.lamp"


async def test_sync_write_is_not_treated_as_knob_turn(hass, setup_pivot):
    """Loop prevention: a Pivot sync write must not re-apply to the entity
    or fire pivot_knob_turn."""
    entry = setup_pivot
    hass.states.async_set("light.kitchen", "on", {"brightness": 128})
    await _assign_bank(hass, 1, "light.kitchen")
    await _control_mode(hass, True)
    calls = async_mock_service(hass, "light", "turn_on")
    events = async_capture_events(hass, "pivot_knob_turn")

    await sync_value_from_entity(
        hass, "light", "light.kitchen",
        f"number.{SUFFIX}_bank_1_value",
        entry.runtime_data.sync_contexts,
    )
    await hass.async_block_till_done()

    # Gauge updated to the light's real value...
    assert float(hass.states.get(f"number.{SUFFIX}_bank_1_value").state) == 50
    # ...but nothing was applied back and no knob event fired
    assert not calls
    assert not events


async def _turn_cover_knob(hass, calls_domain="cover"):
    """Assign a cover to bank 1 and turn the knob, leaving a debounce pending."""
    hass.states.async_set("cover.blind", "open", {"current_position": 20})
    await _assign_bank(hass, 1, "cover.blind")
    await _control_mode(hass, True)
    calls = async_mock_service(hass, calls_domain, "set_cover_position")
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{SUFFIX}_bank_1_value", "value": 60},
        blocking=True,
    )
    await hass.async_block_till_done()
    return calls


async def test_pending_command_cancelled_on_unload(hass, setup_pivot):
    """Cover/climate/media commands are debounced ~400ms.

    A pending one captures its entity and value at schedule time, so if it
    survives an unload it fires at an entity the integration no longer owns.
    """
    calls = await _turn_cover_knob(hass)
    assert calls == [], "should still be waiting out the debounce"

    assert await hass.config_entries.async_unload(setup_pivot.entry_id)
    await hass.async_block_till_done()

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()

    assert calls == [], "a pending command must not fire after unload"


async def test_pending_command_cancelled_on_bank_reassignment(hass, setup_pivot):
    """Reassigning a bank must drop the command queued for the old entity."""
    calls = await _turn_cover_knob(hass)
    assert calls == []

    # Reassign bank 1 to something else before the debounce elapses.
    await _assign_bank(hass, 1, "light.kitchen")
    await hass.async_block_till_done()

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()

    assert calls == [], "must not command the entity that was just unassigned"


async def _bank_value(hass, bank: int) -> float:
    return float(hass.states.get(f"number.{SUFFIX}_bank_{bank}_value").state)


async def test_repointing_a_bank_syncs_the_new_entity_value(hass, setup_pivot):
    """The gauge must follow the new entity, not keep the old one's value.

    Re-pointing used to sync only when the NEW entity was passive, so a bank
    moved from a light to a number kept the light's brightness on the dial
    until something else happened to re-sync it.
    """
    hass.states.async_set("light.pendant", "on", {"brightness": 255})
    await _assign_bank(hass, 1, "light.pendant")
    await hass.async_block_till_done()
    # The dial sits at the light's brightness.
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{SUFFIX}_bank_1_value", "value": 100},
        blocking=True,
    )
    assert await _bank_value(hass, 1) == 100

    hass.states.async_set("input_number.battery", "57", {"min": 0, "max": 100, "step": 1})
    await _assign_bank(hass, 1, "input_number.battery")
    await hass.async_block_till_done()

    assert await _bank_value(hass, 1) == 57


async def test_repointing_syncs_a_bank_that_is_not_active(hass, setup_pivot):
    """The firmware caches every bank's value, not just the active one."""
    hass.states.async_set("light.pendant", "on", {"brightness": 255})
    await _assign_bank(hass, 3, "light.pendant")
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{SUFFIX}_bank_3_value", "value": 100},
        blocking=True,
    )
    await hass.async_block_till_done()

    hass.states.async_set("input_number.battery", "20", {"min": 0, "max": 100, "step": 1})
    await _assign_bank(hass, 3, "input_number.battery")
    await hass.async_block_till_done()

    assert await _bank_value(hass, 3) == 20


async def test_repointing_does_not_command_the_new_entity(hass, setup_pivot):
    """The sync write must not be mistaken for a knob turn.

    An untracked write to the bank value would be applied to the assigned
    entity; Pivot's own sync writes carry a tracked context and must not be.
    """
    hass.states.async_set("light.pendant", "on", {"brightness": 255})
    await _assign_bank(hass, 1, "light.pendant")
    await _control_mode(hass, True)
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": f"number.{SUFFIX}_bank_1_value", "value": 100},
        blocking=True,
    )
    await hass.async_block_till_done()

    hass.states.async_set("input_number.battery", "57", {"min": 0, "max": 100, "step": 1})
    calls = async_mock_service(hass, "input_number", "set_value")
    knob_events = async_capture_events(hass, "pivot_knob_turn")
    await _assign_bank(hass, 1, "input_number.battery")
    await hass.async_block_till_done()

    assert await _bank_value(hass, 1) == 57
    assert not calls
    assert not knob_events


async def test_a_change_during_the_apply_cooldown_is_caught_up_after_it(hass, setup_pivot, freezer):
    """Changes inside the 2 s after a knob apply are skipped, then synced once."""
    hass.states.async_set("light.kitchen", "on", {"brightness": 100})
    await _assign_bank(hass, 1, "light.kitchen")
    await _control_mode(hass, True)
    async_mock_service(hass, "light", "turn_on")
    gauge = f"number.{SUFFIX}_bank_1_value"
    # Let the assignment's own gauge sync land first, so it cannot follow the knob.
    await hass.async_block_till_done(wait_background_tasks=True)

    await hass.services.async_call("number", "set_value", {"entity_id": gauge, "value": 40}, blocking=True)
    await hass.async_block_till_done()

    # Someone dims the light elsewhere half a second later: inside the window.
    freezer.tick(timedelta(seconds=0.5))
    hass.states.async_set("light.kitchen", "on", {"brightness": 51})  # 20 %
    await hass.async_block_till_done()
    assert float(hass.states.get(gauge).state) == 40

    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert float(hass.states.get(gauge).state) == 20


async def test_no_catch_up_without_a_skipped_change(hass, setup_pivot, freezer):
    """A knob apply on its own leaves the gauge where the knob put it."""
    hass.states.async_set("light.kitchen", "on", {"brightness": 100})
    await _assign_bank(hass, 1, "light.kitchen")
    await _control_mode(hass, True)
    async_mock_service(hass, "light", "turn_on")
    gauge = f"number.{SUFFIX}_bank_1_value"
    # Let the assignment's own gauge sync land first, so it cannot follow the knob.
    await hass.async_block_till_done(wait_background_tasks=True)
    writes = async_capture_events(hass, "state_changed")

    await hass.services.async_call("number", "set_value", {"entity_id": gauge, "value": 40}, blocking=True)
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=3))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert [e for e in writes if e.data["entity_id"] == gauge][-1].data["new_state"].state == "40.0"


async def test_a_range_only_thermostat_bank_is_passive(hass, setup_pivot):
    """Home Assistant refuses a single temperature for it: don't send one."""
    from homeassistant.components.climate import ClimateEntityFeature

    hass.states.async_set("climate.hall", "heat_cool", {
        "supported_features": int(ClimateEntityFeature.TARGET_TEMPERATURE_RANGE),
        "target_temp_low": 19, "target_temp_high": 24, "min_temp": 7, "max_temp": 35,
    })
    gauge = f"number.{SUFFIX}_bank_1_value"
    await hass.services.async_call("number", "set_value", {"entity_id": gauge, "value": 60}, blocking=True)
    await _assign_bank(hass, 1, "climate.hall")
    await _control_mode(hass, True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(f"binary_sensor.{SUFFIX}_bank_1_passive").state == "on"
    # The previous value doesn't linger on the ring.
    assert float(hass.states.get(gauge).state) == 0
    calls = async_mock_service(hass, "climate", "set_temperature")
    await hass.services.async_call("number", "set_value", {"entity_id": gauge, "value": 40}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == []


async def test_a_thermostat_with_a_single_target_still_follows_the_knob(hass, setup_pivot, freezer):
    from homeassistant.components.climate import ClimateEntityFeature

    hass.states.async_set("climate.lounge", "heat", {
        "supported_features": int(ClimateEntityFeature.TARGET_TEMPERATURE),
        "temperature": 20, "min_temp": 10, "max_temp": 30, "target_temp_step": 0.5,
    })
    await _assign_bank(hass, 1, "climate.lounge")
    await _control_mode(hass, True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(f"binary_sensor.{SUFFIX}_bank_1_passive").state == "off"
    calls = async_mock_service(hass, "climate", "set_temperature")
    # Assigning it synced the gauge to its 20° (50 %); the knob moves it to 75 %.
    assert float(hass.states.get(f"number.{SUFFIX}_bank_1_value").state) == 50
    await hass.services.async_call("number", "set_value", {"entity_id": f"number.{SUFFIX}_bank_1_value", "value": 75}, blocking=True)
    await hass.async_block_till_done()
    # Climate commands are sent once the knob settles (0.4 s).
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [c.data for c in calls] == [{"entity_id": "climate.lounge", "temperature": 25.0}]
