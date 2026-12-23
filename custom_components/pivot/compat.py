"""Check the linked Voice PE runs Pivot firmware this release works with.

The integration and the firmware are installed separately (the Marketplace
and ESPHome Device Builder), so they drift apart: a dial left on an old
firmware, or a Voice PE added to Pivot before Pivot firmware was installed on
it. Both used to fail quietly, with the timer misbehaving or the knob doing
nothing. Pivot firmware reports its version through ESPHome's `project:`,
which Home Assistant shows on the device: model "Pivot", maker "Made with
Merritt", firmware "0.0.37 (ESPHome 2026.12.2)". A Repairs notice is raised
while the device reports anything older or anything else, and cleared once it
reports a supported version.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir

from .const import CONF_DEVICE_ID, DOMAIN

# The oldest firmware this release works with. 0.0.36 drops the timers it
# holds when Home Assistant connects, which the timer relies on (timers.py,
# RESEND_DELAYS); with older firmware a finished or cancelled timer can stay
# on the ring.
MIN_FIRMWARE: tuple[int, int, int] = (0, 0, 36)

# ESPHome `project: name: "Made with Merritt.Pivot"`, split by Home Assistant
# into the device's manufacturer and model.
PIVOT_MODEL = "Pivot"

HELP_URL = "https://alistairmerritt.github.io/pivot/help/#pivot-says-the-firmware-is-too-old-or-not-pivot-firmware"

# "0.0.37 (ESPHome 2026.12.2)": a project's version, then ESPHome's. A device
# without `project:` shows ESPHome's own version and build time instead,
# "2026.9.0 (Sep 16 2026, 10:00:00)", which is not a firmware version at all.
_VERSION_RE = re.compile(r"^\s*(\d+)\.(\d+)\.(\d+)(?:\s*\((?P<suffix>[^)]*)\))?\s*$")


def firmware_version(sw_version: str | None) -> tuple[int, int, int] | None:
    """The project version in a device's firmware string, or None.

    None as well for ESPHome's own version, shown by firmware that has no
    `project:` (Pivot before v0.0.30 among them).
    """
    match = _VERSION_RE.match(sw_version or "")
    if match is None:
        return None
    suffix = match.group("suffix")
    if suffix is not None and not suffix.startswith("ESPHome"):
        return None
    major, minor, patch = (int(g) for g in match.groups()[:3])
    return major, minor, patch


def version_text(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


@dataclass(frozen=True)
class FirmwareCheck:
    """What the linked device reports, against what this release needs."""

    status: str  # ok | old | other | unknown
    found: str = ""
    version: tuple[int, int, int] | None = None

    @property
    def supported(self) -> bool:
        return self.status in ("ok", "unknown")


def check_firmware(device: Any) -> FirmwareCheck:
    """Compare a device registry entry with MIN_FIRMWARE.

    "unknown" while the device has not reported anything yet (it has never
    connected), so nothing is raised before there is something to go on.
    """
    if device is None:
        return FirmwareCheck("unknown")
    sw_version = getattr(device, "sw_version", None)
    model = getattr(device, "model", None)
    if not sw_version or model is None:
        return FirmwareCheck("unknown")
    version = firmware_version(sw_version)
    if model == PIVOT_MODEL:
        if version is None:
            return FirmwareCheck("unknown")
        found = f"Pivot firmware v{version_text(version)}"
        if version < MIN_FIRMWARE:
            return FirmwareCheck("old", found, version)
        return FirmwareCheck("ok", found, version)
    if version is None:
        # No project: Pivot firmware before v0.0.30, or other ESPHome firmware.
        esphome = sw_version.split(" ", 1)[0]
        return FirmwareCheck(
            "other", f"firmware that does not report a Pivot version (ESPHome {esphome})"
        )
    maker = getattr(device, "manufacturer", None) or ""
    name = f"{maker} {model}".strip()
    return FirmwareCheck("other", f"{name} firmware {version_text(version)}", version)


def firmware_issue_id(entry: ConfigEntry) -> str:
    return f"firmware_unsupported_{entry.entry_id}"


def setup_firmware_check(hass: HomeAssistant, entry: ConfigEntry) -> list[CALLBACK_TYPE]:
    """Raise or clear the Repairs notice now, and whenever the device changes.

    The device registry entry changes when the device reconnects after a
    firmware install, which is when its firmware version changes.
    """
    device_id = entry.data.get(CONF_DEVICE_ID)
    if not device_id:
        return []
    issue_id = firmware_issue_id(entry)

    @callback
    def _check() -> None:
        result = check_firmware(dr.async_get(hass).async_get(device_id))
        if result.supported:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            learn_more_url=HELP_URL,
            severity=ir.IssueSeverity.WARNING,
            translation_key="firmware_unsupported",
            translation_placeholders={
                "name": entry.title,
                "found": result.found,
                "minimum": version_text(MIN_FIRMWARE),
            },
        )

    @callback
    def _is_ours(event_data: dr.EventDeviceRegistryUpdatedData) -> bool:
        return event_data.get("device_id") == device_id

    @callback
    def _on_device_updated(_event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        _check()

    _check()
    return [
        hass.bus.async_listen(
            dr.EVENT_DEVICE_REGISTRY_UPDATED, _on_device_updated, event_filter=_is_ours
        )
    ]
