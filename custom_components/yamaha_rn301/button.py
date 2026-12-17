"""Remote keys verified on the R-N301, firmware 1.13/0.05."""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import CONF_HOST
from homeassistant.helpers.device_registry import DeviceInfo

from .api import async_put
from .const import DOMAIN

KEYS = {
    "speakers_a": ("7A859A65", "mdi:speaker"),
    "speakers_b": ("7A859B64", "mdi:speaker"),
    "dimmer": ("7A8582FD", "mdi:brightness-6"),
    "display": ("7F01609F", "mdi:card-text-outline"),
    "sleep": ("7A8530CF", "mdi:power-sleep"),
}


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up one stateless button per remote key."""
    async_add_entities(
        RemoteButton(entry, key, code, icon) for key, (code, icon) in KEYS.items()
    )


class RemoteButton(ButtonEntity):
    """Send exactly one key press, since a second press can undo the first."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry, key, code, icon):
        self._host = entry.data[CONF_HOST]
        self._code = code
        self._attr_icon = icon
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    async def async_press(self):
        """Forward a remote key without the media player's startup retries."""
        await async_put(
            self.hass, self._host,
            f"<System><Misc><Remote_Signal><Receive><Code>{self._code}</Code>"
            "</Receive></Remote_Signal></Misc></System>",
        )
