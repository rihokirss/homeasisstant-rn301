"""Recall the last tuned station for a radio band."""

from homeassistant.components.select import SelectEntity

from .radio import RadioControl


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([Band(entry, "band")])


class Band(RadioControl, SelectEntity):
    _attr_options = ["FM", "AM"]

    @property
    def current_option(self):
        return self.radio.band

    async def async_select_option(self, option):
        await self._change("band", option)
