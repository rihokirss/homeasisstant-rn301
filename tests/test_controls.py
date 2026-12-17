"""Remote control and Home Assistant countdown tests."""
from datetime import timedelta

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed_exact

from custom_components.yamaha_rn301.const import DOMAIN

from .conftest import ENTITY_ID, setup_entry


def _entity(hass, entry, key):
    platform = "number" if key == "sleep_timer" else "button"
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
    assert registry.async_get(entity_id).device_id == registry.async_get(ENTITY_ID).device_id
    return entity_id


@pytest.mark.parametrize(("key", "code"), [
    ("speakers_a", "7A859A65"), ("speakers_b", "7A859B64"), ("dimmer", "7A8582FD"),
    ("display", "7F01609F"), ("sleep", "7A8530CF"),
])
async def test_key(hass, receiver, config_entry, key, code):
    await setup_entry(hass, config_entry)
    button = _entity(hass, config_entry, key)
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert receiver.puts == [
        f"<System><Misc><Remote_Signal><Receive><Code>{code}</Code>"
        "</Receive></Remote_Signal></Misc></System>"
    ]
    assert hass.states.get(_entity(hass, config_entry, "sleep_timer")).state == "0"


async def test_key_refused_once(hass, receiver, config_entry):
    await setup_entry(hass, config_entry)
    receiver.power = "Standby"
    button = _entity(hass, config_entry, "speakers_b")
    with pytest.raises(HomeAssistantError, match="standby"):
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert len(receiver.puts) == 1


async def _set(hass, timer, minutes):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": timer, "value": minutes}, blocking=True
    )


async def _advance(hass, freezer, seconds):
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed_exact(hass)
    await hass.async_block_till_done()


async def test_countdown(hass, receiver, config_entry, freezer):
    await setup_entry(hass, config_entry)
    timer = _entity(hass, config_entry, "sleep_timer")
    await _set(hass, timer, 2)
    end = dt_util.utcnow() + timedelta(minutes=2)
    assert hass.states.get(timer).attributes["finishes_at"] == end.isoformat()
    await _advance(hass, freezer, 60)
    assert hass.states.get(timer).state == "1"
    assert receiver.puts == []
    await _advance(hass, freezer, 60)
    assert receiver.power == "Standby"
    assert len(receiver.puts) == 1
    assert hass.states.get(timer).state == "0"
    assert "finishes_at" not in hass.states.get(timer).attributes


async def test_replace_cancel(hass, receiver, config_entry, freezer):
    await setup_entry(hass, config_entry)
    timer = _entity(hass, config_entry, "sleep_timer")
    await _set(hass, timer, 1)
    await _set(hass, timer, 3)
    await _advance(hass, freezer, 60)
    assert hass.states.get(timer).state == "2"
    await _set(hass, timer, 0)
    await _advance(hass, freezer, 130)
    assert receiver.puts == []
    assert hass.states.get(timer).state == "0"


async def test_reload_restores_deadline_once(hass, receiver, config_entry, freezer):
    await setup_entry(hass, config_entry)
    timer = _entity(hass, config_entry, "sleep_timer")
    await _set(hass, timer, 1)
    await _advance(hass, freezer, 20)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(timer).state == "1"
    await _advance(hass, freezer, 40)
    assert len(receiver.puts) == 1
    assert receiver.power == "Standby"


async def test_unloaded_timer_does_not_fire_late(hass, receiver, config_entry, freezer):
    await setup_entry(hass, config_entry)
    timer = _entity(hass, config_entry, "sleep_timer")
    await _set(hass, timer, 1)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await _advance(hass, freezer, 90)
    await setup_entry(hass, config_entry)
    assert hass.states.get(timer).state == "0"
    assert receiver.puts == []
