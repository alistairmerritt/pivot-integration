"""The Repairs notice for a Voice PE whose firmware this release can't use.

What the device registry holds is exactly what Home Assistant's ESPHome
integration writes (esphome/manager.py, async_get_manufacturer_model and
_async_setup_device_registry):

- Pivot firmware 0.0.30+: manufacturer "Made with Merritt", model "Pivot",
  sw_version "0.0.37 (ESPHome 2026.12.2)".
- the stock Voice PE firmware: "Nabu Casa", "Home Assistant Voice PE",
  "26.9.0 (ESPHome 2026.9.1)".
- firmware with no `project:` (Pivot before 0.0.30): "espressif", the board,
  "2026.9.0 (Sep 16 2026, 10:00:00)".
"""
from types import SimpleNamespace

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pivot.compat import (
    MIN_FIRMWARE,
    check_firmware,
    firmware_issue_id,
)
from custom_components.pivot.const import CONF_DEVICE_ID, DOMAIN
from custom_components.pivot.diagnostics import async_get_config_entry_diagnostics

from .const import ENTRY_DATA, ESPHOME_NAME

PIVOT_37 = {"manufacturer": "Made with Merritt", "model": "Pivot", "sw_version": "0.0.37 (ESPHome 2026.12.2)"}
PIVOT_34 = {"manufacturer": "Made with Merritt", "model": "Pivot", "sw_version": "0.0.34 (ESPHome 2026.11.2)"}
STOCK = {"manufacturer": "Nabu Casa", "model": "Home Assistant Voice PE", "sw_version": "26.9.0 (ESPHome 2026.9.1)"}
NO_PROJECT = {"manufacturer": "espressif", "model": "esp32-s3-devkitc-1", "sw_version": "2026.9.0 (Sep 16 2026, 10:00:00)"}


@pytest.mark.parametrize(
    ("fields", "status", "found"),
    [
        (PIVOT_37, "ok", "Pivot firmware v0.0.37"),
        ({**PIVOT_37, "sw_version": "0.0.36 (ESPHome 2026.11.2)"}, "ok", "Pivot firmware v0.0.36"),
        (PIVOT_34, "old", "Pivot firmware v0.0.34"),
        (STOCK, "other", "Nabu Casa Home Assistant Voice PE firmware 26.9.0"),
        (NO_PROJECT, "other", "firmware that does not report a Pivot version (ESPHome 2026.9.0)"),
        # Never connected yet: nothing to judge.
        ({"manufacturer": None, "model": None, "sw_version": None}, "unknown", ""),
        ({**PIVOT_37, "sw_version": "dev"}, "unknown", ""),
    ],
)
def test_check_firmware(fields, status, found):
    result = check_firmware(SimpleNamespace(**fields))
    assert (result.status, result.found) == (status, found)


def test_minimum_is_the_firmware_that_drops_stale_timers():
    assert MIN_FIRMWARE == (0, 0, 36)


async def _entry_for(hass, **fields):
    esphome = MockConfigEntry(domain="esphome", data={"device_name": ESPHOME_NAME})
    esphome.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=esphome.entry_id, identifiers={("esphome", "aa:bb:cc:00:0a:01")},
        name="Kitchen VPE", **fields,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, CONF_DEVICE_ID: device.id}, title="Kitchen VPE")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, device


def _issue(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, firmware_issue_id(entry))


async def test_no_notice_for_supported_firmware(hass):
    entry, _ = await _entry_for(hass, **PIVOT_37)
    assert _issue(hass, entry) is None


async def test_old_firmware_raises_a_notice_that_clears_after_an_update(hass):
    entry, device = await _entry_for(hass, **PIVOT_34)
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == "firmware_unsupported"
    assert issue.translation_placeholders == {
        "name": "Kitchen VPE", "found": "Pivot firmware v0.0.34", "minimum": "0.0.36",
    }

    # Installing new firmware: the device reconnects and reports it.
    dr.async_get(hass).async_update_device(device.id, sw_version="0.0.37 (ESPHome 2026.12.2)")
    await hass.async_block_till_done()
    assert _issue(hass, entry) is None


async def test_stock_firmware_raises_a_notice(hass):
    """Pivot added to a Voice PE before Pivot firmware was installed on it."""
    entry, _ = await _entry_for(hass, **STOCK)
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders["found"] == "Nabu Casa Home Assistant Voice PE firmware 26.9.0"


async def test_a_device_that_has_not_reported_yet_raises_nothing(hass):
    entry, device = await _entry_for(hass)
    assert _issue(hass, entry) is None
    # ... until it connects with old firmware.
    dr.async_get(hass).async_update_device(device.id, **PIVOT_34)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is not None


async def test_the_notice_goes_with_the_entry(hass):
    entry, _ = await _entry_for(hass, **PIVOT_34)
    assert _issue(hass, entry) is not None
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is None


async def test_unloaded_entries_stop_checking(hass):
    entry, device = await _entry_for(hass, **PIVOT_37)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    dr.async_get(hass).async_update_device(device.id, **PIVOT_34)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is None


async def test_diagnostics_include_the_firmware_check(hass):
    entry, _ = await _entry_for(hass, **PIVOT_34)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["firmware"] == {
        "status": "old", "found": "Pivot firmware v0.0.34", "minimum": "0.0.36",
    }
