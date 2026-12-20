"""Report only non-identifying receiver settings."""

from homeassistant.const import CONF_HOST

from .api import async_get_system_info
from .network import NETWORK, read_setting


async def async_get_config_entry_diagnostics(hass, entry):
    host = entry.data[CONF_HOST]
    _, version = await async_get_system_info(hass, host)
    result = {"firmware": version}
    radio = entry.runtime_data
    if radio.player:
        result["volume_events_ready"] = radio.player.event_stream_ready
        result["tuner_ranges"] = radio.ranges
    for key, path, child in (
        ("network_standby", NETWORK + "Network_Standby", "."),
        ("mac_filter", NETWORK + "MAC_Address_Filter", "Mode"),
        ("update_status", "System/Misc/Update/Yamaha_Network_Site/Status", "."),
    ):
        node = await read_setting(hass, host, path)
        result[key] = node.findtext(child) if node is not None else None
    return result
