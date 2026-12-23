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


# A colour the firmware can't read used to be stored and sent to the device,
# which parses #RRGGBB and turns anything that isn't a hex digit into 0: the
# bank went black. Home Assistant now refuses it before it gets that far.
COLOURS = (f"text.{SUFFIX}_bank_2_color", f"text.{SUFFIX}_bank_2_configured_color")


@pytest.mark.parametrize("entity_id", COLOURS)
@pytest.mark.parametrize("value", ["red", "#GGGGGG", "#12345", "123456", "#12 456", ""])
async def test_colour_texts_refuse_what_the_firmware_cannot_read(hass, setup_pivot, entity_id, value):
    before = hass.states.get(entity_id).state
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "text", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
        )
    assert hass.states.get(entity_id).state == before


@pytest.mark.parametrize("entity_id", COLOURS)
@pytest.mark.parametrize("value", ["#00ff7f", "#00FF7F", "#000000"])
async def test_colour_texts_take_hex_colours(hass, setup_pivot, entity_id, value):
    await hass.services.async_call(
        "text", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )
    assert hass.states.get(entity_id).state == value


async def test_colour_picker_and_mirror_still_write_valid_colours(hass, setup_pivot):
    """The two writers Pivot itself has keep working under the pattern."""
    await hass.services.async_call(
        "light", "turn_on",
        {"entity_id": f"light.{SUFFIX}_bank_1_color_light", "rgb_color": [1, 2, 255]},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(f"text.{SUFFIX}_bank_1_color").state == "#0102FF"
    assert hass.states.get(f"text.{SUFFIX}_bank_1_configured_color").state == "#0102FF"
