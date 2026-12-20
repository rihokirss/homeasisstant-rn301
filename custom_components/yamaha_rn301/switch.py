"""Allow the receiver to listen for network commands in standby."""

from homeassistant.components.switch import SwitchEntity

from .network import SCAN_INTERVAL as SCAN_INTERVAL
from .network import NetworkSetting


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([NetworkStandby(entry, "Network_Standby")], True)


class NetworkStandby(NetworkSetting, SwitchEntity):
    _attr_icon = "mdi:power-sleep"
    _value = None

    @property
    def is_on(self):
        return self._value == "On"

    async def async_turn_on(self, **kwargs):
        await self._set("On")

    async def async_turn_off(self, **kwargs):
        await self._set("Off")
