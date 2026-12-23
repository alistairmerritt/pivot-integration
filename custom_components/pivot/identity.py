"""Check the device_suffix the firmware reports against the Pivot entry's.

The firmware reaches Pivot's entities by the `device_suffix` it was built
with; the entry creates them under the suffix typed in at setup. Nothing
checked the two matched, and a mismatch fails silently: the button still
works (it is matched by device) but the knob and settings go to entities
that don't exist. Two dials built with the same suffix fail just as
quietly: both drive, and show, one set of entities.

Pivot firmware 0.0.38 and later reports its suffix in a diagnostic sensor,
"Pivot device suffix". With it, Pivot pre-fills the right suffix at setup,
refuses one that can't work, and raises a Repairs notice for a mismatch or
a suffix two dials share. Older firmware reports nothing, and nothing is
checked.
"""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.start import async_at_started

from .const import CONF_DEVICE_ID, CONF_DEVICE_SUFFIX, DOMAIN, make_suffix

_LOGGER = logging.getLogger(__name__)

# The firmware's text sensor: object ID and name.
SUFFIX_SENSOR_KEY = "pivot_device_suffix"
SUFFIX_SENSOR_NAME = "pivot device suffix"

HELP_URL = "https://alistairmerritt.github.io/pivot/help/#the-device-suffix-mismatch--entities-have-wrong-ids"


def _is_suffix_sensor(reg: er.RegistryEntry) -> bool:
    return reg.domain == "sensor" and (
        (reg.unique_id or "").endswith(SUFFIX_SENSOR_KEY)
        or (reg.original_name or "").strip().lower() == SUFFIX_SENSOR_NAME
    )


def _suffix_from_state(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    if state is None or state.state in ("", STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    # The same normalisation the config flow applies to a typed suffix.
    return make_suffix(state.state) or None


def suffix_sensors(hass: HomeAssistant) -> dict[str, str]:
    """Every ESPHome device's suffix sensor: entity ID -> device ID."""
    ent_reg = er.async_get(hass)
    found: dict[str, str] = {}
    for esphome_entry in hass.config_entries.async_entries("esphome"):
        for reg in er.async_entries_for_config_entry(ent_reg, esphome_entry.entry_id):
            if reg.device_id and _is_suffix_sensor(reg):
                found[reg.entity_id] = reg.device_id
    return found


def reported_suffix(hass: HomeAssistant, device_id: str | None) -> str | None:
    """The suffix the device's firmware reports, or None if it reports none."""
    if not device_id:
        return None
    for reg in er.async_entries_for_device(er.async_get(hass), device_id):
        if _is_suffix_sensor(reg):
            return _suffix_from_state(hass, reg.entity_id)
    return None


def mismatch_issue_id(entry: ConfigEntry) -> str:
    return f"suffix_mismatch_{entry.entry_id}"


def shared_issue_id(entry: ConfigEntry) -> str:
    return f"suffix_shared_{entry.entry_id}"


def _device_name(hass: HomeAssistant, device_id: str) -> str:
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return device_id
    return (
        getattr(device, "name_by_user", None) or getattr(device, "name", None) or device_id
    )


def setup_identity_check(hass: HomeAssistant, entry: ConfigEntry) -> list[CALLBACK_TYPE]:
    """Keep the two Repairs notices in line with what the firmware reports.

    Re-checked when any Voice PE's suffix sensor changes (it is published
    shortly after boot, so after a reflash too) and when one is added or
    removed. A sensor that is unavailable proves nothing either way, so
    an existing notice stays until a real value says otherwise.
    """
    device_id = entry.data.get(CONF_DEVICE_ID)
    suffix = entry.data[CONF_DEVICE_SUFFIX]
    mismatch_id = mismatch_issue_id(entry)
    shared_id = shared_issue_id(entry)
    tracker: list[CALLBACK_TYPE] = []

    @callback
    def _check() -> None:
        sensors = suffix_sensors(hass)
        # This dial's own firmware.
        own_sensors = [entity_id for entity_id, dev in sensors.items() if dev == device_id]
        own = _suffix_from_state(hass, own_sensors[0]) if own_sensors else None
        if not own_sensors:
            # Firmware that reports no suffix (before 0.0.38, or reflashed
            # back to it): nothing to compare, so no notice either.
            ir.async_delete_issue(hass, DOMAIN, mismatch_id)
        elif own is not None:
            if own != suffix:
                ir.async_create_issue(
                    hass, DOMAIN, mismatch_id,
                    is_fixable=False,
                    learn_more_url=HELP_URL,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key="suffix_mismatch",
                    translation_placeholders={
                        "name": entry.title, "firmware": own, "entry": suffix,
                    },
                )
            else:
                ir.async_delete_issue(hass, DOMAIN, mismatch_id)

        # Any other Voice PE built with this entry's suffix.
        others = [
            dev for entity_id, dev in sensors.items()
            if dev != device_id and _suffix_from_state(hass, entity_id) == suffix
        ]
        known = [
            dev for entity_id, dev in sensors.items()
            if dev != device_id and _suffix_from_state(hass, entity_id) is not None
        ]
        if others:
            ir.async_create_issue(
                hass, DOMAIN, shared_id,
                is_fixable=False,
                learn_more_url=HELP_URL,
                severity=ir.IssueSeverity.ERROR,
                translation_key="suffix_shared",
                translation_placeholders={
                    "name": entry.title,
                    "suffix": suffix,
                    "other": ", ".join(sorted(_device_name(hass, dev) for dev in others)),
                },
            )
        elif len(known) == len([d for d in sensors.values() if d != device_id]):
            # Every other dial reports a value, and none is this suffix.
            ir.async_delete_issue(hass, DOMAIN, shared_id)

    tracked: set[str] = set()

    @callback
    def _track() -> None:
        while tracker:
            tracker.pop()()
        sensors = suffix_sensors(hass)
        tracked.clear()
        tracked.update(sensors)
        if sensors:
            tracker.append(
                async_track_state_change_event(hass, list(sensors), _on_sensor_changed)
            )

    @callback
    def _on_sensor_changed(_event: Event) -> None:
        _check()

    @callback
    def _on_registry_updated(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        """A suffix sensor added, removed or renamed. Every other registry
        change is ignored without a rescan: there are many, on a busy system."""
        entity_id = event.data.get("entity_id") or ""
        old_entity_id = event.data.get("old_entity_id")
        if entity_id not in tracked and old_entity_id not in tracked:
            if not entity_id.startswith("sensor."):
                return
            reg = er.async_get(hass).async_get(entity_id)
            if reg is None or reg.platform != "esphome" or not _is_suffix_sensor(reg):
                return
        _track()
        _check()

    @callback
    def _on_started(_hass: HomeAssistant) -> None:
        _track()
        _check()

    @callback
    def _stop_tracking() -> None:
        while tracker:
            tracker.pop()()

    _track()
    _check()
    return [
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _on_registry_updated),
        async_at_started(hass, _on_started),
        _stop_tracking,
    ]
