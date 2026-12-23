"""Tests for spoken value announcements."""
from custom_components.pivot.announcements import format_value_announcement

BLIND = {"supported_features": 15, "current_position": 40}
GARAGE = {"supported_features": 3}


async def test_positional_cover_announces_percent(hass):
    hass.states.async_set("cover.blind", "open", BLIND)
    assert format_value_announcement(hass, "cover.blind", 50) == "50 percent open."
    assert format_value_announcement(hass, "cover.blind", 0) == "Closing."
    assert format_value_announcement(hass, "cover.blind", 100) == "Opening."


async def test_open_close_only_cover_is_never_announced(hass):
    """The knob does nothing to these covers, so it must not claim it did."""
    for state in ("open", "closed"):
        hass.states.async_set("cover.garage", state, GARAGE)
        for value in (0, 50, 100):
            assert format_value_announcement(hass, "cover.garage", value) is None


async def test_thermostat_announces_the_temperature_it_was_set_to(hass):
    """Snapped to the thermostat's step, as the knob sets it: 21.5, not 21."""
    hass.states.async_set("climate.room", "heat", {"min_temp": 7, "max_temp": 35, "target_temp_step": 0.5, "supported_features": 1})
    # 7 + 0.52 * 28 = 21.56, set as 21.5
    assert format_value_announcement(hass, "climate.room", 52) == "Temperature 21.5 degrees."
    assert format_value_announcement(hass, "climate.room", 50) == "Temperature 21 degrees."
    hass.states.async_set("climate.room", "heat", {"min_temp": 45, "max_temp": 95, "target_temp_step": 1, "supported_features": 1})
    assert format_value_announcement(hass, "climate.room", 51) == "Temperature 70 degrees."


async def test_number_announces_the_value_the_knob_set(hass):
    """Not the entity's state when the announcement fires: on a slow device
    that is still the old value, and an input_number's "47.0" was spoken as
    "forty-seven point zero"."""
    hass.states.async_set(
        "input_number.target", "12.0",  # the old value, not yet updated
        {"min": 0, "max": 100, "step": 1, "unit_of_measurement": "%"},
    )
    assert format_value_announcement(hass, "input_number.target", 47) == "Set to 47 %."
    hass.states.async_set("number.speed", "3", {"min": 1, "max": 5, "step": 0.5})
    # 1 + 0.6 * 4 = 3.4, snapped to 3.5 as the knob sets it
    assert format_value_announcement(hass, "number.speed", 60) == "Set to 3.5."


async def test_number_with_an_unreadable_range_says_nothing(hass):
    hass.states.async_set("number.odd", "3", {"min": "low", "max": 5, "step": 1})
    assert format_value_announcement(hass, "number.odd", 60) is None
