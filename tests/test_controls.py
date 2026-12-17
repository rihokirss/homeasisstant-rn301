"""Remote control tests."""

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.yamaha_rn301.const import DOMAIN

from .conftest import ENTITY_ID, setup_entry


def _entity(hass, entry, key):
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_{key}")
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


async def test_key_refused_once(hass, receiver, config_entry):
    await setup_entry(hass, config_entry)
    receiver.power = "Standby"
    button = _entity(hass, config_entry, "speakers_b")
    with pytest.raises(HomeAssistantError, match="standby"):
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    assert len(receiver.puts) == 1


async def test_beta_timer_removed(hass, receiver, config_entry):
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "number", DOMAIN, f"{config_entry.entry_id}_sleep_timer",
        config_entry=config_entry, suggested_object_id="renamed_countdown",
    )
    await setup_entry(hass, config_entry)
    assert registry.async_get(old.entity_id) is None
    assert hass.states.get(_entity(hass, config_entry, "sleep")) is not None
    assert not receiver.puts
