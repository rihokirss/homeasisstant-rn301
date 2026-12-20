"""Share tuner readings from the player with HA controls without extra polling."""

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN


class RadioState:
    def __init__(self):
        self.player = None
        self.listeners = set()
        self.ranges = {}
        self.values = {}
        self.band = None
        self.online = False

    @callback
    def update(self, online, tuning=None):
        self.online = online
        if tuning is not None:
            self.band = tuning.findtext("Band")
            for band in self.ranges:
                node = tuning.find(f"Freq/{band}")
                if node is None and self.band == band:
                    node = tuning.find("Freq/Current")
                if node is not None:
                    self.values[band] = int(node.findtext("Val")) / 10 ** int(node.findtext("Exp"))
        for notify in tuple(self.listeners):
            notify()


class RadioControl(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:radio"

    def __init__(self, entry, key):
        self.radio = entry.runtime_data
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    @property
    def available(self):
        return self.radio.online

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.radio.listeners.add(self.async_write_ha_state)
        self.async_on_remove(lambda: self.radio.listeners.discard(self.async_write_ha_state))

    async def _change(self, kind, value):
        player = self.radio.player
        await player._tune(kind, value)
        await player.async_update_ha_state(True)
