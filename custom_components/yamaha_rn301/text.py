"""Receiver network name."""

from homeassistant.components.text import TextEntity

from .network import SCAN_INTERVAL as SCAN_INTERVAL
from .network import NetworkSetting


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([NetworkName(entry, "Network_Name")], True)


class NetworkName(NetworkSetting, TextEntity):
    _attr_native_min = 1
    _attr_native_max = 15
    _attr_icon = "mdi:rename-box"
    _value = None

    @property
    def native_value(self):
        return self._value

    async def async_set_value(self, value):
        await self._set(value)
