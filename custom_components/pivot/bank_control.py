"""Bank control: knob value application, bank sync, and live entity tracking."""
from __future__ import annotations

import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .announcements import ANNOUNCEABLE_DOMAINS, do_tts, format_value_announcement
from .const import CONF_DEVICE_SUFFIX, NUM_BANKS, STATEFUL_PASSIVE_DOMAINS
from .entity_mappings import (
    SyncContextTracker,
    apply_value_to_entity,
    bank_is_passive,
    bank_value_held_at_zero,
    sync_value_from_entity,
)
from .timers import PivotTimer, old_timer_automations

_LOGGER = logging.getLogger(__name__)

# How long (seconds) to ignore entity state changes after Pivot applied a value.
# Covers the transition period during which the entity reports intermediate values,
# which would otherwise sync back and cause an oscillation loop.
_SYNC_COOLDOWN_SECS = 2.0

# Domains that receive a debounced service call rather than an immediate one.
# Cloud-connected and protocol-limited devices (climate, cover, media_player) can
# become unresponsive or drop commands if flooded with rapid updates while the
# knob is being turned quickly. The debounce fires only after the knob settles.
# Lights and fans are kept immediate so dimming and fan-speed feel real-time.
_DEBOUNCE_DOMAINS: frozenset[str] = frozenset({"climate", "cover", "media_player"})
_DEBOUNCE_DELAY_SECS: float = 0.4


def setup_bank_control_listener(
    hass: HomeAssistant, entry: ConfigEntry,
    sync_contexts: SyncContextTracker,
    tts_entity: str = "",
    media_player: str = "",
    announce_enabled: bool = False,
    announce_cancels: dict[int, CALLBACK_TYPE] | None = None,
    timers: PivotTimer | None = None,
) -> list:
    """Register state change listeners for bank control and sync.

    Two triggers handled internally:

    1. Knob turn — number.{suffix}_bank_X_value changes
       -> read assigned entity from text.{suffix}_bank_X_entity
       -> call the appropriate service to apply the value

    2. Bank switch — number.{suffix}_active_bank changes
       -> read the newly active bank's assigned entity
       -> read that entity's current state
       -> sync the value back to number.{suffix}_bank_X_value
       so the knob always starts from the real current value

    Returns list of unsubscribe callbacks.
    """
    suffix = entry.data[CONF_DEVICE_SUFFIX]
    if announce_cancels is None:
        announce_cancels = {}

    bank_value_entity_ids = [
        f"number.{suffix}_bank_{bank + 1}_value" for bank in range(NUM_BANKS)
    ]
    active_bank_entity_id = f"number.{suffix}_active_bank"

    # Timestamp of last Pivot-initiated service call per bank.
    # Prevents syncing intermediate transition values back to the gauge (e.g. light fading).
    _entity_apply_cooldown: dict[int, float] = {}

    # Pending debounce cancel handles for slow domains (climate, cover, media_player).
    # Each entry is the cancel callback returned by async_call_later.
    # Replaced on every knob tick and fired once the knob settles.
    _apply_debounce_cancels: dict[int, CALLBACK_TYPE] = {}

    def _pivot_runs_timer() -> bool:
        """True when Pivot runs the timer (on the Voice PE's timer list).

        False only while old Pivot timer automations are still switched on:
        they run it then, as they used to, until a Repairs issue gets them
        removed.
        """
        return timers is not None and timers.available and not old_timer_automations(hass)

    # Pending "N minute timer. Press to start." while the knob is turning.
    _duration_announce: list[CALLBACK_TYPE] = []

    @callback
    def _announce_duration_later(minutes: int) -> None:
        while _duration_announce:
            _duration_announce.pop()()

        @callback
        def _fire(_now=None) -> None:
            _duration_announce.clear()
            if timers is not None and timers.is_idle():
                timers.announce_duration(minutes)

        _duration_announce.append(async_call_later(hass, 0.6, _fire))

    @callback
    def _sync_timer_gauge(bank_idx: int) -> None:
        """Show the idle timer's duration on a timer bank's gauge.

        Written with a tracked context, so the knob listener does not read it
        back as a new duration. Nothing to show while a timer is running: the
        gauge follows the timer then.
        """
        if _pivot_runs_timer():
            assert timers is not None
            if timers.is_idle():
                timers.sync_idle_gauge(bank_idx + 1)
            else:
                timers.refresh()  # a timer is on: show its time left
            return
        timer_st = hass.states.get(f"select.{suffix}_timer_state")
        if timer_st is None or timer_st.state != "idle":
            return
        dur_st = hass.states.get(f"number.{suffix}_timer_duration")
        if dur_st is None:
            return
        try:
            min_val = float(dur_st.attributes.get("min", 1))
            max_val = float(dur_st.attributes.get("max", 60))
            raw = float(dur_st.state)
            synced = round((raw - min_val) / (max_val - min_val) * 100) if max_val != min_val else 0
            synced = max(0, min(100, synced))
        except (ValueError, TypeError):
            return
        entry.async_create_background_task(
            hass,
            hass.services.async_call(
                "number", "set_value",
                {"entity_id": f"number.{suffix}_bank_{bank_idx + 1}_value", "value": synced},
                context=sync_contexts.new_context(),
                blocking=False,
            ),
            name="pivot_sync_gauge",
        )

    def _legacy_timer_idle(new_state) -> bool:
        """Idle check while old timer automations run the timer.

        A timer reset empties the gauge, and read as a knob turn that 0 became
        a 1-minute duration. The timer must have been idle when this value
        was WRITTEN, and a gauge written by the run that set the timer idle
        is that run's reset, not someone turning the knob.
        """
        timer_st = hass.states.get(f"select.{suffix}_timer_state")
        if timer_st is None or timer_st.state != "idle":
            return False
        return not (
            timer_st.last_changed >= new_state.last_changed
            or timer_st.context.id == new_state.context.id
        )

    @callback
    def _on_bank_value_changed(event) -> None:
        """Apply bank value to the assigned entity when knob is turned."""
        changed_entity_id = event.data.get("entity_id", "")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")

        if new_state is None or new_state.state in ("unknown", "unavailable", ""):
            return
        if old_state is not None and old_state.state == new_state.state:
            return

        bank_idx = None
        for bank in range(NUM_BANKS):
            if changed_entity_id == f"number.{suffix}_bank_{bank + 1}_value":
                bank_idx = bank
                break
        if bank_idx is None:
            return

        # Only act when control mode is active
        control_mode_state = hass.states.get(f"switch.{suffix}_control_mode")
        if control_mode_state is None or control_mode_state.state != "on":
            return

        # Only act when this bank is the active one
        active_bank_state = hass.states.get(active_bank_entity_id)
        if active_bank_state is None:
            return
        try:
            active_bank_idx = int(float(active_bank_state.state)) - 1
        except ValueError:
            return
        if active_bank_idx != bank_idx:
            return

        # Ignore writes from Pivot itself (sync calls carry a tracked context).
        if sync_contexts.is_sync_context(new_state.context):
            return

        text_state = hass.states.get(f"text.{suffix}_bank_{bank_idx + 1}_entity")
        if text_state is None or text_state.state in ("", "unknown", "unavailable"):
            return

        bank_entity = text_state.state

        # Timer bank: map knob value (0-100) to timer_duration when idle
        if bank_entity == "timer":
            runs_timer = _pivot_runs_timer()
            if runs_timer:
                assert timers is not None
                if not timers.is_idle():
                    # The knob does nothing while a timer runs, is paused or
                    # rings; put back the gauge the firmware just moved.
                    timers.refresh_after_knob()
                    return
            elif not _legacy_timer_idle(new_state):
                return
            duration_eid = f"number.{suffix}_timer_duration"
            dur_st = hass.states.get(duration_eid)
            if dur_st is None:
                return
            try:
                min_val = float(dur_st.attributes.get("min", 1))
                max_val = float(dur_st.attributes.get("max", 60))
                knob_val = float(new_state.state)
                duration = round(min_val + (knob_val / 100.0) * (max_val - min_val))
                duration = max(int(min_val), min(int(max_val), max(1, duration)))
            except (ValueError, TypeError):
                return
            # A sync write: the gauge is already where the knob left it, so
            # the timer doesn't move it again (timers.py, _on_duration).
            entry.async_create_background_task(
                hass,
                hass.services.async_call(
                    "number", "set_value",
                    {"entity_id": duration_eid, "value": duration},
                    blocking=False,
                    context=sync_contexts.new_context(),
                ),
                name="pivot_set_timer_duration",
            )
            hass.bus.async_fire(
                "pivot_timer_duration_set",
                {"suffix": suffix, "bank": bank_idx + 1, "duration": duration},
            )
            if runs_timer:
                _announce_duration_later(duration)
            return

        if "." not in bank_entity:
            return

        domain = bank_entity.split(".")[0]

        # Skip passive banks — knob does nothing for scenes/scripts/switches
        # and open/close-only covers
        if bank_is_passive(hass, bank_entity):
            return

        try:
            value = float(new_state.state)
        except ValueError:
            return

        if domain in _DEBOUNCE_DOMAINS:
            existing = _apply_debounce_cancels.pop(bank_idx, None)
            if existing:
                existing()

            _bd = bank_entity
            _bv = value
            _bi = bank_idx

            @callback
            def _fire_apply(_now=None, bd=_bd, bv=_bv, bi=_bi) -> None:
                _apply_debounce_cancels.pop(bi, None)
                _entity_apply_cooldown[bi] = time.monotonic()
                entry.async_create_background_task(
                    hass, apply_value_to_entity(hass, domain, bd, bv),
                    name="pivot_apply_value",
                )

            _apply_debounce_cancels[bank_idx] = async_call_later(
                hass, _DEBOUNCE_DELAY_SECS, _fire_apply
            )
        else:
            _entity_apply_cooldown[bank_idx] = time.monotonic()
            entry.async_create_background_task(
                hass, apply_value_to_entity(hass, domain, bank_entity, value),
                name="pivot_apply_value",
            )

        # Fire event for user automations
        try:
            old_value = float(old_state.state) if old_state else value
        except ValueError:
            old_value = value
        hass.bus.async_fire(
            "pivot_knob_turn",
            {
                "suffix": suffix,
                "bank": bank_idx + 1,  # 1-based
                "bank_entity": bank_entity,
                "value": value,
                "delta": round(value - old_value, 1),
            },
        )

        # Value announcement — debounced so only the settled value is spoken.
        if announce_enabled and tts_entity and media_player and "." in bank_entity:
            ann_domain = bank_entity.split(".")[0]
            if ann_domain in ANNOUNCEABLE_DOMAINS:
                ann_switch = hass.states.get(f"switch.{suffix}_bank_{bank_idx + 1}_announce_value")
                if ann_switch and ann_switch.state == "on":
                    existing = announce_cancels.pop(bank_idx, None)
                    if existing:
                        existing()

                    _be = bank_entity
                    _bv = value
                    _bi = bank_idx

                    @callback
                    def _fire_value_announce(_now=None, be=_be, bv=_bv, bi=_bi):
                        announce_cancels.pop(bi, None)
                        mute = hass.states.get(f"switch.{suffix}_mute_announcements")
                        if mute and mute.state == "on":
                            return
                        msg = format_value_announcement(hass, be, bv)
                        if msg:
                            entry.async_create_background_task(
                                hass, do_tts(hass, tts_entity, media_player, msg),
                                name="pivot_tts",
                            )

                    announce_cancels[bank_idx] = async_call_later(hass, 0.6, _fire_value_announce)

    @callback
    def _on_active_bank_changed(event) -> None:
        """Sync bank value FROM entity state when user switches banks."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")

        if new_state is None or new_state.state in ("unknown", "unavailable", ""):
            return
        if old_state is not None and old_state.state == new_state.state:
            return

        try:
            bank_idx = int(float(new_state.state)) - 1  # 1-based -> 0-based
        except ValueError:
            return

        if not 0 <= bank_idx < NUM_BANKS:
            return

        text_state = hass.states.get(f"text.{suffix}_bank_{bank_idx + 1}_entity")
        bank_entity = (
            text_state.state
            if text_state and text_state.state not in ("", "unknown", "unavailable")
            else ""
        )

        hass.bus.async_fire(
            "pivot_bank_changed",
            {
                "suffix": suffix,
                "bank": bank_idx + 1,  # 1-based
                "bank_entity": bank_entity,
            },
        )

        # Cancel any pending value-announcement debounces on bank switch
        for _bi, _cancel in list(announce_cancels.items()):
            announce_cancels.pop(_bi, None)
            _cancel()

        # Native bank change announcement (system announcement, not value announcement).
        # Not for a bank change Pivot made itself (moving to the timer bank as a
        # timer starts), which would talk over Assist's reply.
        if (
            announce_enabled and tts_entity and media_player and bank_entity
            and not sync_contexts.is_sync_context(new_state.context)
        ):
            _cm = hass.states.get(f"switch.{suffix}_control_mode")
            _ann = hass.states.get(f"switch.{suffix}_announcements")
            _mute = hass.states.get(f"switch.{suffix}_mute_announcements")
            if (_cm and _cm.state == "on"
                    and _ann and _ann.state == "on"
                    and not (_mute and _mute.state == "on")):
                if bank_entity == "timer":
                    _name = "Timer"
                else:
                    _es = hass.states.get(bank_entity)
                    _name = (_es.attributes.get("friendly_name") if _es else None) or bank_entity
                entry.async_create_background_task(
                    hass, do_tts(hass, tts_entity, media_player, _name),
                    name="pivot_tts",
                )

        if not bank_entity:
            return

        # Timer bank: sync current duration to gauge when idle
        if bank_entity == "timer":
            _sync_timer_gauge(bank_idx)
            return

        if "." not in bank_entity:
            return

        domain = bank_entity.split(".")[0]
        value_entity_id = f"number.{suffix}_bank_{bank_idx + 1}_value"

        # Stateless passive banks (scene/script) have no value — hold the gauge
        # at zero. Everything else mirrors its entity, stateful passive banks
        # (switches, open/close-only covers) included.
        if bank_value_held_at_zero(bank_entity):
            entry.async_create_background_task(
                hass,
                hass.services.async_call(
                    "number", "set_value",
                    {"entity_id": value_entity_id, "value": 0},
                    blocking=False,
                ),
                name="pivot_zero_passive_bank",
            )
            return

        entry.async_create_background_task(
            hass,
            sync_value_from_entity(hass, domain, bank_entity, value_entity_id, sync_contexts),
            name="pivot_sync_gauge",
        )

    # Pending catch-up syncs, keyed by bank: one per bank, after its cooldown.
    _catch_up_cancels: dict[int, CALLBACK_TYPE] = {}

    @callback
    def _schedule_catch_up(bank: int, delay: float) -> None:
        """Sync a bank's gauge from its entity once its cooldown has passed."""
        existing = _catch_up_cancels.pop(bank, None)
        if existing:
            existing()

        @callback
        def _catch_up(_now=None) -> None:
            _catch_up_cancels.pop(bank, None)
            remaining = _SYNC_COOLDOWN_SECS - (
                time.monotonic() - _entity_apply_cooldown.get(bank, 0)
            )
            if remaining > 0:
                # The knob applied again meanwhile: wait for that window too.
                _schedule_catch_up(bank, remaining)
                return
            text_state = hass.states.get(f"text.{suffix}_bank_{bank + 1}_entity")
            if text_state is None or "." not in text_state.state:
                return
            bank_entity = text_state.state
            entry.async_create_background_task(
                hass,
                sync_value_from_entity(
                    hass, bank_entity.split(".")[0], bank_entity,
                    f"number.{suffix}_bank_{bank + 1}_value", sync_contexts,
                ),
                name="pivot_sync_gauge",
            )

        # A little past the window, so the catch-up never lands inside it.
        _catch_up_cancels[bank] = async_call_later(hass, delay + 0.1, _catch_up)

    @callback
    def _on_assigned_entity_changed(event) -> None:
        """Sync bank value when an assigned entity changes externally."""
        changed_entity_id = event.data.get("entity_id", "")
        new_state = event.data.get("new_state")

        if new_state is None or new_state.state in ("unknown", "unavailable"):
            return

        for bank in range(NUM_BANKS):
            text_state = hass.states.get(f"text.{suffix}_bank_{bank + 1}_entity")
            if text_state is None or text_state.state != changed_entity_id:
                continue
            domain = changed_entity_id.split(".")[0]
            if domain not in ANNOUNCEABLE_DOMAINS and domain not in STATEFUL_PASSIVE_DOMAINS:
                continue

            # Skip if Pivot just applied a value to this entity — the entity
            # is still transitioning and these are not external changes. But
            # do not drop them for good: once the window closes, sync once
            # from wherever the entity settled, or a change made elsewhere in
            # those seconds (or a transition ending off the knob's value)
            # would leave the gauge stale until the next change.
            elapsed = time.monotonic() - _entity_apply_cooldown.get(bank, 0)
            if elapsed < _SYNC_COOLDOWN_SECS:
                _schedule_catch_up(bank, _SYNC_COOLDOWN_SECS - elapsed)
                continue

            value_entity_id = f"number.{suffix}_bank_{bank + 1}_value"
            entry.async_create_background_task(
                hass,
                sync_value_from_entity(hass, domain, changed_entity_id, value_entity_id, sync_contexts),
                name="pivot_sync_gauge",
            )

    _assigned_entity_unsubs: list = []

    def _register_assigned_entity_watchers() -> None:
        """(Re-)register state watchers for all currently assigned entities."""
        for u in _assigned_entity_unsubs:
            u()
        _assigned_entity_unsubs.clear()
        entities = []
        for bank in range(NUM_BANKS):
            text_state = hass.states.get(f"text.{suffix}_bank_{bank + 1}_entity")
            if text_state and text_state.state and "." in text_state.state:
                entities.append(text_state.state)
        if entities:
            _assigned_entity_unsubs.append(
                async_track_state_change_event(hass, entities, _on_assigned_entity_changed)
            )

    @callback
    def _on_bank_assignment_changed(event) -> None:
        """Re-register entity watchers when a bank's assigned entity changes."""
        _register_assigned_entity_watchers()

        # If a bank was just reassigned to a passive entity, set its gauge.
        new_state = event.data.get("new_state")
        if new_state is None or new_state.state in ("", "unknown", "unavailable"):
            return
        changed_entity_text_id = event.data.get("entity_id", "")
        bank_idx = None
        for bank in range(NUM_BANKS):
            if changed_entity_text_id == f"text.{suffix}_bank_{bank + 1}_entity":
                bank_idx = bank
                break
        if bank_idx is None:
            return

        # Drop any debounced command still pending for this bank: it captured
        # the OLD entity, so firing it now would command the entity the user
        # just unassigned.
        stale = _apply_debounce_cancels.pop(bank_idx, None)
        if stale:
            _LOGGER.debug(
                "Pivot: bank %d reassigned — cancelling its pending command",
                bank_idx + 1,
            )
            stale()

        # Set the gauge straight away, active bank or not: it still holds the
        # PREVIOUS entity's value, which is now meaningless — a light's 60%
        # left on a switch bank, or on a battery helper reading 57. Same rule
        # as a bank switch: stateless passive banks hold zero, everything else
        # mirrors its entity. Writes to a non-active bank are ignored by the
        # knob listener and only update the device's cache, and the sync write
        # carries a tracked context so it is never read as a knob turn.
        bank_entity = new_state.state
        if bank_entity == "timer":
            _sync_timer_gauge(bank_idx)
            return
        if "." not in bank_entity:
            return
        value_entity_id = f"number.{suffix}_bank_{bank_idx + 1}_value"
        if bank_value_held_at_zero(bank_entity):
            entry.async_create_background_task(
                hass,
                hass.services.async_call(
                    "number", "set_value",
                    {"entity_id": value_entity_id, "value": 0},
                    blocking=False,
                ),
                name="pivot_zero_passive_bank",
            )
        else:
            entry.async_create_background_task(
                hass,
                sync_value_from_entity(
                    hass, bank_entity.split(".")[0], bank_entity, value_entity_id, sync_contexts
                ),
                name="pivot_sync_gauge",
            )

    _register_assigned_entity_watchers()

    unsub_values = async_track_state_change_event(
        hass, bank_value_entity_ids, _on_bank_value_changed
    )
    unsub_active = async_track_state_change_event(
        hass, [active_bank_entity_id], _on_active_bank_changed
    )
    unsub_assignments = async_track_state_change_event(
        hass,
        [f"text.{suffix}_bank_{bank + 1}_entity" for bank in range(NUM_BANKS)],
        _on_bank_assignment_changed,
    )

    @callback
    def _cancel_pending_applies() -> None:
        """Drop debounced cover/climate/media commands still in flight.

        These capture the bank's entity and value at schedule time, so one
        surviving an unload or a bank reassignment would fire a stale command
        at whatever entity used to be assigned.
        """
        while _apply_debounce_cancels:
            _, cancel = _apply_debounce_cancels.popitem()
            cancel()
        while _duration_announce:
            _duration_announce.pop()()
        while _catch_up_cancels:
            _, cancel = _catch_up_cancels.popitem()
            cancel()

    return (
        [unsub_values, unsub_active, unsub_assignments]
        + [lambda: [u() for u in _assigned_entity_unsubs]]
        + [_cancel_pending_applies]
    )
