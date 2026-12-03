"""Tests for the dashboard-card delivery and the timer services."""

import pytest
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pivot import cards, services
from custom_components.pivot.const import DOMAIN

from .const import ENTRY_DATA, SUFFIX


class _UrlSet:
    """Stand-in for the frontend's UrlManager (the real one needs hass_frontend)."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def add(self, url: str) -> None:
        self.urls.append(url)


async def test_cards_registered_and_served(hass, hass_client):
    """The bundle is served from the integration and added as an extra module."""
    assert await async_setup_component(hass, "http", {})
    url_set = _UrlSet()
    hass.data[DATA_EXTRA_MODULE_URL] = url_set

    await cards.async_register_frontend(hass)
    await cards.async_register_frontend(hass)  # second call is a no-op

    assert len(url_set.urls) == 1
    url = url_set.urls[0]
    assert url.startswith(f"{cards.CARDS_URL}?v=")
    client = await hass_client()
    resp = await client.get(cards.CARDS_URL)
    assert resp.status == 200
    body = await resp.text()
    assert "pivot-device-card" in body


async def test_cards_skipped_without_frontend(hass, setup_pivot):
    """Without the frontend (as in these tests) Pivot still sets up normally."""
    assert DATA_EXTRA_MODULE_URL not in hass.data
    assert hass.services.has_service(DOMAIN, services.SERVICE_TIMER_TOGGLE)
    assert hass.services.has_service(DOMAIN, services.SERVICE_TIMER_CANCEL)


@pytest.fixture
async def pivot_with_timer(hass):
    """A Pivot entry with the (normally disabled) timer entities enabled and bank 4 = timer."""
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA), title="Test VPE")
    entry.add_to_hass(hass)
    reg = er.async_get(hass)
    for platform, key in (
        ("select", "timer_state"),
        ("number", "timer_duration"),
        ("text", "timer_end"),
    ):
        reg.async_get_or_create(
            platform, DOMAIN, f"pivot_{SUFFIX}_{key}",
            config_entry=entry, suggested_object_id=f"{SUFFIX}_{key}",
        )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(
        "text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_4_entity", "value": "timer"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(f"select.{SUFFIX}_timer_state") is not None
    return entry


async def test_timer_toggle_makes_the_timer_bank_active(hass, pivot_with_timer):
    presses = []
    hass.bus.async_listen("pivot_button_press", presses.append)
    await hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX}, blocking=True)
    await hass.async_block_till_done()
    assert float(hass.states.get(f"number.{SUFFIX}_active_bank").state) == 4
    # It acts on the timer directly now (see test_timers.py), not through a
    # pretend button press for a blueprint to pick up.
    assert presses == []


async def test_timer_toggle_explicit_bank(hass, pivot_with_timer):
    await hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX, "bank": 2}, blocking=True)
    await hass.async_block_till_done()
    assert float(hass.states.get(f"number.{SUFFIX}_active_bank").state) == 2


async def test_timer_toggle_rejects_unknown_device(hass, pivot_with_timer):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "timer_toggle", {"device": "nope"}, blocking=True)


async def test_timer_toggle_rejects_device_without_timer_bank(hass, setup_pivot):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX}, blocking=True)


async def test_timer_cancel_does_nothing_when_idle(hass, pivot_with_timer):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": f"number.{SUFFIX}_active_bank", "value": 1}, blocking=True,
    )
    await hass.services.async_call(DOMAIN, "timer_cancel", {"device": SUFFIX}, blocking=True)
    await hass.async_block_till_done()
    # Nothing to cancel, so it doesn't even switch the dial to the timer bank.
    assert float(hass.states.get(f"number.{SUFFIX}_active_bank").state) == 1
