import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET

import aiohttp
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DEFAULT_TIMEOUT

BASE_URL = 'http://{0}/YamahaRemoteControl/ctrl'
# The receiver refuses commands with RC="4" in standby and for about half a
# second after turning on: commands refused within this many seconds of
# turning it on are sent again
POWER_ON_DELAY = 3
# Why the receiver refuses a command, by its RC code
RC_ERRORS = {
    '3': "The receiver does not accept this value",
    '4': "The receiver is in standby",
}
_LOGGER = logging.getLogger(__name__)


async def _async_fetch_system_config_root(hass, host):
    """Single POST to <System><Config>GetParam</Config></System>; returns parsed Element or None.

    This is the only HTTP request made; callers can extract both serial and
    firmware version from the same response to avoid duplicate requests.
    """
    try:
        url = BASE_URL.format(host)
        data = '<?xml version="1.0" encoding="utf-8"?><YAMAHA_AV cmd="GET"><System><Config>GetParam</Config></System></YAMAHA_AV>'

        session = async_get_clientsession(hass)
        timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT)

        async with session.post(url, data=data, timeout=timeout) as response:
            if response.status != 200:
                return None
            text = await response.text()
        return ET.fromstring(text)
    except Exception:
        _LOGGER.debug("Could not read System config from %s", host, exc_info=True)
        return None


async def async_get_serial(hass, host):
    """Return the receiver's System_ID (serial number), or None if it cannot be reached.

    The System_ID is also the UPnP serial number the receiver announces over
    SSDP. An empty string means the receiver answered without one.
    """
    serial, _version = await async_get_system_info(hass, host)
    return serial


async def async_get_system_info(hass, host):
    """Return (serial, firmware_version) from a single GET request.

    Use this when both values are needed to avoid duplicate requests.
    Returns (None, None) when the receiver cannot be reached.
    """
    root = await _async_fetch_system_config_root(hass, host)
    if root is None:
        return None, None
    serial = root.findtext("System/Config/System_ID") or ""
    version = root.findtext("System/Config/Version") or None
    return serial, version


async def async_post(hass, host, data):
    """Send one XML request without following redirects or replaying a key."""
    session = async_get_clientsession(hass)
    timeout = aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT)
    data = '<?xml version="1.0" encoding="utf-8"?>' + data
    async with session.post(
        BASE_URL.format(host), data=data, timeout=timeout, allow_redirects=False
    ) as req:
        return req.status, await req.text()


async def async_put(hass, host, data, *, turned_on_at=None) -> str:
    """Send a command, raising HomeAssistantError if the receiver rejects the request."""
    data = '<YAMAHA_AV cmd="PUT">' + data + '</YAMAHA_AV>'
    while True:
        try:
            status, text = await async_post(hass, host, data)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise HomeAssistantError(f"Cannot reach the receiver at {host}") from e
        # The receiver answers HTTP 200 with RC="0" when it takes a command,
        # also one it then ignores, such as a selection while a list loads
        rc = re.search(r'\bRC="(\d+)"', text)
        code = rc.group(1) if rc else None
        if status == 200 and code == '0':
            return text
        if (code == '4' and turned_on_at is not None
                and time.monotonic() < turned_on_at + POWER_ON_DELAY):
            await asyncio.sleep(0.2)
            continue
        _LOGGER.debug("Receiver refused %s: HTTP %d, RC %s", data, status, code)
        if status != 200:
            # HTTP 400: the input has no such command, e.g. shuffle for Spotify
            raise HomeAssistantError("The receiver does not support this command")
        raise HomeAssistantError(RC_ERRORS.get(code, f"The receiver refused the command (RC {code})"))
