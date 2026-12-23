"""The device suffix the firmware reports (Pivot firmware 0.0.38+).

Two dials, or a dial and its entry, that disagree on the suffix used to fail
silently. These tests build Voice PEs the way Home Assistant's ESPHome
integration registers them: a device, its button, and (new firmware) a
"Pivot device suffix" sensor whose unique ID ends in its object ID.
"""
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.pivot.const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_SUFFIX,
    CONF_ESPHOME_DEVICE_NAME,
    DOMAIN,
)
from custom_components.pivot.diagnostics import async_get_config_entry_diagnostics
from custom_components.pivot.identity import (
    mismatch_issue_id,
    reported_suffix,
    shared_issue_id,
)

from .const import ENTRY_DATA, SUFFIX


async def _vpe(hass, name: str, mac: str, suffix: str | None, *, unique_id: bool = True):
    """A Voice PE in ESPHome; `suffix` None = firmware that reports none."""
    esphome = MockConfigEntry(domain="esphome", data={"device_name": name})
    esphome.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=esphome.entry_id, identifiers={("esphome", mac)}, name=name,
    )
    reg = er.async_get(hass)
    button = reg.async_get_or_create(
        "event", "esphome", f"{mac}-event-button_press", config_entry=esphome,
        device_id=device.id, original_device_class="button",
        suggested_object_id=f"{name}_button_press",
    )
    hass.states.async_set(button.entity_id, "2026-12-01T00:00:00+00:00", {"event_type": "single_press"})
    sensor_id = None
    if suffix is not None:
        sensor = reg.async_get_or_create(
            "sensor", "esphome",
            f"{mac}-textsensor-pivot_device_suffix" if unique_id else f"{mac}-other",
            config_entry=esphome, device_id=device.id,
            original_name="Pivot device suffix",
            suggested_object_id=f"{name}_pivot_device_suffix",
        )
        sensor_id = sensor.entity_id
        hass.states.async_set(sensor_id, suffix)
    await hass.async_block_till_done()
    return device, sensor_id


async def _pivot(hass, device, suffix: str = SUFFIX, title: str = "Kitchen VPE"):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_DEVICE_ID: device.id, CONF_DEVICE_SUFFIX: suffix},
        title=title,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _issue(hass, issue_id):
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


# --- reading it -------------------------------------------------------------

async def test_reported_suffix_is_read_from_the_firmware_sensor(hass):
    device, _ = await _vpe(hass, "kitchen", "aa:00:00:00:00:01", "ha_voice_kitchen")
    assert reported_suffix(hass, device.id) == "ha_voice_kitchen"


async def test_found_by_name_when_the_unique_id_differs(hass):
    device, _ = await _vpe(hass, "kitchen", "aa:00:00:00:00:02", "ha_voice_kitchen", unique_id=False)
    assert reported_suffix(hass, device.id) == "ha_voice_kitchen"


async def test_older_firmware_reports_nothing(hass):
    device, _ = await _vpe(hass, "kitchen", "aa:00:00:00:00:03", None)
    assert reported_suffix(hass, device.id) is None


async def test_unavailable_sensor_reports_nothing(hass):
    device, sensor = await _vpe(hass, "kitchen", "aa:00:00:00:00:04", "ha_voice_kitchen")
    hass.states.async_set(sensor, "unavailable")
    assert reported_suffix(hass, device.id) is None


# --- the mismatch notice ----------------------------------------------------

async def test_matching_suffix_raises_nothing(hass):
    device, _ = await _vpe(hass, "kitchen", "aa:00:00:00:01:01", SUFFIX)
    entry = await _pivot(hass, device)
    assert _issue(hass, mismatch_issue_id(entry)) is None
    assert _issue(hass, shared_issue_id(entry)) is None


async def test_mismatch_raises_a_notice_that_clears_after_a_reflash(hass):
    device, sensor = await _vpe(hass, "white", "aa:00:00:00:01:02", "ha_voice_white")
    entry = await _pivot(hass, device, suffix="home_assistant_voice_white", title="Patio VPE")
    issue = _issue(hass, mismatch_issue_id(entry))
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_placeholders == {
        "name": "Patio VPE", "firmware": "ha_voice_white", "entry": "home_assistant_voice_white",
    }

    # The device is rebuilt with the entry's suffix.
    hass.states.async_set(sensor, "home_assistant_voice_white")
    await hass.async_block_till_done()
    assert _issue(hass, mismatch_issue_id(entry)) is None


async def test_an_unavailable_sensor_keeps_the_notice(hass):
    device, sensor = await _vpe(hass, "white", "aa:00:00:00:01:03", "ha_voice_white")
    entry = await _pivot(hass, device, suffix="something_else")
    hass.states.async_set(sensor, "unavailable")
    await hass.async_block_till_done()
    assert _issue(hass, mismatch_issue_id(entry)) is not None


async def test_firmware_without_the_sensor_raises_nothing(hass):
    device, _ = await _vpe(hass, "old", "aa:00:00:00:01:04", None)
    entry = await _pivot(hass, device, suffix="anything")
    assert _issue(hass, mismatch_issue_id(entry)) is None


async def test_a_sensor_that_appears_later_is_checked(hass):
    """The sensor is registered the first time new firmware connects."""
    device, _ = await _vpe(hass, "kitchen", "aa:00:00:00:01:05", None)
    entry = await _pivot(hass, device, suffix="wrong_suffix")
    assert _issue(hass, mismatch_issue_id(entry)) is None

    esphome_entry_id = device.config_entry_id
    sensor = er.async_get(hass).async_get_or_create(
        "sensor", "esphome", "aa:00:00:00:01:05-textsensor-pivot_device_suffix",
        config_entry=hass.config_entries.async_get_entry(esphome_entry_id),
        device_id=device.id, original_name="Pivot device suffix",
    )
    hass.states.async_set(sensor.entity_id, "ha_voice_kitchen")
    await hass.async_block_till_done()
    assert _issue(hass, mismatch_issue_id(entry)) is not None


# --- two dials, one suffix --------------------------------------------------

async def test_two_dials_with_one_suffix_raise_a_notice(hass):
    kitchen, _ = await _vpe(hass, "kitchen", "aa:00:00:00:02:01", SUFFIX)
    copy, copy_sensor = await _vpe(hass, "lounge", "aa:00:00:00:02:02", SUFFIX)
    entry = await _pivot(hass, kitchen)
    issue = _issue(hass, shared_issue_id(entry))
    assert issue is not None
    assert issue.translation_placeholders == {"name": "Kitchen VPE", "suffix": SUFFIX, "other": "lounge"}

    # The copy is rebuilt with its own suffix.
    hass.states.async_set(copy_sensor, "ha_voice_lounge")
    await hass.async_block_till_done()
    assert _issue(hass, shared_issue_id(entry)) is None


async def test_similar_names_and_suffixes_are_not_confused(hass):
    """ha_voice_kitchen and ha_voice_kitchen_2 are different dials."""
    one, _ = await _vpe(hass, "kitchen", "aa:00:00:00:02:03", "ha_voice_kitchen")
    two, _ = await _vpe(hass, "kitchen-2", "aa:00:00:00:02:04", "ha_voice_kitchen_2")
    first = await _pivot(hass, one, suffix="ha_voice_kitchen", title="Kitchen")
    second = await _pivot(hass, two, suffix="ha_voice_kitchen_2", title="Kitchen 2")
    for entry in (first, second):
        assert _issue(hass, mismatch_issue_id(entry)) is None
        assert _issue(hass, shared_issue_id(entry)) is None


async def test_notices_go_with_the_entry(hass):
    kitchen, _ = await _vpe(hass, "kitchen", "aa:00:00:00:02:05", "other_suffix")
    await _vpe(hass, "lounge", "aa:00:00:00:02:06", SUFFIX)
    entry = await _pivot(hass, kitchen)
    assert _issue(hass, mismatch_issue_id(entry)) is not None
    assert _issue(hass, shared_issue_id(entry)) is not None
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, mismatch_issue_id(entry)) is None
    assert _issue(hass, shared_issue_id(entry)) is None


async def test_diagnostics_show_the_reported_suffix(hass):
    device, _ = await _vpe(hass, "kitchen", "aa:00:00:00:02:07", "ha_voice_kitchen")
    entry = await _pivot(hass, device, suffix="ha_voice_kitchen")
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["firmware_suffix"] == "ha_voice_kitchen"


# --- setup and reconfigure --------------------------------------------------

async def _start_user_flow(hass, device):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE_ID: device.id})


async def test_setup_prefills_the_firmware_suffix(hass):
    device, _ = await _vpe(hass, "home-assistant-voice-0aaae0", "aa:00:00:00:03:01", "ha_voice_white")
    result = await _start_user_flow(hass, device)
    assert result["step_id"] == "confirm"
    suffix_key = next(k for k in result["data_schema"].schema if k == CONF_DEVICE_SUFFIX)
    # Not the ESPHome-name guess "home_assistant_voice_0aaae0".
    assert suffix_key.default() == "ha_voice_white"


async def test_setup_refuses_a_suffix_the_firmware_does_not_use(hass):
    device, _ = await _vpe(hass, "home-assistant-voice-0aaae0", "aa:00:00:00:03:02", "ha_voice_white")
    result = await _start_user_flow(hass, device)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"firmware_confirmed": True, CONF_DEVICE_SUFFIX: "home_assistant_voice_0aaae0"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_DEVICE_SUFFIX: "suffix_not_firmware"}
    assert result["description_placeholders"]["firmware"] == "ha_voice_white"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"firmware_confirmed": True, CONF_DEVICE_SUFFIX: "ha_voice_white"}
    )
    assert result["step_id"] == "options"


async def test_setup_with_older_firmware_still_guesses_from_the_name(hass):
    device, _ = await _vpe(hass, "home-assistant-voice-0aaae0", "aa:00:00:00:03:03", None)
    result = await _start_user_flow(hass, device)
    suffix_key = next(k for k in result["data_schema"].schema if k == CONF_DEVICE_SUFFIX)
    assert suffix_key.default() == "home_assistant_voice_0aaae0"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"firmware_confirmed": True, CONF_DEVICE_SUFFIX: "anything_typed"}
    )
    assert result["step_id"] == "options"


async def test_reconfigure_refuses_a_device_built_with_another_suffix(hass):
    old, _ = await _vpe(hass, "old-copy", "aa:00:00:00:04:01", SUFFIX)
    other, _ = await _vpe(hass, "other-dial", "aa:00:00:00:04:02", "ha_voice_other")
    same, _ = await _vpe(hass, "new-copy", "aa:00:00:00:04:03", SUFFIX)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_DEVICE_ID: old.id, CONF_ESPHOME_DEVICE_NAME: "old-copy"},
        title="Kitchen VPE",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE_ID: other.id})
    assert result["errors"] == {CONF_DEVICE_ID: "device_suffix_differs"}
    assert result["description_placeholders"]["firmware"] == "ha_voice_other"
    assert result["description_placeholders"]["entry"] == SUFFIX

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_DEVICE_ID: same.id})
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_DEVICE_ID] == same.id


# --- review pass: registry events ------------------------------------------

async def test_other_registry_changes_do_not_rescan(hass, monkeypatch):
    from custom_components.pivot import identity

    device, _ = await _vpe(hass, "kitchen", "aa:00:00:00:05:01", SUFFIX)
    await _pivot(hass, device)
    scans = []
    real = identity.suffix_sensors
    monkeypatch.setattr(identity, "suffix_sensors", lambda h: scans.append(1) or real(h))

    reg = er.async_get(hass)
    for n in range(20):
        reg.async_get_or_create("sensor", "other", f"unrelated-{n}", suggested_object_id=f"unrelated_{n}")
    await hass.async_block_till_done()
    assert scans == []


async def test_a_renamed_suffix_sensor_is_still_followed(hass):
    device, sensor = await _vpe(hass, "white", "aa:00:00:00:05:02", SUFFIX)
    entry = await _pivot(hass, device)
    er.async_get(hass).async_update_entity(sensor, new_entity_id="sensor.white_dial_suffix")
    await hass.async_block_till_done()
    hass.states.async_set("sensor.white_dial_suffix", "ha_voice_other")
    await hass.async_block_till_done()
    assert _issue(hass, mismatch_issue_id(entry)) is not None
