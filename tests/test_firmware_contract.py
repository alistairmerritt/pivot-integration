"""The integration's side of its contract with the firmware.

tests/firmware_contract.json is a copy of the firmware repository's
ci/contract.json, which that repository's CI keeps in line with
home-assistant-voice.yaml. These tests check the integration creates every
entity the firmware reads and writes, under the entity ID it uses, and calls
the firmware's actions with exactly their arguments. A change on either side
that the other doesn't follow fails here or there, instead of on a dial.
"""
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pivot import compat, identity
from custom_components.pivot.const import CONF_DEVICE_ID, DOMAIN
from custom_components.pivot.device_sync import SYNC_ACTION, SYNC_ACTION_V2

from .const import ENTRY_DATA, SUFFIX
from .fake_dial import CONTRACT, FakeDial

PY_TYPES = {"bool": (bool,), "int": (int,), "float": (int, float), "string": (str,)}


async def _setup_with_dial(hass, **dial_kwargs):
    dial = FakeDial(hass, SUFFIX, **dial_kwargs)
    device = dial.register()
    dial.connect()
    hass.set_state(CoreState.starting)
    entry = MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, CONF_DEVICE_ID: device.id}, title="Test VPE")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    return entry, dial


async def test_every_entity_the_firmware_reads_or_writes_exists(hass):
    await _setup_with_dial(hass)
    wanted = set(CONTRACT["reads"]) | {w["entity_id"] for w in CONTRACT["writes"]}
    missing = sorted(t for t in wanted if hass.states.get(t.format(suffix=SUFFIX)) is None)
    assert missing == []


async def test_every_write_the_firmware_makes_is_accepted(hass):
    """The firmware's homeassistant.action calls succeed on Pivot's entities."""
    await _setup_with_dial(hass)
    for write in CONTRACT["writes"]:
        domain, service = write["action"].split(".")
        entity_id = write["entity_id"].format(suffix=SUFFIX)
        data = {"entity_id": entity_id}
        if service == "set_value":
            data["value"] = 2.0  # a valid bank value and a valid active bank
        await hass.services.async_call(domain, service, data, blocking=True)


async def test_settings_push_sends_exactly_the_firmware_arguments(hass):
    _, dial = await _setup_with_dial(hass)
    assert dial.pushes, "the settings push did not reach the dial"
    call = dial.pushes[-1]
    assert call.service.endswith(SYNC_ACTION_V2)
    expected = CONTRACT["actions"][SYNC_ACTION_V2]
    assert set(call.data) == set(expected)
    for name, kind in expected.items():
        value = call.data[name]
        assert isinstance(value, PY_TYPES[kind]), (name, kind, value)
        if kind != "bool":
            assert not isinstance(value, bool), (name, value)


async def test_v1_fallback_sends_exactly_the_v1_arguments(hass):
    """Firmware with only the v1 action (before v2 existed)."""
    _, dial = await _setup_with_dial(hass, has_v2=False)
    assert dial.pushes
    call = dial.pushes[-1]
    assert call.service.endswith(SYNC_ACTION)
    assert set(call.data) == set(CONTRACT["actions"][SYNC_ACTION])


def test_the_integration_handles_the_press_types_the_firmware_sends():
    # button.py acts on these two; the rest are passed on in pivot_button_press.
    assert {"single_press", "long_press"} <= set(CONTRACT["button_event_types"])


def test_the_suffix_sensor_name_matches():
    assert CONTRACT["suffix_sensor"].strip().lower() == identity.SUFFIX_SENSOR_NAME


def test_the_minimum_firmware_is_not_newer_than_the_contract():
    recorded = compat.firmware_version(CONTRACT["version"])
    assert recorded is not None and recorded >= compat.MIN_FIRMWARE
