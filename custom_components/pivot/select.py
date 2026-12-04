"""Select entities for Pivot."""
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_DEVICE_SUFFIX, get_timer_select_definitions
from .entity_base import PivotEntity
from .timers import timer_total_signal

# The length of the timer shown, in seconds, for a progress bar. Absent while
# no timer is running or paused.
ATTR_TOTAL_SECONDS = "total_seconds"

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Pivot select entities."""
    suffix: str = config_entry.data[CONF_DEVICE_SUFFIX]
    async_add_entities([
        PivotSelect(defn, config_entry)
        for defn in get_timer_select_definitions(suffix)
    ])


class PivotSelect(PivotEntity, SelectEntity):
    """
    Select entity for Pivot (timer state).

    Kept up to date by Pivot (timers.py) from the Voice PE's timer list, for
    dashboard cards and automations that want a simple idle / running /
    paused / alerting state. Its `total_seconds` attribute is the length of
    the timer shown, which can differ from the dial's duration: a voice timer
    alongside the dial's, or one shorter than a minute.
    """

    def __init__(self, definition: dict, config_entry: ConfigEntry) -> None:
        super().__init__(definition, config_entry)
        self._attr_options = definition["options"]
        self._attr_current_option: str = definition["initial"]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last and last.state in self._attr_options:
            self._attr_current_option = last.state
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, timer_total_signal(self._config_entry), self._on_timer_total
            )
        )
        self.async_write_ha_state()

    @callback
    def _on_timer_total(self, total: int | None) -> None:
        self._attr_extra_state_attributes = {} if total is None else {ATTR_TOTAL_SECONDS: total}
        self.async_write_ha_state()

    async def async_select_option(self, option: str) -> None:
        self._attr_current_option = option
        self.async_write_ha_state()
