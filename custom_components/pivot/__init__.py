"""Pivot integration."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.typing import ConfigType

from .bank_control import setup_bank_control_listener
from .button import setup_button_event_listener
from .cards import async_register_frontend
from .compat import firmware_issue_id, setup_firmware_check
from .const import (
    CONF_ANNOUNCEMENTS,
    CONF_DEVICE_SUFFIX,
    CONF_FRIENDLY_NAME,
    CONF_MEDIA_PLAYER_ENTITY,
    CONF_TTS_ENTITY,
    DOMAIN,
    NUM_BANKS,
    RETIRED_ENTITY_KEYS,
    entity_unique_id,
    option_or_data,
)
from .const import (
    entity_id as make_entity_id,
)
from .device_sync import setup_device_sync
from .entity_mappings import (
    SyncContextTracker,
    bank_is_passive,
    bank_value_held_at_zero,
    sync_value_from_entity,
)
from .identity import mismatch_issue_id, setup_identity_check, shared_issue_id
from .link_check import link_issue_id, setup_link_check
from .mirror import setup_mirror_listeners
from .services import async_setup_services
from .timers import PivotTimer, legacy_issue_id

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["number", "switch", "text", "binary_sensor", "light", "select"]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class PivotRuntimeData:
    """Runtime state for one Pivot config entry."""

    # Unsubscribe callbacks for all registered state-change listeners.
    unsubs: list[CALLBACK_TYPE] = field(default_factory=list)
    # Pending value-announcement debounce cancel handles, keyed by bank index.
    announce_cancels: dict[int, CALLBACK_TYPE] = field(default_factory=dict)
    # Context IDs of Pivot-initiated sync writes (loop prevention).
    sync_contexts: SyncContextTracker = field(default_factory=SyncContextTracker)
    # The Pivot timer, run on the Voice PE's Home Assistant timer list.
    timers: PivotTimer | None = None


PivotConfigEntry = ConfigEntry[PivotRuntimeData]


# ---------------------------------------------------------------------------
# Integration setup (once per Home Assistant run)
# ---------------------------------------------------------------------------

async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the timer services and serve the dashboard cards."""
    async_setup_services(hass)
    try:
        await async_register_frontend(hass)
    except Exception:  # noqa: BLE001 — the cards must never block Pivot itself
        _LOGGER.exception("Pivot: could not register the dashboard cards")
    return True


# ---------------------------------------------------------------------------
# Entry setup / teardown
# ---------------------------------------------------------------------------

async def async_setup_entry(hass: HomeAssistant, entry: PivotConfigEntry) -> bool:
    """Set up Pivot from a config entry."""
    data = PivotRuntimeData()
    entry.runtime_data = data

    suffix = entry.data[CONF_DEVICE_SUFFIX]
    _remove_retired_entities(hass, suffix)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    friendly_name = entry.data[CONF_FRIENDLY_NAME]

    # Write the configured TTS and media player entity IDs to their text
    # entities, so your own automations can use the same speaker.
    _tts = option_or_data(entry, CONF_TTS_ENTITY)
    _mp = option_or_data(entry, CONF_MEDIA_PLAYER_ENTITY)
    _announce_enabled = bool(
        entry.options.get(CONF_ANNOUNCEMENTS, entry.data.get(CONF_ANNOUNCEMENTS, True))
    )

    async def _write_config_text_entities() -> None:
        for _key, _val in [("tts_entity", _tts), ("media_player_entity", _mp)]:
            _eid = make_entity_id("text", suffix, _key)
            if hass.states.get(_eid) is not None:
                try:
                    await hass.services.async_call(
                        "text", "set_value",
                        {"entity_id": _eid, "value": _val},
                        blocking=False,
                    )
                except Exception as err:
                    _LOGGER.debug("Pivot: could not write config text entity %s: %s", _eid, err)

    entry.async_create_background_task(
        hass, _write_config_text_entities(), name="pivot_write_config_texts"
    )

    # One-time seed of initial bank assignments from the config flow.
    # The banks_initial step stores bank_N_entity values in entry.data, but
    # bank assignments live in the text entities — apply them once, then
    # strip the keys so a later restart can never overwrite user changes.
    _seed_keys = [k for k in (f"bank_{i}_entity" for i in range(NUM_BANKS)) if k in entry.data]
    if _seed_keys:
        for _key in _seed_keys:
            _value = entry.data[_key]
            if not _value:
                continue
            _bank_no = int(_key.split("_")[1]) + 1
            _text_eid = make_entity_id("text", suffix, f"bank_{_bank_no}_entity")
            # Only seed EMPTY banks. The text entity is the source of truth
            # for assignments; entries created before seeding existed carry
            # stale bank keys from initial setup, and overwriting a live
            # (restored) assignment with them would revert user changes.
            _current = hass.states.get(_text_eid)
            if _current is not None and _current.state not in ("", "unknown", "unavailable"):
                continue
            try:
                await hass.services.async_call(
                    "text", "set_value",
                    {"entity_id": _text_eid, "value": _value},
                    blocking=True,
                )
            except Exception as err:
                _LOGGER.warning("Pivot: could not seed bank assignment %s=%s: %s", _text_eid, _value, err)
        hass.config_entries.async_update_entry(
            entry, data={k: v for k, v in entry.data.items() if k not in _seed_keys}
        )

    # The Pivot timer, on the Voice PE's own Home Assistant timer list.
    data.timers = PivotTimer(hass, entry, data.sync_contexts, _tts, _mp)
    data.unsubs.extend(data.timers.async_setup())

    data.unsubs.extend(setup_bank_control_listener(
        hass, entry,
        sync_contexts=data.sync_contexts,
        tts_entity=_tts,
        media_player=_mp,
        announce_enabled=_announce_enabled,
        announce_cancels=data.announce_cancels,
        timers=data.timers,
    ))

    unsub_button = setup_button_event_listener(
        hass, entry,
        tts_entity=_tts,
        media_player=_mp,
        announce_enabled=_announce_enabled,
        timers=data.timers,
    )
    if unsub_button:
        data.unsubs.append(unsub_button)

    # Raise a Repairs issue if the entry is linked to a device it cannot hear.
    data.unsubs.extend(setup_link_check(hass, entry, data.sync_contexts))
    # ... or to a device whose firmware this release doesn't work with.
    data.unsubs.extend(setup_firmware_check(hass, entry))
    # ... or whose firmware uses another suffix, or shares this one.
    data.unsubs.extend(setup_identity_check(hass, entry))

    # Set passive banks on startup so firmware cache is correct after HA
    # restarts: stateless ones (scene/script) to zero, stateful ones (switch,
    # open/close-only cover) to their entity's state. An entity not loaded yet
    # is picked up by the assigned-entity watcher when its state appears.
    for _i in range(NUM_BANKS):
        _text_eid = f"text.{suffix}_bank_{_i + 1}_entity"
        _value_eid = f"number.{suffix}_bank_{_i + 1}_value"

        async def _init_passive_bank_value(t_eid=_text_eid, v_eid=_value_eid) -> None:
            text_state = hass.states.get(t_eid)
            if text_state is None or text_state.state in ("", "unknown", "unavailable"):
                return
            bank_entity = text_state.state
            if "." not in bank_entity:
                return
            if bank_value_held_at_zero(bank_entity):
                try:
                    await hass.services.async_call(
                        "number", "set_value",
                        {"entity_id": v_eid, "value": 0},
                        blocking=False,
                    )
                except Exception as err:
                    _LOGGER.debug("Pivot: could not zero passive bank value %s: %s", v_eid, err)
            elif bank_is_passive(hass, bank_entity):
                await sync_value_from_entity(
                    hass, bank_entity.split(".")[0], bank_entity, v_eid, data.sync_contexts
                )

        entry.async_create_background_task(
            hass, _init_passive_bank_value(), name="pivot_init_passive_bank"
        )

    data.unsubs.extend(setup_mirror_listeners(hass, entry))

    # Push settings to the device once HA has started — the ESPHome state
    # subscription alone cannot guarantee delivery across HA restarts.
    data.unsubs.extend(setup_device_sync(hass, entry))

    _LOGGER.info("Pivot: set up '%s' (suffix: %s)", friendly_name, suffix)
    return True


def _remove_retired_entities(hass: HomeAssistant, suffix: str) -> None:
    """Drop registry entries for entities Pivot no longer creates."""
    ent_reg = er.async_get(hass)
    for platform, key in RETIRED_ENTITY_KEYS:
        entity_id = ent_reg.async_get_entity_id(platform, DOMAIN, entity_unique_id(suffix, key))
        if entity_id is not None:
            ent_reg.async_remove(entity_id)


async def async_unload_entry(hass: HomeAssistant, entry: PivotConfigEntry) -> bool:
    """Unload a Pivot config entry."""
    data = entry.runtime_data
    for unsub in data.unsubs:
        unsub()
    data.unsubs.clear()
    for cancel in data.announce_cancels.values():
        cancel()
    data.announce_cancels.clear()

    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: PivotConfigEntry) -> None:
    """Clean up when a Pivot config entry is deleted."""
    ir.async_delete_issue(hass, DOMAIN, link_issue_id(entry))
    ir.async_delete_issue(hass, DOMAIN, legacy_issue_id(entry))
    ir.async_delete_issue(hass, DOMAIN, firmware_issue_id(entry))
    ir.async_delete_issue(hass, DOMAIN, mismatch_issue_id(entry))
    ir.async_delete_issue(hass, DOMAIN, shared_issue_id(entry))
