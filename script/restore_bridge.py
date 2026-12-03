"""pytest plugin: make the 2026.10 harness's restore-state mocks work on 2026.12.

The harness fills RestoreStateData.last_states. Home Assistant 2026.12 reads
last_states_by_entity_id, and once an entity is registered, looks it up by
registry ID, which a listener the mocked cache never starts would have set
up. Copy the states across and fall back to the entity ID.
"""


def pytest_configure(config):
    import homeassistant.helpers.restore_state as rs
    import pytest_homeassistant_custom_component.common as common

    def _bridge(original):
        def wrapper(hass, states):
            original(hass, states)
            data = hass.data[rs.DATA_RESTORE_STATE]
            if not hasattr(data, "last_states_by_entity_id"):
                return
            data.last_states_by_entity_id = dict(data.last_states)
            lookup = data.async_get_stored_state

            def get_stored_state(entity_id, _lookup=lookup, _data=data):
                return _lookup(entity_id) or _data.last_states_by_entity_id.get(entity_id)

            data.async_get_stored_state = get_stored_state
        return wrapper

    for name in ("mock_restore_cache", "mock_restore_cache_with_extra_data"):
        setattr(common, name, _bridge(getattr(common, name)))
