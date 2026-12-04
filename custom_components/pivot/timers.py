"""The Pivot timer, run on the Voice PE's own Home Assistant timer list.

Home Assistant 2026.12 keeps an ESPHome voice satellite's timers in a
`timer_list` entity on the device. The Voice PE shows the soonest-finishing
one on its LED ring and rings when one finishes. Voice, dashboards and
automations all share those timers, so Pivot uses them too, and only adds
what the dial needs on top:

- On the timer bank, turning the knob while nothing is running sets the
  duration (bank_control.py), and Pivot says it once the knob settles.
- A press starts a timer of that duration, or pauses or resumes the one on
  the ring. A long press cancels it. Pivot speaks each of these.
- A timer left paused for 15 minutes is cancelled.
- A press within 3 seconds of an alarm being stopped, or a timer being
  cancelled, does not start a new one.
- Pivot keeps `select.<suffix>_timer_state` (with the shown timer's length
  in its `total_seconds` attribute), `text.<suffix>_timer_end` and the timer
  bank's gauge up to date from the timer list, so the dashboard cards and any
  automations reading them keep working.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import re
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.timer_list import (
    DOMAIN as TIMER_LIST_DOMAIN,
)
from homeassistant.components.timer_list import (
    TimerItem,
    TimerListEvent,
    TimerListEventType,
    TimerStatus,
    async_get_timer_list_entity,
    entity_became_available,
)
from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNAVAILABLE
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .announcements import do_tts
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_SUFFIX,
    CONF_TIMER_SWITCH_BANK,
    DOMAIN,
    NUM_BANKS,
)

if TYPE_CHECKING:
    from homeassistant.components.timer_list import TimerListEntity
    from homeassistant.config_entries import ConfigEntry

    from .entity_mappings import SyncContextTracker

_LOGGER = logging.getLogger(__name__)

PAUSED_EXPIRY = timedelta(minutes=15)
RESTART_COOLDOWN_SECS = 3.0
# Firmware from this version no longer rings on `timer_state == alerting`, so
# Pivot can show `alerting` while the alarm rings without starting it again.
ALERTING_FIRMWARE = (0, 0, 35)
# Blueprints the Pivot timer used before it ran on Home Assistant's timers.
OLD_BLUEPRINTS = ("pivot_timer.yaml", "pivot_timer_voice.yaml")
# While a timer runs, the timer bank's gauge (what the dial shows while it is
# touched or pressed) is brought up to date this often.
GAUGE_INTERVAL = timedelta(seconds=30)
# The firmware ignores bank values from Home Assistant for about a second
# after the knob last moved, so a correction is sent after that.
KNOB_SETTLE_SECS = 1.5
# Home Assistant shows Pivot firmware's version as "0.0.35 (ESPHome 2026.11.2)".
_VERSION_RE = re.compile(r"^\s*(\d+)\.(\d+)\.(\d+)")
# After the Voice PE reconnects, its timers are sent to it again at these
# delays: it only takes them once Home Assistant's voice connection to it is
# back, and drops its old copies at that moment (firmware 0.0.36+).
RESEND_DELAYS: tuple[float, ...] = (3.0, 10.0, 30.0)
# Fired when automations are reloaded (homeassistant.components.automation).
EVENT_AUTOMATION_RELOADED = "automation_reloaded"


def firmware_version(sw_version: str | None) -> tuple[int, int, int] | None:
    """Parse the firmware version Home Assistant shows for the device."""
    match = _VERSION_RE.match(sw_version or "")
    if match is None:
        return None
    major, minor, patch = (int(g) for g in match.groups())
    return major, minor, patch


def timer_total_signal(entry: ConfigEntry) -> str:
    """Dispatcher signal carrying the shown timer's length, for the state select."""
    return f"{DOMAIN}_timer_total_{entry.entry_id}"


def legacy_issue_id(entry: ConfigEntry) -> str:
    """Repairs issue raised while old timer automations are still switched on."""
    return f"old_timer_automations_{entry.entry_id}"


def spoken_duration(total_secs: float) -> tuple[int, int]:
    """Return (hours, minutes) for speech, rounding seconds to the nearest minute."""
    minutes = max(0, round(total_secs / 60))
    return minutes // 60, minutes % 60


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def started_message(total_secs: float) -> str:
    """'25 minute timer started.'"""
    h, m = spoken_duration(total_secs)
    if h and m:
        return f"{h} hour and {m} minute timer started."
    if h:
        return f"{h} hour timer started."
    return f"{m} minute timer started."


def duration_message(minutes: int) -> str:
    """'25 minute timer. Press to start.'"""
    h, m = divmod(max(1, minutes), 60)
    if h and m:
        return f"{h} hour and {m} minute timer. Press to start."
    if h:
        return f"{h} hour timer. Press to start."
    return f"{m} minute timer. Press to start."


def paused_message(remaining_secs: float) -> str:
    """'Timer paused. 3 minutes remaining.'"""
    secs = int(remaining_secs)
    h, m = secs // 3600, (secs % 3600) // 60
    if h and m:
        return f"Timer paused. {_plural(h, 'hour')} and {_plural(m, 'minute')} remaining."
    if h:
        return f"Timer paused. {_plural(h, 'hour')} remaining."
    if m:
        return f"Timer paused. {_plural(m, 'minute')} remaining."
    return "Timer paused. Less than a minute remaining."


@dataclass(frozen=True)
class Shown:
    """What the dial and the timer entities show: one timer, or none."""

    state: str  # idle | running | paused | alerting
    timer: TimerItem | None = None


class PivotTimer:
    """The Pivot timer for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        sync_contexts: SyncContextTracker,
        tts_entity: str,
        media_player: str,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.suffix: str = entry.data[CONF_DEVICE_SUFFIX]
        self.device_id: str | None = entry.data.get(CONF_DEVICE_ID)
        self._sync_contexts = sync_contexts
        self._tts = tts_entity
        self._media_player = media_player
        self._unsubs: list[CALLBACK_TYPE] = []
        self._trackers: list[CALLBACK_TYPE] = []
        self._unsub_updates: CALLBACK_TYPE | None = None
        self._entity_id: str | None = None
        self._ringing_id: str | None = None
        self._expiry: dict[str, CALLBACK_TYPE] = {}
        self._refresh_later: CALLBACK_TYPE | None = None
        self._resends: list[CALLBACK_TYPE] = []
        # Length (s) of the timer shown, published on the timer state select.
        self.shown_total: int | None = None
        self._ended_at = 0.0
        self._lock = asyncio.Lock()

    # ── Entities ─────────────────────────────────────────────────────────

    @property
    def state_entity_id(self) -> str:
        return f"select.{self.suffix}_timer_state"

    @property
    def end_entity_id(self) -> str:
        return f"text.{self.suffix}_timer_end"

    @property
    def duration_entity_id(self) -> str:
        return f"number.{self.suffix}_timer_duration"

    def timer_bank(self) -> int | None:
        """The bank (1-4) assigned to the timer, if any."""
        for bank in range(1, NUM_BANKS + 1):
            st = self.hass.states.get(f"text.{self.suffix}_bank_{bank}_entity")
            if st is not None and st.state.strip().lower() == "timer":
                return bank
        return None

    def _find_entities(self) -> None:
        """Find the device's timer list and its Timer Ringing switch."""
        self._entity_id = None
        self._ringing_id = None
        if not self.device_id:
            return
        for reg in er.async_entries_for_device(er.async_get(self.hass), self.device_id):
            if reg.domain == TIMER_LIST_DOMAIN and self._entity_id is None:
                self._entity_id = reg.entity_id
            elif reg.domain == "switch" and self._ringing_id is None and (
                (reg.unique_id or "").endswith("timer_ringing")
                or (reg.original_name or "").strip().lower() == "timer ringing"
            ):
                self._ringing_id = reg.entity_id

    @property
    def available(self) -> bool:
        return self._list() is not None

    def _list(self) -> TimerListEntity | None:
        if self._entity_id is None:
            return None
        try:
            return async_get_timer_list_entity(self.hass, self._entity_id)
        except KeyError:  # timer_list not set up (yet)
            return None

    # ── Setup ────────────────────────────────────────────────────────────

    @callback
    def async_setup(self) -> list[CALLBACK_TYPE]:
        """Start following the timer list. Returns unsubscribe callbacks."""
        self._attach()
        self._unsubs.extend([
            # The timer list or switch may only be registered later, for
            # example the first time the Voice PE connects after an update.
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_registry_updated
            ),
            self.hass.bus.async_listen(
                EVENT_AUTOMATION_RELOADED, self._on_automations_changed
            ),
            self.hass.bus.async_listen(
                EVENT_STATE_CHANGED, self._on_automations_changed,
                event_filter=_automation_switched,
            ),
            async_track_time_interval(self.hass, self._on_interval, GAUGE_INTERVAL),
            async_track_state_change_event(
                self.hass, [self.duration_entity_id], self._on_duration
            ),
            async_at_started(self.hass, self._on_started),
            self._detach,
            self._cancel_expiries,
            self._cancel_refresh_later,
            self._cancel_resends,
        ])
        return self._unsubs

    @callback
    def _attach(self) -> None:
        """(Re)find the timer list and ringing switch, and follow them."""
        self._detach()
        self._find_entities()
        if self._entity_id is None:
            _LOGGER.debug("Pivot: %s has no timer list (yet)", self.suffix)
        else:
            self._trackers.append(
                async_track_state_change_event(
                    self.hass, [self._entity_id], self._on_list_state
                )
            )
        if self._ringing_id is not None:
            self._trackers.append(
                async_track_state_change_event(
                    self.hass, [self._ringing_id], self._on_ringing
                )
            )
        self._subscribe()

    @callback
    def _detach(self) -> None:
        self._unsubscribe()
        while self._trackers:
            self._trackers.pop()()

    @callback
    def _on_registry_updated(self, event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        entity_id = event.data.get("entity_id")
        old_entity_id = event.data.get("old_entity_id")
        ours = (self._entity_id, self._ringing_id)
        if entity_id in ours or (old_entity_id is not None and old_entity_id in ours):
            self._attach()  # ours changed, was renamed, or went away
            return
        if self._entity_id is not None and self._ringing_id is not None:
            return
        reg = er.async_get(self.hass).async_get(entity_id) if entity_id else None
        if reg is not None and reg.device_id == self.device_id and self.device_id:
            self._attach()

    @callback
    def _on_automations_changed(self, _event: Event[Any]) -> None:
        self.check_old_automations()
        self.refresh()

    @callback
    def _on_started(self, _hass: HomeAssistant) -> None:
        self.check_old_automations()
        self.refresh()

    @callback
    def _on_interval(self, _now) -> None:
        if self.shown().state == "running":
            self.refresh()

    @callback
    def _on_duration(self, event: Event[EventStateChangedData]) -> None:
        """Show a duration set elsewhere (a dashboard, an automation) on the
        idle timer bank's gauge. The knob's own changes are sync writes: its
        gauge is already there."""
        new = event.data["new_state"]
        if new is None or self._sync_contexts.is_sync_context(new.context):
            return
        if self.available and self.is_idle() and (bank := self.timer_bank()) is not None:
            self.sync_idle_gauge(bank)

    @callback
    def _subscribe(self) -> None:
        self._unsubscribe()
        timer_list = self._list()
        if timer_list is None:
            return
        self._unsub_updates = timer_list.async_subscribe_updates(self._on_update)
        # A timer already paused (Pivot was reloaded, say by a change in
        # Configure) still gets its 15 minutes, counted from now.
        for timer in timer_list.timers:
            if timer.status == TimerStatus.PAUSED and timer.timer_id not in self._expiry:
                self._schedule_expiry(timer.timer_id)
        self.refresh()

    @callback
    def _unsubscribe(self) -> None:
        if self._unsub_updates is not None:
            self._unsub_updates()
            self._unsub_updates = None

    @callback
    def _on_list_state(self, event: Event[EventStateChangedData]) -> None:
        # An ESPHome reload builds a new timer list object: follow the new one.
        if entity_became_available(event):
            self._subscribe()

    @callback
    def _on_ringing(self, event: Event[EventStateChangedData]) -> None:
        old = event.data["old_state"]
        new = event.data["new_state"]
        if old is not None and old.state == "on" and (new is None or new.state != "on"):
            self._ended_at = time.monotonic()
        # The switch is the Voice PE's: back from unavailable means the Voice
        # PE has reconnected (or restarted) and needs its timers again.
        if (
            new is not None and new.state != STATE_UNAVAILABLE
            and (old is None or old.state == STATE_UNAVAILABLE)
        ):
            self._schedule_resends()
        self.refresh()

    @callback
    def _schedule_resends(self) -> None:
        self._cancel_resends()
        for delay in RESEND_DELAYS:
            self._resends.append(async_call_later(self.hass, delay, self._resend))

    @callback
    def _cancel_resends(self) -> None:
        while self._resends:
            self._resends.pop()()

    @callback
    def _resend(self, _now=None) -> None:
        """Send the Voice PE its running and paused timers again.

        Home Assistant only sends a timer change as it happens, so a Voice PE
        that was away misses them. Its timer list entity sends a timer the
        way it sends any change; nothing in Home Assistant changes, and no
        automation trigger fires. Skipped if that entity can't do it.
        """
        timer_list = self._list()
        send = getattr(timer_list, "_async_send_event", None)
        if timer_list is None or not callable(send):
            return
        for timer in timer_list.timers:
            if timer.status in (TimerStatus.ACTIVE, TimerStatus.PAUSED):
                send(TimerListEvent(TimerListEventType.TIME_CHANGED, copy.copy(timer)))

    # ── Timer list events ────────────────────────────────────────────────

    @callback
    def _on_update(self, event: TimerListEvent) -> None:
        item = event.item
        kind = event.event_type
        if kind == TimerListEventType.PAUSED:
            self._schedule_expiry(item.timer_id)
        elif kind in (
            TimerListEventType.UNPAUSED,
            TimerListEventType.CANCELLED,
            TimerListEventType.FINISHED,
            TimerListEventType.REMOVED,
        ):
            self._cancel_expiry(item.timer_id)
        if kind == TimerListEventType.CREATED:
            self._on_created(item)
        self.refresh()

    @callback
    def _on_created(self, item: TimerItem) -> None:
        timer_list = self._list()
        live = [
            t for t in (timer_list.timers if timer_list is not None else [])
            if t.status in (TimerStatus.ACTIVE, TimerStatus.PAUSED)
        ]
        # A lone timer started by voice or a dashboard becomes the dial's
        # duration too, so the cards measure it against the right total.
        total = item.total_duration.total_seconds()
        if len(live) == 1 and total >= 60:
            minutes = max(1, min(60, round(total / 60)))
            self._call("number", "set_value", {"entity_id": self.duration_entity_id, "value": minutes})
        if self.entry.options.get(CONF_TIMER_SWITCH_BANK) and (bank := self.timer_bank()) is not None:
            self._set_active_bank(bank)

    @callback
    def _schedule_expiry(self, timer_id: str) -> None:
        self._cancel_expiry(timer_id)

        @callback
        def _expire(_now) -> None:
            self._expiry.pop(timer_id, None)
            timer = self._timer(timer_id)
            if timer is not None and timer.status == TimerStatus.PAUSED and self._entity_id:
                _LOGGER.debug("Pivot: %s timer paused for 15 minutes; cancelling", self.suffix)
                self._call("timer_list", "cancel_timer", {"entity_id": self._entity_id, "timer_id": timer_id})

        self._expiry[timer_id] = async_call_later(self.hass, PAUSED_EXPIRY, _expire)

    @callback
    def _cancel_expiry(self, timer_id: str) -> None:
        if cancel := self._expiry.pop(timer_id, None):
            cancel()

    @callback
    def _cancel_expiries(self) -> None:
        while self._expiry:
            _, cancel = self._expiry.popitem()
            cancel()

    def _timer(self, timer_id: str) -> TimerItem | None:
        timer_list = self._list()
        if timer_list is None:
            return None
        return next((t for t in timer_list.timers if t.timer_id == timer_id), None)

    # ── What is shown ────────────────────────────────────────────────────

    def ringing(self) -> bool:
        if self._ringing_id is None:
            return False
        st = self.hass.states.get(self._ringing_id)
        return st is not None and st.state == "on"

    def shown(self) -> Shown:
        """The timer the dial acts on: the soonest-finishing running one,
        otherwise the paused one with the least time left."""
        timer_list = self._list()
        timers = timer_list.timers if timer_list is not None else []
        now = dt_util.utcnow()
        running = [t for t in timers if t.status == TimerStatus.ACTIVE]
        paused = [t for t in timers if t.status == TimerStatus.PAUSED]
        if self.ringing() and self._firmware_shows_alerting():
            return Shown("alerting")
        if running:
            return Shown("running", min(running, key=lambda t: t.remaining_at(now)))
        if paused:
            return Shown("paused", min(paused, key=lambda t: t.remaining_at(now)))
        return Shown("idle")

    def is_idle(self) -> bool:
        """True when no timer is running, paused or ringing."""
        return self.shown().state == "idle" and not self.ringing()

    def _firmware_shows_alerting(self) -> bool:
        if not self.device_id:
            return False
        device = dr.async_get(self.hass).async_get(self.device_id)
        version = firmware_version(getattr(device, "sw_version", None))
        return version is not None and version >= ALERTING_FIRMWARE

    @callback
    def refresh(self) -> None:
        """Bring the timer entities and the timer bank's gauge up to date."""
        # Old timer automations write these entities themselves: leave them
        # be until they are gone (check_old_automations raises the issue).
        if not self.available or old_timer_automations(self.hass):
            return
        shown = self.shown()
        now = dt_util.utcnow()
        length = round(shown.timer.total_duration.total_seconds()) if shown.timer is not None else None
        if length != self.shown_total:
            self.shown_total = length
            async_dispatcher_send(self.hass, timer_total_signal(self.entry), length)
        if shown.timer is None:
            end = ""
        elif shown.state == "running" and shown.timer.finishes_at is not None:
            # Whole seconds: every browser reads that, some not microseconds.
            end = dt_util.as_local(shown.timer.finishes_at).replace(microsecond=0).isoformat()
        else:
            end = f"P{int(shown.timer.remaining_at(now).total_seconds())}"

        self._write("select", "select_option", self.state_entity_id, "option", shown.state)
        self._write("text", "set_value", self.end_entity_id, "value", end)

        bank = self.timer_bank()
        if bank is None:
            return
        gauge_id = f"number.{self.suffix}_bank_{bank}_value"
        if shown.timer is not None:
            total = shown.timer.total_duration.total_seconds()
            left = shown.timer.remaining_at(now).total_seconds()
            value = round(left / total * 100) if total > 0 else 0
            self._write("number", "set_value", gauge_id, "value", max(0, min(100, value)))
        elif shown.state == "alerting":
            self._write("number", "set_value", gauge_id, "value", 0)
        else:
            self.sync_idle_gauge(bank)

    @callback
    def refresh_after_knob(self) -> None:
        """Put the timer bank's gauge back once the knob has settled.

        The knob does nothing while a timer runs, but the firmware still
        moves its own gauge; it ignores a correction sent straight away.
        """
        self._cancel_refresh_later()

        @callback
        def _later(_now) -> None:
            self._refresh_later = None
            self.refresh()

        self._refresh_later = async_call_later(self.hass, KNOB_SETTLE_SECS, _later)

    @callback
    def _cancel_refresh_later(self) -> None:
        if self._refresh_later is not None:
            self._refresh_later()
            self._refresh_later = None

    @callback
    def sync_idle_gauge(self, bank: int) -> None:
        """Show the selected duration on an idle timer bank's gauge."""
        st = self.hass.states.get(self.duration_entity_id)
        if st is None:
            return
        try:
            lo = float(st.attributes.get("min", 1))
            hi = float(st.attributes.get("max", 60))
            value = round((float(st.state) - lo) / (hi - lo) * 100) if hi != lo else 0
        except (TypeError, ValueError):
            return
        self._write("number", "set_value", f"number.{self.suffix}_bank_{bank}_value", "value", max(0, min(100, value)))

    @callback
    def _write(self, domain: str, service: str, entity_id: str, key: str, value) -> None:
        """Write a Pivot entity if it exists and differs, as a tracked sync."""
        st = self.hass.states.get(entity_id)
        if st is None:
            return  # disabled, or not loaded yet
        if domain == "number":
            try:
                if float(st.state) == float(value):
                    return
            except (TypeError, ValueError):
                pass
        elif st.state == str(value):
            return
        self.entry.async_create_background_task(
            self.hass,
            self._safe_call(domain, service, {"entity_id": entity_id, key: value}, tracked=True),
            name="pivot_timer_sync",
        )

    @callback
    def _call(self, domain: str, service: str, data: dict, tracked: bool = False) -> None:
        self.entry.async_create_background_task(
            self.hass,
            self._safe_call(domain, service, data, tracked=tracked),
            name="pivot_timer_call",
        )

    async def _safe_call(
        self, domain: str, service: str, data: dict, tracked: bool = False
    ) -> bool:
        """Call a service; True if it worked. Tracked calls are Pivot syncs."""
        context = self._sync_contexts.new_context() if tracked else None
        try:
            await self.hass.services.async_call(
                domain, service, data, blocking=True, context=context
            )
        except Exception:  # noqa: BLE001 — a failed call must not break the dial
            _LOGGER.exception("Pivot: %s.%s for %s failed", domain, service, self.suffix)
            return False
        return True

    @callback
    def _set_active_bank(self, bank: int) -> None:
        active = self.hass.states.get(f"number.{self.suffix}_active_bank")
        try:
            if active is not None and int(float(active.state)) == bank:
                return
        except ValueError:
            pass
        # Tracked, so the bank change isn't announced over Assist's reply.
        self._call(
            "number", "set_value",
            {"entity_id": f"number.{self.suffix}_active_bank", "value": bank},
            tracked=True,
        )

    # ── Speech ───────────────────────────────────────────────────────────

    async def _say(self, message: str) -> None:
        if not (self._tts and self._media_player):
            return
        mute = self.hass.states.get(f"switch.{self.suffix}_mute_announcements")
        if mute is not None and mute.state == "on":
            return
        await do_tts(self.hass, self._tts, self._media_player, message)

    @callback
    def announce_duration(self, minutes: int) -> None:
        """Say the duration the knob has settled on."""
        self.entry.async_create_background_task(
            self.hass, self._say(duration_message(minutes)), name="pivot_tts"
        )

    # ── Dial and dashboard actions ───────────────────────────────────────

    async def async_press(self) -> None:
        """Start, pause or resume (a single press on the timer bank)."""
        async with self._lock:
            await self._press()

    async def _press(self) -> None:
        if not self.check_old_automations():
            return
        if self.ringing():
            # The firmware stops the alarm itself on a press; a dashboard
            # press stops it here.
            await self._safe_call("switch", "turn_off", {"entity_id": self._ringing_id})
            return
        if (timer_list := self._list()) is None:
            return
        shown = self.shown()
        target = {"entity_id": timer_list.entity_id}
        if shown.state == "running" and shown.timer is not None:
            left = shown.timer.remaining_at(dt_util.utcnow()).total_seconds()
            if await self._safe_call(
                "timer_list", "pause_timer", {**target, "timer_id": shown.timer.timer_id}
            ):
                await self._say(paused_message(left))
        elif shown.state == "paused" and shown.timer is not None:
            if await self._safe_call(
                "timer_list", "unpause_timer", {**target, "timer_id": shown.timer.timer_id}
            ):
                await self._say("Timer resumed.")
        elif shown.state == "idle":
            if time.monotonic() - self._ended_at < RESTART_COOLDOWN_SECS:
                return  # straight after a dismiss or cancel: not a new timer
            st = self.hass.states.get(self.duration_entity_id)
            try:
                minutes = int(float(st.state)) if st is not None else 25
            except ValueError:
                minutes = 25
            minutes = max(1, minutes)
            if await self._safe_call(
                "timer_list", "create_timer", {**target, "duration": {"minutes": minutes}}
            ):
                await self._say(started_message(minutes * 60))

    async def async_cancel(self) -> None:
        """Cancel the timer on the ring (a long press on the timer bank)."""
        async with self._lock:
            if not self.check_old_automations() or (timer_list := self._list()) is None:
                return
            shown = self.shown()
            if shown.timer is None or shown.state not in ("running", "paused"):
                return
            self._ended_at = time.monotonic()
            if await self._safe_call(
                "timer_list", "cancel_timer",
                {"entity_id": timer_list.entity_id, "timer_id": shown.timer.timer_id},
            ):
                await self._say("Timer cancelled.")

    # ── Old blueprints ───────────────────────────────────────────────────

    @callback
    def check_old_automations(self) -> bool:
        """Raise a Repairs issue while old Pivot timer automations are on.

        They would act on every press and voice command alongside Pivot.
        Returns True when it is safe for Pivot to act.
        """
        names = old_timer_automations(self.hass)
        issue_id = legacy_issue_id(self.entry)
        if names:
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="old_timer_automations",
                translation_placeholders={"automations": ", ".join(sorted(names))},
            )
            return False
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        return True


@callback
def _automation_switched(event_data) -> bool:
    """An automation added, removed, or switched on or off."""
    if not event_data["entity_id"].startswith("automation."):
        return False
    old, new = event_data.get("old_state"), event_data.get("new_state")
    return old is None or new is None or old.state != new.state


@callback
def old_timer_automations(hass: HomeAssistant) -> list[str]:
    """Names of switched-on automations made from the old timer blueprints."""
    try:
        from homeassistant.components.automation.const import DATA_COMPONENT
    except ImportError:  # pragma: no cover — automation is always present in HA
        return []
    component = hass.data.get(DATA_COMPONENT)
    if component is None:
        return []
    names = []
    for entity in component.entities:
        path = entity.referenced_blueprint or ""
        if path.endswith(OLD_BLUEPRINTS) and entity.is_on:
            # name can be Home Assistant's UNDEFINED marker, not a string
            name = entity.name
            names.append(name if isinstance(name, str) and name else entity.entity_id)
    return names
