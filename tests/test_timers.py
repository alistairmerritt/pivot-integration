"""The Pivot timer on the Voice PE's Home Assistant timer list.

Driven the way the hardware drives it: a press changes the VPE's button event
entity, knob turns are bare-context writes to the bank value, and the timer
list is Home Assistant's own in-memory one, as ESPHome provides it. A template
switch stands in for the firmware's Timer Ringing switch.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import timedelta

import pytest
from homeassistant.components import conversation
from homeassistant.components.timer_list import InMemoryTimerListEntity, TimerStatus
from homeassistant.components.timer_list.const import DATA_COMPONENT
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.pivot.const import (
    CONF_ANNOUNCEMENTS,
    CONF_DEVICE_ID,
    CONF_MEDIA_PLAYER_ENTITY,
    CONF_TIMER_SWITCH_BANK,
    CONF_TTS_ENTITY,
    DOMAIN,
)
from custom_components.pivot.timers import firmware_version

from .const import ENTRY_DATA, ESPHOME_NAME, SUFFIX

pytestmark = pytest.mark.parametrize("expected_lingering_timers", [True])

BUTTON = "event.test_vpe_button_press"
RINGING = "switch.test_vpe_timer_ringing"
TIMERS = "timer_list.test_vpe_timers"
STATE = f"select.{SUFFIX}_timer_state"
END = f"text.{SUFFIX}_timer_end"
DURATION = f"number.{SUFFIX}_timer_duration"
GAUGE = f"number.{SUFFIX}_bank_4_value"
ACTIVE = f"number.{SUFFIX}_active_bank"


class VpeTimers(InMemoryTimerListEntity):
    """The timer list ESPHome gives a Voice PE.

    Records what would be sent to the device, like ESPHome's own
    EsphomeTimerList._async_send_event.
    """

    _attr_unique_id = "aa:bb:cc:00:0f:01-timer_list"
    _attr_name = "Test VPE Timers"

    def __init__(self) -> None:
        super().__init__()
        self.sent: list = []

    def _async_send_event(self, event) -> None:
        self.sent.append(event)


@dataclass
class Rig:
    hass: HomeAssistant
    freezer: object
    vpe: dr.DeviceEntry
    timers: VpeTimers
    entry: MockConfigEntry
    speech: list = field(default_factory=list)

    async def settle(self, seconds: float = 1) -> None:
        self.freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(self.hass)
        await self.hass.async_block_till_done(wait_background_tasks=True)
        await asyncio.sleep(0)
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def press(self, kind: str = "single_press") -> None:
        self.freezer.tick(timedelta(milliseconds=200))
        self.hass.states.async_set(BUTTON, dt_util.utcnow().isoformat(), {"event_type": kind, "device_class": "button"})
        await self.settle(0.1)

    async def knob(self, value: float) -> None:
        await self.hass.services.async_call("number", "set_value", {"entity_id": GAUGE, "value": value}, blocking=True)
        await self.settle(1)

    async def say(self, text: str):
        result = await conversation.async_converse(self.hass, text, None, Context(), language="en", device_id=self.vpe.id)
        await self.settle(0.1)
        return result

    async def ring(self, on: bool) -> None:
        await self.hass.services.async_call("switch", "turn_on" if on else "turn_off", {"entity_id": RINGING}, blocking=True)
        await self.settle(0.1)

    def state(self, entity_id: str) -> str:
        return self.hass.states.get(entity_id).state

    @property
    def live(self) -> list:
        return [t for t in self.timers.timers if t.status in (TimerStatus.ACTIVE, TimerStatus.PAUSED)]

    @property
    def said(self) -> list[str]:
        return [" ".join(call.data["message"].split()) for call in self.speech]


async def _rig(hass, freezer, sw_version="0.0.35 (ESPHome 2026.11.2)", options=None, data=None, timer_list=True) -> Rig:
    freezer.move_to("2026-12-03T10:00:05+00:00")
    esphome = MockConfigEntry(domain="esphome", data={"device_name": ESPHOME_NAME})
    esphome.add_to_hass(hass)
    vpe = dr.async_get(hass).async_get_or_create(
        config_entry_id=esphome.entry_id, identifiers={("esphome", "aa:bb:cc:00:0f:01")},
        name="Test VPE", sw_version=sw_version,
    )
    reg = er.async_get(hass)
    reg.async_get_or_create(
        "event", "esphome", "button", device_id=vpe.id, original_device_class="button",
        suggested_object_id="test_vpe_button_press",
    )
    hass.states.async_set(BUTTON, "2026-12-03T09:00:00+00:00", {"event_type": "single_press", "device_class": "button"})

    # The firmware's Timer Ringing switch.
    assert await async_setup_component(hass, "template", {"template": [{"switch": [{
        "name": "test_vpe_timer_ringing", "unique_id": "aa:bb-switch-timer_ringing",
        "turn_on": [], "turn_off": [],
    }]}]})
    await hass.async_block_till_done()
    reg.async_update_entity(RINGING, device_id=vpe.id)

    # The Voice PE's timer list, as ESPHome sets it up.
    assert await async_setup_component(hass, "timer_list", {})
    timers = VpeTimers()
    if timer_list:
        await _add_timer_list(hass, timers, vpe)

    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "intent", {})
    assert await async_setup_component(hass, "conversation", {})

    data = {**ENTRY_DATA, CONF_DEVICE_ID: vpe.id, CONF_TTS_ENTITY: "tts.test", CONF_MEDIA_PLAYER_ENTITY: "media_player.test", **(data or {})}
    entry = MockConfigEntry(domain=DOMAIN, data=data, options=options or {}, title="Test VPE")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    speech = async_mock_service(hass, "tts", "speak")

    rig = Rig(hass, freezer, vpe, timers, entry, speech)
    await hass.services.async_call("text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_4_entity", "value": "timer"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": f"switch.{SUFFIX}_control_mode"}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": ACTIVE, "value": 4}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": DURATION, "value": 25}, blocking=True)
    await rig.settle(5)
    rig.speech.clear()
    return rig


async def _add_timer_list(hass, timers: VpeTimers, vpe) -> None:
    await hass.data[DATA_COMPONENT].async_add_entities([timers])
    await hass.async_block_till_done()
    er.async_get(hass).async_update_entity(timers.entity_id, device_id=vpe.id)
    await hass.async_block_till_done()


@pytest.fixture
async def rig(hass, freezer) -> Rig:
    return await _rig(hass, freezer)


# ── The dial ───────────────────────────────────────────────────────────────


async def test_the_knob_sets_the_duration_and_says_it(rig):
    await rig.knob(50)  # half way: 30.5 minutes, rounded as before
    assert float(rig.state(DURATION)) == 30
    assert rig.said == ["30 minute timer. Press to start."]
    assert rig.live == []


async def test_press_starts_a_home_assistant_timer_of_that_duration(rig):
    await rig.press()
    [timer] = rig.live
    assert timer.status == TimerStatus.ACTIVE
    assert timer.total_duration == timedelta(minutes=25)
    assert rig.state(STATE) == "running"
    end = dt_util.parse_datetime(rig.state(END))
    assert timedelta(minutes=24, seconds=55) < end - dt_util.utcnow() <= timedelta(minutes=25)
    assert rig.said == ["25 minute timer started."]


async def test_press_pauses_and_resumes(rig):
    await rig.press()
    await rig.settle(5 * 60)
    await rig.press()
    [timer] = rig.live
    assert timer.status == TimerStatus.PAUSED
    assert rig.state(STATE) == "paused"
    assert rig.state(END).startswith("P")
    assert rig.said[-1] == "Timer paused. 19 minutes remaining."
    # The gauge shows the time left.
    assert 75 <= float(rig.state(GAUGE)) <= 80

    await rig.press()
    assert rig.live[0].status == TimerStatus.ACTIVE
    assert rig.state(STATE) == "running"
    assert rig.said[-1] == "Timer resumed."


async def test_long_press_cancels_and_a_quick_press_does_not_restart(rig):
    await rig.press()
    await rig.press("long_press")
    assert rig.live == []
    assert rig.state(STATE) == "idle"
    assert rig.said[-1] == "Timer cancelled."
    # The gauge goes back to showing the duration.
    assert float(rig.state(GAUGE)) == pytest.approx(41, abs=1)

    await rig.press()  # within 3 s of cancelling
    assert rig.live == []
    await rig.settle(3)
    await rig.press()
    assert len(rig.live) == 1


async def test_the_knob_does_nothing_while_a_timer_runs_or_is_paused(rig):
    await rig.press()
    await rig.knob(90)
    assert float(rig.state(DURATION)) == 25
    await rig.press()  # pause
    await rig.knob(10)
    assert float(rig.state(DURATION)) == 25
    assert not [m for m in rig.said if "Press to start" in m]


async def test_presses_on_another_bank_leave_the_timer_alone(rig):
    await rig.press()
    await rig.hass.services.async_call("number", "set_value", {"entity_id": ACTIVE, "value": 1}, blocking=True)
    await rig.settle()
    await rig.press("long_press")
    assert len(rig.live) == 1


async def test_presses_outside_control_mode_leave_the_timer_alone(rig):
    await rig.hass.services.async_call("switch", "turn_off", {"entity_id": f"switch.{SUFFIX}_control_mode"}, blocking=True)
    await rig.settle()
    await rig.press()
    assert rig.live == []


async def test_a_timer_paused_for_15_minutes_is_cancelled(rig):
    await rig.press()
    await rig.press()
    await rig.settle(14 * 60)
    assert len(rig.live) == 1
    await rig.settle(61)
    assert rig.live == []
    assert rig.state(STATE) == "idle"


# ── The alarm ──────────────────────────────────────────────────────────────


async def test_finish_shows_alerting_on_any_bank(rig):
    await rig.hass.services.async_call("number", "set_value", {"entity_id": DURATION, "value": 1}, blocking=True)
    await rig.press()
    await rig.hass.services.async_call("number", "set_value", {"entity_id": ACTIVE, "value": 1}, blocking=True)
    await rig.settle(61)
    assert rig.live == []
    # The dial stays where it is: the ring shows the alarm on any bank, and a
    # bank change now would have its name spoken over the alarm.
    assert rig.state(ACTIVE) == "1.0"
    # The firmware rings on Home Assistant's "finished"; its switch comes on.
    await rig.ring(True)
    assert rig.state(STATE) == "alerting"
    assert float(rig.state(GAUGE)) == 0
    # No spoken finish message: the alarm is the signal.
    assert not [m for m in rig.said if "up" in m.lower()]

    await rig.ring(False)  # a press on the dial, or "stop"
    assert rig.state(STATE) == "idle"
    await rig.press()  # straight after: not a new timer
    assert rig.live == []


async def test_older_firmware_never_sees_alerting(hass, freezer):
    # Firmware before 0.0.35 rings again when it sees `alerting`.
    rig = await _rig(hass, freezer, sw_version="0.0.34 (ESPHome 2026.11.2)")
    await rig.ring(True)
    assert rig.state(STATE) == "idle"


async def test_dashboard_stop_turns_the_alarm_off(rig):
    await rig.ring(True)
    await rig.hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX}, blocking=True)
    await rig.settle(0.1)
    assert rig.state(RINGING) == "off"
    assert rig.live == []


# ── Voice and the dashboard share the same timers ─────────────────────────


async def test_voice_timer_shows_on_the_dial_and_the_dial_pauses_it(rig):
    await rig.say("set a 5 minute timer")
    [timer] = rig.live
    assert timer.total_duration == timedelta(minutes=5)
    assert rig.state(STATE) == "running"
    assert float(rig.state(DURATION)) == 5
    # Assist answers the voice command itself; Pivot says nothing.
    assert rig.said == []

    await rig.press()
    assert rig.live[0].status == TimerStatus.PAUSED


async def test_voice_controls_a_timer_started_on_the_dial(rig):
    await rig.press()
    await rig.say("pause the timer")
    assert rig.live[0].status == TimerStatus.PAUSED
    assert rig.state(STATE) == "paused"
    await rig.say("cancel the timer")
    assert rig.live == []
    assert rig.state(STATE) == "idle"


async def test_added_time_moves_the_end(rig):
    await rig.press()
    before = dt_util.parse_datetime(rig.state(END))
    await rig.hass.services.async_call(
        "timer_list", "add_time",
        {"entity_id": TIMERS, "timer_id": rig.live[0].timer_id, "duration": {"minutes": 5}},
        blocking=True,
    )
    await rig.settle(0.1)
    assert dt_util.parse_datetime(rig.state(END)) - before == timedelta(minutes=5)


async def test_the_ring_follows_the_timer_finishing_first(rig):
    await rig.press()
    await rig.say("set a 2 minute timer")
    assert len(rig.live) == 2
    end = dt_util.parse_datetime(rig.state(END))
    assert end - dt_util.utcnow() <= timedelta(minutes=2)
    # A press acts on that one.
    await rig.press()
    paused = [t for t in rig.live if t.status == TimerStatus.PAUSED]
    assert [t.total_duration for t in paused] == [timedelta(minutes=2)]


async def test_dashboard_toggle_and_cancel(rig):
    await rig.hass.services.async_call("number", "set_value", {"entity_id": ACTIVE, "value": 1}, blocking=True)
    await rig.hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX}, blocking=True)
    await rig.settle(0.1)
    assert rig.state(ACTIVE) == "4.0"
    assert len(rig.live) == 1
    await rig.hass.services.async_call(DOMAIN, "timer_cancel", {"device": SUFFIX}, blocking=True)
    await rig.settle(0.1)
    assert rig.live == []


async def test_dashboard_cancel_does_nothing_when_idle(rig):
    await rig.hass.services.async_call(DOMAIN, "timer_cancel", {"device": SUFFIX}, blocking=True)
    await rig.settle(0.1)
    assert rig.said == []


async def test_switch_to_the_timer_bank_when_a_timer_starts(hass, freezer):
    rig = await _rig(hass, freezer, options={CONF_TIMER_SWITCH_BANK: True})
    await hass.services.async_call("number", "set_value", {"entity_id": ACTIVE, "value": 2}, blocking=True)
    await rig.settle()
    await rig.say("set a 10 minute timer")
    assert rig.state(ACTIVE) == "4.0"


# ── Moving off the old blueprints ─────────────────────────────────────────


async def test_old_timer_automations_raise_an_issue_and_pivot_stands_back(hass, freezer, tmp_path):
    rig = await _rig(hass, freezer)
    hass.config.config_dir = str(tmp_path)
    folder = tmp_path / "blueprints" / "automation" / "someone"
    folder.mkdir(parents=True)
    (folder / "pivot_timer.yaml").write_text(
        "blueprint:\n  name: Pivot - Timer Control\n  domain: automation\n"
        "triggers:\n  - trigger: event\n    event_type: never_fired\nactions: []\n"
    )
    assert await async_setup_component(hass, "automation", {"automation": [
        {"alias": "Old timer", "use_blueprint": {"path": "someone/pivot_timer.yaml", "input": {}}},
    ]})
    await hass.async_block_till_done()

    await rig.press()
    assert rig.live == []
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"old_timer_automations_{rig.entry.entry_id}")
    assert issue is not None
    assert "Old timer" in issue.translation_placeholders["automations"]

    await hass.services.async_call("automation", "turn_off", {"entity_id": "automation.old_timer"}, blocking=True)
    await rig.settle(5)
    await rig.press()
    assert len(rig.live) == 1
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"old_timer_automations_{rig.entry.entry_id}") is None


async def test_retired_entities_are_removed(hass, freezer):
    reg = er.async_get(hass)
    old = reg.async_get_or_create("text", DOMAIN, f"pivot_{SUFFIX}_timer_restore_dim", suggested_object_id=f"{SUFFIX}_timer_restore_dim")
    await _rig(hass, freezer)
    assert reg.async_get(old.entity_id) is None


# ── The phrases the Timer page lists ──────────────────────────────────────

@pytest.mark.parametrize(
    "phrase",
    ["set a timer for 10 minutes", "set a 10 minute timer", "start a 1 hour timer", "set a 45 second timer",
     "set a 10 minute pasta timer"],
)
async def test_documented_start_phrases(rig, phrase):
    await rig.say(phrase)
    assert len(rig.live) == 1


async def test_documented_control_phrases(rig):
    await rig.say("set a 10 minute timer")
    await rig.say("pause the timer")
    assert rig.live[0].status == TimerStatus.PAUSED
    await rig.say("resume the timer")
    assert rig.live[0].status == TimerStatus.ACTIVE
    await rig.say("add 5 minutes to the timer")
    assert rig.live[0].total_duration == timedelta(minutes=15)
    result = await rig.say("how much time is left on the timer")
    assert "minute" in result.response.speech["plain"]["speech"]
    await rig.say("cancel the timer")
    assert rig.live == []


# ── Review fixes ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.0.35 (ESPHome 2026.11.2)", (0, 0, 35)),
        ("0.0.35", (0, 0, 35)),
        # Firmware without an ESPHome `project:` (Pivot before v0.0.30) shows
        # ESPHome's own version and build time. That is not a firmware
        # version: read as one, 2026.11.2 counted as newer than any Pivot.
        ("2026.11.2 (Nov 30 2026, 10:00:00)", None),
        ("dev", None),
        ("", None),
        (None, None),
    ],
)
def test_firmware_version_reads_what_home_assistant_shows(raw, expected):
    assert firmware_version(raw) == expected


async def test_a_timer_list_registered_after_setup_is_picked_up(hass, freezer):
    rig = await _rig(hass, freezer, timer_list=False)
    await rig.press()
    assert rig.live == []
    await _add_timer_list(hass, rig.timers, rig.vpe)
    await rig.settle(5)
    await rig.press()
    assert len(rig.live) == 1
    assert rig.state(STATE) == "running"


async def test_the_gauge_follows_a_running_timer(rig):
    await rig.hass.services.async_call("number", "set_value", {"entity_id": DURATION, "value": 10}, blocking=True)
    await rig.press()
    assert float(rig.state(GAUGE)) == 100
    for _ in range(6):
        await rig.settle(30)
    # 3 minutes into 10: 70 % left.
    assert float(rig.state(GAUGE)) == pytest.approx(70, abs=1)


async def test_turning_the_knob_while_running_puts_the_gauge_back(rig):
    await rig.press()
    await rig.knob(10)  # the firmware sends what it showed while turning
    assert float(rig.state(DURATION)) == 25
    await rig.settle(2)
    assert float(rig.state(GAUGE)) == pytest.approx(100, abs=1)


async def test_two_presses_at_once_start_one_timer(rig, monkeypatch):
    # Creating a timer takes a moment (as it can with a busy Home Assistant):
    # a second press arriving meanwhile must not start a second timer.
    create = rig.timers.async_create_timer

    async def slow_create(**kwargs):
        for _ in range(5):
            await asyncio.sleep(0)
        return await create(**kwargs)

    monkeypatch.setattr(rig.timers, "async_create_timer", slow_create)
    await asyncio.gather(
        rig.hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX}, blocking=True),
        rig.hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX}, blocking=True),
    )
    await rig.settle(0.1)
    # The second press saw the first timer and paused it; never two timers.
    assert len(rig.live) == 1


async def test_a_voice_timer_alongside_another_leaves_the_duration(rig):
    await rig.press()  # 25 minutes
    await rig.say("set a 5 minute timer")
    assert float(rig.state(DURATION)) == 25


async def test_switching_to_the_timer_bank_is_not_announced(hass, freezer):
    rig = await _rig(hass, freezer, options={CONF_TIMER_SWITCH_BANK: True}, data={CONF_ANNOUNCEMENTS: True})
    await hass.services.async_call("switch", "turn_on", {"entity_id": f"switch.{SUFFIX}_announcements"}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": ACTIVE, "value": 2}, blocking=True)
    await rig.settle()
    rig.speech.clear()
    await rig.say("set a 10 minute timer")
    assert rig.state(ACTIVE) == "4.0"
    assert rig.said == []


async def test_the_old_automation_issue_clears_when_they_are_switched_off(hass, freezer, tmp_path):
    rig = await _rig(hass, freezer)
    hass.config.config_dir = str(tmp_path)
    folder = tmp_path / "blueprints" / "automation" / "someone"
    folder.mkdir(parents=True)
    (folder / "pivot_timer_voice.yaml").write_text(
        "blueprint:\n  name: Pivot - Timer - Voice\n  domain: automation\n"
        "triggers:\n  - trigger: event\n    event_type: never_fired\nactions: []\n"
    )
    assert await async_setup_component(hass, "automation", {"automation": [
        {"alias": "Old voice", "use_blueprint": {"path": "someone/pivot_timer_voice.yaml", "input": {}}},
    ]})
    await rig.settle()
    await rig.press()
    issue_id = f"old_timer_automations_{rig.entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    await hass.services.async_call("automation", "turn_off", {"entity_id": "automation.old_voice"}, blocking=True)
    await rig.settle()
    # Cleared without anyone pressing anything.
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


# ── Third review ───────────────────────────────────────────────────────────


async def test_timers_are_sent_again_when_the_voice_pe_reconnects(rig):
    await rig.press()
    await rig.say("set a 5 minute timer")
    await rig.press()  # pauses the 5-minute one (it finishes first)
    rig.timers.sent.clear()
    # The Voice PE drops off and comes back; its switch shows it.
    rig.hass.states.async_set(RINGING, "unavailable")
    await rig.settle(0.1)
    rig.hass.states.async_set(RINGING, "off")
    await rig.settle(4)
    sent = {(e.item.timer_id, e.item.status) for e in rig.timers.sent}
    assert sent == {(t.timer_id, t.status) for t in rig.live}
    assert all(e.event_type == "time_changed" for e in rig.timers.sent)
    # And again later, in case the first went before the Voice PE took it.
    await rig.settle(30)
    assert len(rig.timers.sent) == 3 * len(rig.live)


async def test_nothing_is_sent_again_without_a_reconnect(rig):
    await rig.press()
    rig.timers.sent.clear()
    await rig.ring(True)
    await rig.ring(False)
    await rig.settle(40)
    assert rig.timers.sent == []


async def test_dashboard_stop_leaves_the_bank_alone(rig):
    await rig.hass.services.async_call("number", "set_value", {"entity_id": ACTIVE, "value": 1}, blocking=True)
    await rig.settle()
    await rig.ring(True)
    await rig.hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX}, blocking=True)
    await rig.settle(0.1)
    assert rig.state(RINGING) == "off"
    assert rig.state(ACTIVE) == "1.0"


async def test_dashboard_switch_to_the_timer_bank_is_not_announced(hass, freezer):
    rig = await _rig(hass, freezer, data={CONF_ANNOUNCEMENTS: True})
    await hass.services.async_call("switch", "turn_on", {"entity_id": f"switch.{SUFFIX}_announcements"}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": ACTIVE, "value": 1}, blocking=True)
    await rig.settle()
    rig.speech.clear()
    await hass.services.async_call(DOMAIN, "timer_toggle", {"device": SUFFIX}, blocking=True)
    await rig.settle(0.1)
    assert rig.state(ACTIVE) == "4.0"
    assert rig.said == ["25 minute timer started."]


async def test_a_renamed_timer_list_is_followed(rig):
    reg = er.async_get(rig.hass)
    reg.async_update_entity(TIMERS, new_entity_id="timer_list.kitchen_dial_timers")
    await rig.settle()
    await rig.press()
    assert len(rig.live) == 1
    assert rig.state(STATE) == "running"


async def test_pointing_a_bank_at_the_timer_mid_countdown_shows_the_time_left(rig):
    await rig.press()
    await rig.settle(5 * 60)  # 20 of 25 minutes left: 80 %
    await rig.hass.services.async_call("text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_2_entity", "value": "timer"}, blocking=True)
    await rig.hass.services.async_call("text", "set_value", {"entity_id": f"text.{SUFFIX}_bank_4_entity", "value": ""}, blocking=True)
    await rig.settle()
    assert float(rig.state(f"number.{SUFFIX}_bank_2_value")) == pytest.approx(80, abs=1)


async def test_the_end_time_is_in_whole_seconds(rig):
    rig.freezer.tick(timedelta(microseconds=123456))
    await rig.press()
    assert "." not in rig.state(END)
    assert dt_util.parse_datetime(rig.state(END)) is not None


# ── Fourth review ──────────────────────────────────────────────────────────


async def test_a_timer_paused_when_pivot_reloads_is_still_cancelled_after_15_minutes(rig):
    await rig.press()
    await rig.press()  # paused
    # Any change in Configure reloads Pivot.
    assert await rig.hass.config_entries.async_reload(rig.entry.entry_id)
    await rig.settle()
    await rig.settle(14 * 60)
    assert len(rig.live) == 1
    await rig.settle(61)
    assert rig.live == []


async def test_the_timer_state_carries_the_length_of_the_timer_shown(rig):
    def total():
        return rig.hass.states.get(STATE).attributes.get("total_seconds")

    assert total() is None
    await rig.press()  # the dial's 25 minutes
    assert total() == 25 * 60
    await rig.say("set a 30 second timer")  # shown first: it finishes first
    assert total() == 30
    await rig.settle(31)
    assert total() == 25 * 60
    await rig.press("long_press")
    assert rig.state(STATE) == "idle"
    assert total() is None


async def test_a_duration_set_in_home_assistant_moves_the_idle_gauge(rig):
    await rig.hass.services.async_call("number", "set_value", {"entity_id": DURATION, "value": 60}, blocking=True)
    await rig.settle()
    assert float(rig.state(GAUGE)) == 100
    # Not while a timer runs: the gauge follows the timer then.
    await rig.press()
    await rig.settle(6 * 60)  # 54 of 60 minutes left
    await rig.hass.services.async_call("number", "set_value", {"entity_id": DURATION, "value": 1}, blocking=True)
    await rig.settle()
    assert float(rig.state(GAUGE)) == pytest.approx(90, abs=1)


async def test_the_knob_is_not_snapped_back_as_it_sets_the_duration(rig):
    # 50 is 30.5 minutes, set as 30; the gauge stays where the knob put it.
    await rig.knob(50)
    assert float(rig.state(DURATION)) == 30
    assert float(rig.state(GAUGE)) == 50
