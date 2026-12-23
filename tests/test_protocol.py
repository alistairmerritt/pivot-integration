"""End-to-end failure scenarios between Home Assistant, Pivot and a dial.

Each test drives tests/fake_dial.py, a model of a Voice PE running Pivot
firmware (see its docstring for what it is built from and what it isn't).
They check what the dial ends up showing and what Home Assistant ends up
doing across restarts, reloads, dropped connections, fast input and two
dials at once. What the model cannot show, a real Voice PE must: these are
listed in the hardware checklist of the December 2026 audit.
"""
import math
from datetime import timedelta

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context, CoreState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.pivot.const import (
    CONF_ANNOUNCEMENTS,
    CONF_DEVICE_ID,
    CONF_DEVICE_SUFFIX,
    CONF_MEDIA_PLAYER_ENTITY,
    CONF_TTS_ENTITY,
    DOMAIN,
)

from .const import ENTRY_DATA, SUFFIX
from .fake_dial import CONTRACT, FakeDial

# What an automation's writes carry: a parent context.
USER = Context(parent_id="01HAUTOMATIONRUN0000000000")


async def _pivot(hass, dial: FakeDial, *, starting: bool = False, **data):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_DEVICE_ID: dial.device.id, CONF_DEVICE_SUFFIX: dial.suffix, **data},
        title=dial.node,
    )
    entry.add_to_hass(hass)
    if starting:
        hass.set_state(CoreState.starting)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    if starting:
        hass.set_state(CoreState.running)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
    return entry


async def _set(hass, domain, service, entity_id, **data):
    """A change made in Home Assistant, as by an automation: it carries a
    parent context. (A bare context is what the firmware's writes look like.)"""
    await hass.services.async_call(
        domain, service, {"entity_id": entity_id, **data}, blocking=True, context=USER
    )
    await hass.async_block_till_done()


async def _ready(hass, suffix=SUFFIX, light="light.kitchen", **dial_kwargs):
    """A connected dial in Control Mode with a light on bank 1."""
    dial = FakeDial(hass, suffix, **dial_kwargs)
    dial.register()
    entry = await _pivot(hass, dial)
    dial.connect()
    hass.states.async_set(light, "off")  # the gauge starts at 0
    await _set(hass, "text", "set_value", f"text.{suffix}_bank_1_entity", value=light)
    await _set(hass, "switch", "turn_on", f"switch.{suffix}_control_mode")
    assert dial.state.bank_value[0] == 0
    return entry, dial


def _gauge(hass, bank=1, suffix=SUFFIX) -> float:
    return float(hass.states.get(f"number.{suffix}_bank_{bank}_value").state)


# ── Start-up order ─────────────────────────────────────────────────────────

async def test_home_assistant_up_before_the_dial(hass):
    """The dial connects to a running Home Assistant and gets every value."""
    dial = FakeDial(hass, SUFFIX)
    dial.register()
    await _pivot(hass, dial)
    await _set(hass, "switch", "turn_on", f"switch.{SUFFIX}_control_mode")
    await _set(hass, "number", "set_value", f"number.{SUFFIX}_bank_3_value", value=40)
    await _set(hass, "number", "set_value", f"number.{SUFFIX}_active_bank", value=3)

    dial.connect()
    assert dial.state.control_mode is True
    assert dial.state.bank_value[2] == 40
    assert dial.state.active_bank == 2


async def test_dial_connected_before_pivot_has_loaded(hass):
    """Home Assistant restarting: the dial reconnects first, Pivot loads later.

    It subscribed to entities that didn't exist yet. Home Assistant 2026.12
    sends an entity the moment it appears, and Pivot's settings push repairs
    the rest once Home Assistant has started.
    """
    dial = FakeDial(hass, SUFFIX)
    dial.register()
    dial.connect()
    assert dial.received == []  # nothing to send yet

    await _pivot(hass, dial, starting=True)
    reads = {template.format(suffix=SUFFIX) for template in CONTRACT["reads"]}
    assert reads <= {entity_id for entity_id, _ in dial.received}
    assert len(dial.pushes) == 1
    assert dial.pushes[0].service.endswith("pivot_sync_settings_v2")


# ── Restarts and reloads ───────────────────────────────────────────────────

async def test_pivot_reload_keeps_the_dial_working(hass):
    """Saving in Configure reloads Pivot; its entities are briefly unavailable."""
    entry, dial = await _ready(hass)
    await dial.turn(5)  # 10 %
    assert dial.state.bank_value[0] == 10

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    sent = [raw for entity_id, raw in dial.received if entity_id == f"number.{SUFFIX}_bank_1_value"]
    assert "unavailable" in sent  # what Home Assistant really sends
    assert dial.state.bank_value[0] == 10  # ... and the dial ignored it

    await dial.turn(1)
    assert _gauge(hass) == 12


async def test_older_firmware_froze_the_knob_during_a_reload(hass):
    """Before firmware 0.0.38 the "unavailable" became NaN in the bank value,
    and the knob could not move it: the bug the firmware fix addresses."""
    entry, dial = await _ready(hass, nan_guard=False)
    await dial.turn(5)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert math.isnan(dial.state.bank_value[0])
    await dial.turn(1)
    assert math.isnan(dial.state.bank_value[0])  # frozen

    # Pivot coming back sends the real value, which is what unfroze it.
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert dial.state.bank_value[0] == 10


async def test_removing_pivot_sends_no_value_and_the_dial_keeps_its_own(hass):
    entry, dial = await _ready(hass)
    await dial.turn(10)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    sent = [raw for entity_id, raw in dial.received if entity_id == f"number.{SUFFIX}_bank_1_value"]
    assert sent[-1] in ("unavailable", "None")
    assert dial.state.bank_value[0] == 20


async def test_dial_restart_while_home_assistant_runs(hass):
    """Changes made while the dial was off reach it when it reconnects."""
    _, dial = await _ready(hass)
    dial.disconnect()
    await _set(hass, "number", "set_value", f"number.{SUFFIX}_bank_1_value", value=70)
    await _set(hass, "light", "turn_on", f"light.{SUFFIX}_bank_2_color_light", rgb_color=[255, 0, 0])
    await _set(hass, "switch", "turn_off", f"switch.{SUFFIX}_control_mode")

    dial.connect()
    assert dial.state.bank_value[0] == 70
    assert dial.state.color[1] == (255, 0, 0)
    assert dial.state.control_mode is False


async def test_settings_push_waits_for_an_offline_dial(hass, freezer):
    """Home Assistant restarts while the dial is unplugged: the push retries
    until the dial is back, instead of recording a success it never had."""
    dial = FakeDial(hass, SUFFIX)
    dial.register()
    await _pivot(hass, dial, starting=True)
    assert dial.pushes == []

    dial.connect()
    freezer.tick(timedelta(seconds=6))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(dial.pushes) == 1


# ── Dropped connections ────────────────────────────────────────────────────

async def test_repeated_drops_leave_the_dial_in_step(hass):
    _, dial = await _ready(hass)
    subscriptions = len(dial._unsubs)
    for i in range(10):
        dial.disconnect()
        await _set(hass, "number", "set_value", f"number.{SUFFIX}_bank_1_value", value=i * 7)
        dial.connect()
        assert dial.state.bank_value[0] == i * 7
        assert len(dial._unsubs) == subscriptions  # no listeners pile up


async def test_turns_while_offline_are_lost_and_home_assistant_wins(hass):
    """The firmware's homeassistant.action is dropped while disconnected.

    The dial shows its own value until it reconnects, then Home Assistant's.
    Nothing is replayed later: a light never jumps to a stale knob position.
    """
    _, dial = await _ready(hass)
    calls = async_mock_service(hass, "light", "turn_on")
    before = _gauge(hass)
    dial.disconnect()
    await dial.turn(10)
    assert dial.dropped_writes == 1
    assert calls == []

    dial.connect()
    await hass.async_block_till_done()
    assert dial.state.bank_value[0] == before
    assert calls == []


async def test_a_long_outage_raises_nothing_and_recovers(hass, freezer):
    """A dial off for hours sends nothing, so no "can't hear the button"."""
    entry, dial = await _ready(hass)
    dial.disconnect()
    freezer.tick(timedelta(hours=3))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await _set(hass, "number", "set_value", f"number.{SUFFIX}_bank_1_value", value=33)

    issues = [i for (domain, _), i in ir.async_get(hass).issues.items() if domain == DOMAIN]
    assert issues == []
    dial.connect()
    assert dial.state.bank_value[0] == 33


# ── Fast input ─────────────────────────────────────────────────────────────

async def test_fast_turns_on_a_light_all_arrive_in_order(hass):
    _, dial = await _ready(hass)
    calls = async_mock_service(hass, "light", "turn_on")
    for _ in range(30):
        await dial.turn(1)
    assert len(calls) == 30
    assert [c.data["brightness_pct"] for c in calls] == list(range(2, 62, 2))

    # At 100 % a further turn sends 100 again: no change, so nothing to apply.
    for _ in range(25):
        await dial.turn(1)
    assert calls[-1].data["brightness_pct"] == 100
    assert len(calls) == 50


async def test_fast_turns_on_a_cover_send_one_command(hass, freezer):
    """Slow devices get only the settled value (the 400 ms debounce)."""
    _, dial = await _ready(hass)
    hass.states.async_set("cover.blind", "open", {"current_position": 0, "supported_features": 15})
    await _set(hass, "text", "set_value", f"text.{SUFFIX}_bank_1_entity", value="cover.blind")
    await hass.async_block_till_done()
    calls = async_mock_service(hass, "cover", "set_cover_position")
    for _ in range(25):
        await dial.turn(1)
    assert calls == []
    freezer.tick(timedelta(seconds=0.5))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(calls) == 1
    assert calls[0].data["position"] == round(dial.state.bank_value[0])


async def test_a_turn_straight_after_a_bank_switch_goes_to_the_new_bank(hass):
    _, dial = await _ready(hass)
    hass.states.async_set("light.desk", "on", {"brightness": 255})
    await _set(hass, "text", "set_value", f"text.{SUFFIX}_bank_2_entity", value="light.desk")
    calls = async_mock_service(hass, "light", "turn_on")

    await dial.switch_bank(+1)
    await dial.turn(-5)
    assert [c.data["entity_id"] for c in calls] == ["light.desk"]


async def test_a_turn_straight_after_switching_control_mode_on_is_applied(hass):
    _, dial = await _ready(hass)
    await dial.double_press()  # off
    calls = async_mock_service(hass, "light", "turn_on")
    await dial.double_press()  # on again
    await dial.turn(3)
    assert len(calls) == 1


# ── Two dials ──────────────────────────────────────────────────────────────

async def test_two_dials_with_similar_names_stay_apart(hass):
    one = FakeDial(hass, "ha_voice_kitchen", node="home-assistant-voice-kitchen", mac="aa:00:00:00:00:a1")
    two = FakeDial(hass, "ha_voice_kitchen_2", node="home-assistant-voice-kitchen-2", mac="aa:00:00:00:00:a2")
    for dial, light in ((one, "light.one"), (two, "light.two")):
        dial.register()
        await _pivot(hass, dial)
        dial.connect()
        hass.states.async_set(light, "on", {"brightness": 128})
        await _set(hass, "text", "set_value", f"text.{dial.suffix}_bank_1_entity", value=light)
        await _set(hass, "switch", "turn_on", f"switch.{dial.suffix}_control_mode")
    await _set(hass, "light", "turn_on", "light.ha_voice_kitchen_2_bank_1_color_light", rgb_color=[0, 255, 0])
    calls = async_mock_service(hass, "light", "turn_on")
    toggles = async_mock_service(hass, "homeassistant", "toggle")

    await one.turn(2)
    await two.turn(-4)
    await one.press()

    assert [c.data["entity_id"] for c in calls[:2]] == ["light.one", "light.two"]
    assert [c.data["entity_id"] for c in toggles] == ["light.one"]
    assert two.state.color[0] == (0, 255, 0)
    assert one.state.color[0] != (0, 255, 0)
    assert one.state.bank_value[0] != two.state.bank_value[0]


# ── Voice and announcements failing ────────────────────────────────────────

async def test_physical_controls_work_when_speech_is_unavailable(hass, freezer):
    """No TTS service at all (the speech engine is down or removed)."""
    dial = FakeDial(hass, SUFFIX)
    dial.register()
    await _pivot(
        hass, dial, **{CONF_ANNOUNCEMENTS: True, CONF_TTS_ENTITY: "tts.gone",
                       CONF_MEDIA_PLAYER_ENTITY: "media_player.vpe"},
    )
    dial.connect()
    hass.states.async_set("light.kitchen", "on", {"brightness": 128})
    hass.states.async_set("switch.lamp", "off")
    await _set(hass, "text", "set_value", f"text.{SUFFIX}_bank_1_entity", value="light.kitchen")
    await _set(hass, "text", "set_value", f"text.{SUFFIX}_bank_2_entity", value="switch.lamp")
    await _set(hass, "switch", "turn_on", f"switch.{SUFFIX}_bank_1_announce_value")
    await _set(hass, "switch", "turn_on", f"switch.{SUFFIX}_control_mode")
    lights = async_mock_service(hass, "light", "turn_on")
    toggles = async_mock_service(hass, "homeassistant", "toggle")

    await dial.turn(4)
    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass)  # the value announcement fires, and fails
    await hass.async_block_till_done()
    await dial.switch_bank(+1)  # its name would be announced: fails too
    await dial.press()

    assert len(lights) == 1
    assert [c.data["entity_id"] for c in toggles] == ["switch.lamp"]


async def test_physical_controls_work_when_speech_raises(hass, freezer):
    """The TTS service exists but every call fails (cloud TTS timing out)."""
    async def _fail(call):
        raise HomeAssistantError("TTS timed out")

    hass.services.async_register("tts", "speak", _fail)
    dial = FakeDial(hass, SUFFIX)
    dial.register()
    await _pivot(
        hass, dial, **{CONF_ANNOUNCEMENTS: True, CONF_TTS_ENTITY: "tts.cloud",
                       CONF_MEDIA_PLAYER_ENTITY: "media_player.vpe"},
    )
    dial.connect()
    hass.states.async_set("light.kitchen", "on", {"brightness": 128})
    await _set(hass, "text", "set_value", f"text.{SUFFIX}_bank_1_entity", value="light.kitchen")
    await _set(hass, "switch", "turn_on", f"switch.{SUFFIX}_bank_1_announce_value")
    await _set(hass, "switch", "turn_on", f"switch.{SUFFIX}_control_mode")
    lights = async_mock_service(hass, "light", "turn_on")
    for _ in range(3):
        await dial.turn(2)
        freezer.tick(timedelta(seconds=1))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    assert len(lights) == 3


# ── Unexpected data ────────────────────────────────────────────────────────

async def test_values_the_dial_cannot_use_never_reach_it(hass):
    _, dial = await _ready(hass)
    await dial.turn(15)
    colour = dial.state.color[0]

    # Refused by Home Assistant before it is stored, so nothing is sent.
    try:
        await _set(hass, "text", "set_value", f"text.{SUFFIX}_bank_1_color", value="red")
    except ServiceValidationError:
        pass
    assert dial.state.color[0] == colour

    # A state that isn't a number (written around Pivot) is ignored.
    hass.states.async_set(f"number.{SUFFIX}_bank_1_value", "not-a-number")
    await hass.async_block_till_done()
    assert dial.state.bank_value[0] == 30
    hass.states.async_set(f"number.{SUFFIX}_active_bank", "unknown")
    await hass.async_block_till_done()
    assert dial.state.active_bank == 0


# ── Mismatched versions and updates ────────────────────────────────────────

async def test_old_firmware_without_v2_or_the_suffix_sensor_still_works(hass):
    _, dial = await _ready(hass, version="0.0.36", reports_suffix=False, has_v2=False)
    calls = async_mock_service(hass, "light", "turn_on")
    await dial.turn(1)
    assert len(calls) == 1
    issues = [key for key in ir.async_get(hass).issues if key[0] == DOMAIN]
    assert issues == []


async def test_an_interrupted_update_leaves_a_working_dial(hass):
    """The Voice PE drops off mid-install and comes back on its old firmware
    (ESPHome keeps the running image if the new one never completes). The
    notice stays, the dial works, and the next good install clears it."""
    from homeassistant.helpers import device_registry as dr

    from custom_components.pivot.compat import firmware_issue_id

    entry, dial = await _ready(hass, version="0.0.34")
    assert ir.async_get(hass).async_get_issue(DOMAIN, firmware_issue_id(entry)) is not None

    dial.disconnect()  # installing...
    dial.connect()  # ... interrupted: back on 0.0.34
    calls = async_mock_service(hass, "light", "turn_on")
    await dial.turn(1)
    assert len(calls) == 1
    assert ir.async_get(hass).async_get_issue(DOMAIN, firmware_issue_id(entry)) is not None

    dial.disconnect()
    dr.async_get(hass).async_update_device(dial.device.id, sw_version="0.0.38 (ESPHome 2026.12.2)")
    dial.connect()
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, firmware_issue_id(entry)) is None


# ── Active bank: whole banks only ──────────────────────────────────────────

async def test_a_fractional_active_bank_means_the_same_bank_everywhere(hass):
    """2.5 was bank 2 to Pivot and bank 3 to the firmware (which rounds)."""
    _, dial = await _ready(hass)
    hass.states.async_set("light.desk", "off")
    await _set(hass, "text", "set_value", f"text.{SUFFIX}_bank_3_entity", value="light.desk")
    calls = async_mock_service(hass, "light", "turn_on")

    await _set(hass, "number", "set_value", f"number.{SUFFIX}_active_bank", value=2.5)
    assert float(hass.states.get(f"number.{SUFFIX}_active_bank").state) == 3
    assert dial.state.active_bank == 2  # bank 3, 0-based

    await dial.turn(2)
    assert [c.data["entity_id"] for c in calls] == ["light.desk"]

    await _set(hass, "number", "set_value", f"number.{SUFFIX}_active_bank", value=1.4)
    assert float(hass.states.get(f"number.{SUFFIX}_active_bank").state) == 1
    assert dial.state.active_bank == 0
