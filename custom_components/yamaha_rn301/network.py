"""Network settings shared by configuration entities and diagnostics."""

import xml.etree.ElementTree as ET
from datetime import timedelta
from xml.sax.saxutils import escape

from aiohttp import ClientError
from homeassistant.const import CONF_HOST, EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo

from .api import async_post, async_put
from .const import DOMAIN

SCAN_INTERVAL = timedelta(minutes=5)
NETWORK = "System/Misc/Network/"


async def read_setting(hass, host, path):
    """Read one known setting independently of other, optional capabilities."""
    query = "GetParam"
    for tag in reversed(path.split("/")):
        query = f"<{tag}>{query}</{tag}>"
    try:
        status, body = await async_post(hass, host, f'<YAMAHA_AV cmd="GET">{query}</YAMAHA_AV>')
        root = ET.fromstring(body)
        if status == 200 and root.get("RC") == "0":
            return root.find(path)
    except (TimeoutError, ClientError, ET.ParseError):
        pass
    return None


class NetworkSetting:
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry, tag):
        self._host = entry.data[CONF_HOST]
        self._tag = tag
        self._attr_translation_key = tag.lower()
        self._attr_unique_id = f"{entry.entry_id}_{tag.lower()}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    async def async_update(self):
        node = await read_setting(self.hass, self._host, NETWORK + self._tag)
        self._attr_available = node is not None and bool(node.text)
        if self._attr_available:
            self._value = node.text

    async def _set(self, value):
        await async_put(
            self.hass,
            self._host,
            f"<System><Misc><Network><{self._tag}>{escape(value)}</{self._tag}></Network></Misc></System>",
        )
        self._value = value
