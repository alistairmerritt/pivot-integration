"""Diagnostics download."""
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pivot.const import CONF_DEVICE_ID, DOMAIN
from custom_components.pivot.diagnostics import async_get_config_entry_diagnostics

from .const import ENTRY_DATA, ESPHOME_NAME, SUFFIX


async def test_diagnostics_report_link_firmware_and_entities(hass):
    esphome = MockConfigEntry(domain="esphome", data={"device_name": ESPHOME_NAME, "noise_psk": "secret-key"})
    esphome.add_to_hass(hass)
    vpe = dr.async_get(hass).async_get_or_create(
        config_entry_id=esphome.entry_id, identifiers={("esphome", "aa:bb")},
        name="Test VPE", manufacturer="Made with Merritt", model="Pivot", sw_version="0.0.34",
    )
    entry = MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, CONF_DEVICE_ID: vpe.id}, title="Test VPE")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["suffix"] == SUFFIX
    assert diag["linked_device"]["sw_version"] == "0.0.34"
    assert diag["esphome_node_name"] == ESPHOME_NAME
    assert diag["sync_actions_registered"] == {"pivot_sync_settings": False, "pivot_sync_settings_v2": False}
    ids = [e["entity_id"] for e in diag["entities"]]
    assert f"switch.{SUFFIX}_control_mode" in ids
    assert f"number.{SUFFIX}_bank_1_value" in ids
    # The ESPHome entry's secrets are never included.
    assert "secret-key" not in str(diag)
