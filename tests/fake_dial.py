"""A Pivot dial at the level Home Assistant sees it, for protocol tests.

Not the firmware: a model of its side of the protocol, built from two
sources and kept as close to them as a test allows.

- Home Assistant's half is copied from Home Assistant 2026.12's ESPHome
  integration (components/esphome/manager.py): on subscribe the current
  state is sent if the entity exists; after that a change is sent when the
  state changes, an entity that appears (no old state) is sent, and a
  removed one is sent as "None". A device-requested action is run as
  `hass.services.async_call(domain, service, data)` with no context. The
  dial's own actions (the settings push) fail while it is offline.
- The firmware's half follows home-assistant-voice.yaml: which entities it
  reads (tests/firmware_contract.json), how it parses them (ESPHome's
  homeassistant sensors publish NaN for anything that is not a number), and
  what each handler then does with the value.

`nan_guard=False` models firmware before 0.0.38, which stored the NaN.
Everything here is a model: behaviour on a real Voice PE still needs the
hardware checklist.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from pytest_homeassistant_custom_component.common import MockConfigEntry

CONTRACT = json.loads((Path(__file__).parent / "firmware_contract.json").read_text())


def _parse_number(raw: str) -> float:
    """ESPHome's homeassistant sensor: NaN for anything not a number."""
    try:
        value = float(raw)
    except ValueError:
        return math.nan
    return value


def _hex(raw: str) -> tuple[int, int, int] | None:
    """The firmware's colour parser: #RRGGBB, other characters read as 0."""
    if len(raw) != 7 or not raw.startswith("#"):
        return None

    def h(c: str) -> int:
        return int(c, 16) if c in "0123456789abcdefABCDEF" else 0

    return tuple((h(raw[i]) << 4) | h(raw[i + 1]) for i in (1, 3, 5))  # type: ignore[return-value]


@dataclass
class DialState:
    """The firmware's globals that the protocol touches (banks 0-based)."""

    bank_value: list[float] = field(default_factory=lambda: [0.0] * 4)
    active_bank: int = 0
    control_mode: bool = False
    show_control_value: bool = False
    dim_when_idle: bool = False
    mirror: list[bool] = field(default_factory=lambda: [False] * 4)
    passive: list[bool] = field(default_factory=lambda: [False] * 4)
    color: list[tuple[int, int, int]] = field(default_factory=lambda: [(40, 137, 255)] * 4)
    configured_color: list[tuple[int, int, int]] = field(default_factory=lambda: [(40, 137, 255)] * 4)


class FakeDial:
    """One Voice PE running Pivot firmware, seen from Home Assistant."""

    def __init__(
        self,
        hass: HomeAssistant,
        suffix: str,
        *,
        node: str = "home-assistant-voice-test1",
        mac: str = "aa:bb:cc:dd:ee:01",
        version: str = "0.0.38",
        reports_suffix: bool = True,
        nan_guard: bool = True,
        has_v2: bool = True,
    ) -> None:
        self.hass = hass
        self.suffix = suffix
        self.node = node
        self.mac = mac
        self.version = version
        self.reports_suffix = reports_suffix
        self.nan_guard = nan_guard
        self.has_v2 = has_v2
        self.state = DialState()
        self.connected = False
        self.received: list[tuple[str, str]] = []
        self.pushes: list[ServiceCall] = []
        self.dropped_writes = 0
        self._unsubs: list = []
        self._press_count = 0
        self.esphome_entry: MockConfigEntry | None = None
        self.device: dr.DeviceEntry | None = None
        self.button_entity_id: str | None = None
        self.suffix_entity_id: str | None = None

    # ── Registration, as the ESPHome integration does it ──────────────────

    def register(self) -> dr.DeviceEntry:
        """Add the Voice PE to Home Assistant (the ESPHome config entry)."""
        self.esphome_entry = MockConfigEntry(domain="esphome", data={"device_name": self.node})
        self.esphome_entry.add_to_hass(self.hass)
        self.device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.esphome_entry.entry_id,
            identifiers={("esphome", self.mac)},
            name=self.node,
            manufacturer="Made with Merritt",
            model="Pivot",
            sw_version=f"{self.version} (ESPHome 2026.12.2)",
        )
        reg = er.async_get(self.hass)
        button = reg.async_get_or_create(
            "event", "esphome", f"{self.mac}-event-button_press",
            config_entry=self.esphome_entry, device_id=self.device.id,
            original_device_class="button",
            suggested_object_id=f"{self.node.replace('-', '_')}_button_press",
        )
        self.button_entity_id = button.entity_id
        if self.reports_suffix:
            sensor = reg.async_get_or_create(
                "sensor", "esphome", f"{self.mac}-textsensor-pivot_device_suffix",
                config_entry=self.esphome_entry, device_id=self.device.id,
                original_name=CONTRACT["suffix_sensor"],
                suggested_object_id=f"{self.node.replace('-', '_')}_pivot_device_suffix",
            )
            self.suffix_entity_id = sensor.entity_id
        # The device's actions are registered from cached metadata, online or
        # not; calling one while it is offline fails.
        prefix = self.node.replace("-", "_")
        self.hass.services.async_register("esphome", f"{prefix}_pivot_sync_settings", self._on_push)
        if self.has_v2:
            self.hass.services.async_register("esphome", f"{prefix}_pivot_sync_settings_v2", self._on_push)
        self._publish_own_entities(available=False)
        return self.device

    def _publish_own_entities(self, available: bool) -> None:
        unavailable = "unavailable"
        self.hass.states.async_set(
            self.button_entity_id,
            "2026-12-01T00:00:00.000+00:00" if available else unavailable,
            {"device_class": "button", "event_type": "single_press"},
        )
        if self.suffix_entity_id:
            self.hass.states.async_set(self.suffix_entity_id, self.suffix if available else unavailable)

    # ── Connection ────────────────────────────────────────────────────────

    @callback
    def connect(self) -> None:
        """The Voice PE connects: subscribe to Pivot's entities."""
        self.connected = True
        self._publish_own_entities(available=True)
        for template in CONTRACT["reads"]:
            entity_id = template.format(suffix=self.suffix)
            self._unsubs.append(
                async_track_state_change_event(self.hass, [entity_id], self._on_state_event)
            )
            # "Send initial state"
            if (state := self.hass.states.get(entity_id)) is not None:
                self._receive(entity_id, state.state)

    @callback
    def disconnect(self) -> None:
        self.connected = False
        while self._unsubs:
            self._unsubs.pop()()
        self._publish_own_entities(available=False)

    @callback
    def _on_state_event(self, event) -> None:
        new, old = event.data["new_state"], event.data["old_state"]
        if new is None:
            if old is not None:
                self._receive(event.data["entity_id"], "None")
            return
        if old is not None and old.state == new.state:
            return
        self._receive(event.data["entity_id"], new.state)

    # ── What the firmware does with what it receives ──────────────────────

    def _receive(self, entity_id: str, raw: str) -> None:
        self.received.append((entity_id, raw))
        key = entity_id.split(".", 1)[1].removeprefix(f"{self.suffix}_")
        s = self.state
        if key.startswith("bank_") and key.endswith("_value"):
            bank = int(key.split("_")[1]) - 1
            value = _parse_number(raw)
            if math.isnan(value) and self.nan_guard:
                return
            s.bank_value[bank] = value
        elif key == "active_bank":
            value = _parse_number(raw)
            if math.isnan(value):
                # Firmware 0.0.38+ stops here; older firmware converted NaN
                # to int (undefined behaviour). Neither moves the bank.
                return
            bank = round(value) - 1
            if 0 <= bank <= 3:
                s.active_bank = bank
        elif key.endswith("_passive") or key in ("control_mode", "show_control_value", "dim_when_idle") or key.endswith("_mirror_light"):
            if raw not in ("on", "off"):
                return  # homeassistant binary sensor: ignored
            on = raw == "on"
            if key.endswith("_passive"):
                s.passive[int(key.split("_")[1]) - 1] = on
            elif key.endswith("_mirror_light"):
                s.mirror[int(key.split("_")[1]) - 1] = on
            else:
                setattr(s, key, on)
        elif key.endswith("_configured_color"):
            if (rgb := _hex(raw)) is not None:
                s.configured_color[int(key.split("_")[1]) - 1] = rgb
        elif key.endswith("_color"):
            if (rgb := _hex(raw)) is not None:
                s.color[int(key.split("_")[1]) - 1] = rgb

    async def _on_push(self, call: ServiceCall) -> None:
        if not self.connected:
            raise HomeAssistantError(f"{self.node} is not connected")
        self.pushes.append(call)
        d, s = call.data, self.state
        s.control_mode = d["control_mode_in"]
        s.show_control_value = d["show_control_value_in"]
        s.dim_when_idle = d["dim_when_idle_in"]
        for b in range(4):
            s.mirror[b] = d[f"bank_mirror_{b + 1}_in"]
            s.passive[b] = d[f"bank_passive_{b + 1}_in"]
        if "active_bank_in" in d:
            ab = d["active_bank_in"] - 1
            if 0 <= ab <= 3:
                s.active_bank = ab
            for b in range(4):
                v = d[f"bank_value_{b + 1}_in"]
                if not (math.isnan(v) and self.nan_guard):
                    s.bank_value[b] = max(0.0, min(100.0, v)) if self.nan_guard else v
                if (rgb := _hex(d[f"bank_color_{b + 1}_in"])) is not None:
                    s.color[b] = rgb
                if (rgb := _hex(d[f"bank_configured_color_{b + 1}_in"])) is not None:
                    s.configured_color[b] = rgb

    # ── What the user does ────────────────────────────────────────────────

    async def _action(self, domain: str, service: str, data: dict) -> None:
        """A homeassistant.action from the firmware: lost while offline."""
        if not self.connected:
            self.dropped_writes += 1
            return
        await self.hass.services.async_call(domain, service, data, blocking=True)
        await self.hass.async_block_till_done()

    async def turn(self, detents: int) -> None:
        """Turn the knob in Control Mode; the debounced write sends the end value."""
        s = self.state
        bank = s.active_bank
        if s.passive[bank] or not s.control_mode:
            return
        current = s.bank_value[bank]
        if math.isnan(current):
            if not self.nan_guard:
                return  # min/max with NaN stay NaN: the knob is frozen
            current = 0.0
        s.bank_value[bank] = max(0.0, min(100.0, current + 2.0 * detents))
        await self._action(
            "number", "set_value",
            {"entity_id": f"number.{self.suffix}_bank_{bank + 1}_value", "value": s.bank_value[bank]},
        )

    async def switch_bank(self, step: int = 1) -> None:
        """Hold and turn: the new bank is reported straight away."""
        s = self.state
        s.active_bank = (s.active_bank + step) % 4
        await self._action(
            "number", "set_value",
            {"entity_id": f"number.{self.suffix}_active_bank", "value": float(s.active_bank + 1)},
        )

    async def double_press(self) -> None:
        s = self.state
        s.control_mode = not s.control_mode
        await self._action(
            "switch", "turn_on" if s.control_mode else "turn_off",
            {"entity_id": f"switch.{self.suffix}_control_mode"},
        )

    async def press(self, event_type: str = "single_press") -> None:
        """The button's event entity fires (only while connected)."""
        if not self.connected:
            return
        self._press_count += 1
        self.hass.states.async_set(
            self.button_entity_id,
            f"2026-12-01T00:{self._press_count // 60:02d}:{self._press_count % 60:02d}.000+00:00",
            {"device_class": "button", "event_type": event_type},
        )
        await self.hass.async_block_till_done()
