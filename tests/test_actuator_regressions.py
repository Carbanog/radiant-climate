from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest

pytest.importorskip("homeassistant")

from homeassistant.util import dt as dt_util
from test_homeassistant import (
    DOMAIN,
    add_zone,
    global_entity,
    service,
    settle,
)
from test_homeassistant import (
    house as base_house,
)

house = base_house


async def test_window_close_does_not_reopen_supply_with_other_close_pending(house):
    entry_a, climate_a = await add_zone(house, "a")
    entry_b, climate_b = await add_zone(house, "b")
    manager = house.data[DOMAIN]
    zone_a = manager.zones[entry_a.entry_id]
    zone_b = manager.zones[entry_b.entry_id]
    window = "binary_sensor.audit_window"
    house.states.async_set(window, "off")
    zone_a.config.update(window=window, window_open_delay=0, window_close_delay=0)
    zone_a.window_enabled = True
    for climate in (climate_a, climate_b):
        await service(house, "climate", "set_hvac_mode", climate, hvac_mode="heat")
    await service(house, "switch", "turn_on", global_entity(house))
    a, b, general = (f"switch.fixture_{key}" for key in ("a", "b", "general"))
    assert all(house.states.get(entity).state == "on" for entity in (a, b, general))
    zone_b.settings = replace(zone_b.settings, minimum_off=180)
    original = house.services.async_call
    commands = []
    late_b = False

    async def delayed(domain, service, service_data=None, **kw):
        nonlocal late_b
        action, data = service, service_data
        entity = (data or {}).get("entity_id")
        if domain != "switch":
            return await original(domain, action, data, **kw)
        commands.append((entity, action))
        if (entity, action) == (a, "turn_off"):
            return
        if (entity, action) == (b, "turn_off") and not late_b:
            late_b = True
            return
        if entity == general:
            if action == "turn_off" and house.states.get(a).state == "on":
                await original("switch", "turn_off", {"entity_id": a}, **kw)
        return await original(domain, action, data, **kw)

    with patch.object(type(house.services), "async_call", side_effect=delayed):
        house.states.async_set(window, "on")
        await settle(house)
    general_commands = [action for entity, action in commands if entity == general]
    assert general_commands == ["turn_off"]
    assert late_b
    await service(house, "switch", "turn_off", b)
    assert house.states.get(general).state == "off"
    assert zone_b.decision.reason == "minimum_cycle"


async def test_already_off_without_new_reports_stays_blocked(house, monkeypatch):
    manager = house.data[DOMAIN]
    entity = "switch.fixture_general"
    await manager.async_enable(True)
    clock = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)
    original = house.services.async_call

    async def silent_off(domain, action, data=None, **kw):
        if (domain, action, (data or {}).get("entity_id")) == ("switch", "turn_off", entity):
            return
        return await original(domain, action, data, **kw)

    with (
        patch.object(manager, "_request_update"),
        patch.object(type(house.services), "async_call", side_effect=silent_off),
    ):
        manager._record_fault(entity, "repeated_disagreement", False)
        start = clock
        for second in range(0, 7201, 15):
            clock = start + timedelta(seconds=second)
            await manager.async_reconcile()
        assert manager.enabled and entity in manager.actuator_faults
        assert house.states.get(entity).state == "off"
        assert not manager.actuator_incidents[entity]["close_verified"]


async def test_cached_off_does_not_acknowledge_compensating_close(house):
    from custom_components.radiant_climate.runtime import PendingCommand

    manager = house.data[DOMAIN]
    entity = "switch.fixture_general"
    with patch.object(manager, "_request_update"):
        assert house.states.get(entity).state == "off"
        manager._last_command[entity] = PendingCommand.from_state(
            True, dt_util.utcnow(), house.states.get(entity)
        )
        with patch.object(type(house.services), "async_call") as call:
            assert not await manager._command(entity, False)
            assert not await manager._command(entity, False)
            assert not await manager._command(entity, True)
            call.assert_awaited_once()
            assert call.call_args.args[:2] == ("switch", "turn_off")
        # HA updates last_reported on the existing State object for this report.
        state = house.states.get(entity)
        house.states.async_set(
            entity,
            "off",
            state.attributes,
            timestamp=(state.last_reported + timedelta(seconds=1)).timestamp(),
        )
        assert house.states.get(entity) is state
        assert await manager._command(entity, False)


@pytest.mark.parametrize("enabled", [False, True])
async def test_reload_keeps_enabled_intent(house, enabled):
    manager = house.data[DOMAIN]
    hub_id = manager.hub
    await manager.async_enable(enabled)
    assert await house.config_entries.async_reload(hub_id)
    await settle(house)
    assert house.data[DOMAIN].enabled is enabled


async def test_opposite_deviations_do_not_share_one_counter(house):
    manager = house.data[DOMAIN]
    entity = "switch.fixture_general"
    with patch.object(manager, "_request_update"):
        assert await manager._command(entity, False)
        house.states.async_set(entity, "on")
        await house.async_block_till_done()
        assert entity not in manager.actuator_faults
        assert await manager._command(entity, True)
        house.states.async_set(entity, "off")
        await house.async_block_till_done()
        assert entity not in manager.actuator_faults


async def test_fresh_off_transition_recovers_without_another_report(house, monkeypatch):
    from custom_components.radiant_climate.runtime import RECOVERY_STABLE

    await add_zone(house)
    manager = house.data[DOMAIN]
    entity = "switch.fixture_a"
    await manager.async_enable(True)
    clock = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)
    with patch.object(manager, "_request_update"):
        house.states.async_set(entity, "on", timestamp=clock.timestamp())
        await house.async_block_till_done()
        manager._record_fault(entity, "repeated_disagreement", False)
        clock += timedelta(seconds=1)
        house.states.async_set(entity, "off", timestamp=clock.timestamp())
        await house.async_block_till_done()
        assert manager.actuator_incidents[entity]["close_verified"]
        await manager.async_reconcile()
        assert entity in manager.actuator_faults
        clock += timedelta(seconds=RECOVERY_STABLE)
        await manager.async_reconcile()
        assert manager.enabled and entity not in manager.actuator_faults


async def test_supply_waits_for_configured_close_before_reopening(house, monkeypatch):
    _, climate = await add_zone(house)
    manager = house.data[DOMAIN]
    general = "switch.fixture_general"
    manager.entries[manager.hub]["general_closing"] = 120
    await service(house, "climate", "set_hvac_mode", climate, hvac_mode="heat")
    await manager.async_enable(True)
    await settle(house)
    assert house.states.get(general).state == "on"
    await manager.async_enable(False)
    await settle(house)
    assert house.states.get(general).state == "off"
    await manager.async_enable(True)
    await settle(house)
    assert house.states.get(general).state == "off"
    clock = dt_util.utcnow() + timedelta(seconds=121)
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock)
    await settle(house)
    assert house.states.get(general).state == "on"
