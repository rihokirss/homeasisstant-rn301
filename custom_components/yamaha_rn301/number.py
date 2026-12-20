"""Absolute FM and AM frequency controls with regional steps."""

from homeassistant.components.number import NumberEntity, NumberMode

from .radio import RadioControl


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities(Frequency(entry, band) for band in ("FM", "AM"))


class Frequency(RadioControl, NumberEntity):
    _attr_mode = NumberMode.BOX

    def __init__(self, entry, band):
        self.band = band
        super().__init__(entry, f"{band.lower()}_frequency")
        self._attr_native_unit_of_measurement = "MHz" if band == "FM" else "kHz"

    @property
    def available(self):
        return super().available and self.band in self.radio.ranges

    @property
    def native_min_value(self):
        return self.radio.ranges.get(self.band, (0, 100, 1))[0]

    @property
    def native_max_value(self):
        return self.radio.ranges.get(self.band, (0, 100, 1))[1]

    @property
    def native_step(self):
        return self.radio.ranges.get(self.band, (0, 100, 1))[2]

    @property
    def native_value(self):
        return self.radio.values.get(self.band)

    async def async_set_native_value(self, value):
        await self._change(self.band.lower(), str(value))
