"""A bank entity that is not an entity ID is refused visibly, not silently."""
import pytest
from homeassistant.exceptions import ServiceValidationError

from .const import SUFFIX

BANK = f"text.{SUFFIX}_bank_1_entity"


@pytest.mark.parametrize("value", ["Kitchen light", "light", "light.Kitchen", "light.kitchen lamp"])
async def test_invalid_bank_entity_raises(hass, setup_pivot, value):
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("text", "set_value", {"entity_id": BANK, "value": value}, blocking=True)
    assert err.value.translation_key == "invalid_bank_entity"
    assert hass.states.get(BANK).state == ""


@pytest.mark.parametrize("value", ["light.kitchen", "timer", ""])
async def test_valid_bank_values_are_kept(hass, setup_pivot, value):
    await hass.services.async_call("text", "set_value", {"entity_id": BANK, "value": value}, blocking=True)
    assert hass.states.get(BANK).state == value


async def test_colour_texts_are_not_entity_checked(hass, setup_pivot):
    colour = f"text.{SUFFIX}_bank_1_color"
    await hass.services.async_call("text", "set_value", {"entity_id": colour, "value": "#123456"}, blocking=True)
    assert hass.states.get(colour).state == "#123456"
