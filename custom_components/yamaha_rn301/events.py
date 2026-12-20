"""Small UPnP RenderingControl subscription for the R-N301 master channel."""

import asyncio
from contextlib import suppress
import logging
import secrets
import socket
import xml.etree.ElementTree as ET

import aiohttp
from aiohttp import web
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)
_TIMEOUT = aiohttp.ClientTimeout(total=5)
_RETRY = 60
_NOTIFY_GRACE = 2
_RESUBSCRIBE_INTERVAL = 30


class VolumeMonitor:
    """Compare polls with the last values actually delivered by the receiver."""

    def __init__(self):
        self._changed = asyncio.Event()
        self._power_on = asyncio.Event()
        self.ready = asyncio.Event()
        self._next_repair = 0
        self.reset()

    def reset(self):
        """Discard the old subscription's baseline, keeping the retry limit."""
        self._changed.clear()
        self._power_on.clear()
        self.ready.clear()
        self._last = {}
        self._missing = set()

    def powered_on(self):
        """Wake the listener, including during initial notification or backoff."""
        self._power_on.set()
        self._changed.set()
        self.ready.set()

    async def wait_for_power_on(self, seconds):
        """Return early if the receiver wakes while the listener is waiting."""
        try:
            async with asyncio.timeout(seconds):
                await self._power_on.wait()
        except TimeoutError:
            return False
        return True

    def notified(self, volume, mute):
        self.ready.set()
        for key, value in (("volume", volume), ("mute", mute)):
            if value is not None:
                self._last[key] = value
                self._missing.discard(key)

    def polled(self, volume, mute):
        for key, value in (("volume", volume), ("mute", mute)):
            if value is None or key not in self._last:
                continue
            if value != self._last[key]:
                self._missing.add(key)
                self._changed.set()
            else:
                self._missing.discard(key)

    async def needs_repair(self, renew_at):
        """Replace the subscription on power-up or a missed change."""
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout_at(renew_at):
                while True:
                    await self._changed.wait()
                    self._changed.clear()
                    delay = max(_NOTIFY_GRACE, self._next_repair - loop.time())
                    if await self.wait_for_power_on(delay):
                        return True
                    if self._missing:
                        self._next_repair = loop.time() + _RESUBSCRIBE_INTERVAL
                        return True
        except TimeoutError:
            return False


def _addresses(host):
    """Resolve the same IPv4 peer for the request, callback filter and route."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.connect((host, 8080))
        return route.getpeername()[0], route.getsockname()[0]


def parse_change(body):
    """Decode the escaped LastChange XML. Missing fields are unchanged."""
    volume = mute = None
    for change in ET.fromstring(body).iterfind("./{*}property/{*}LastChange"):
        if not change.text:
            continue
        event = ET.fromstring(change.text.strip())
        for item in event.iterfind("./{*}InstanceID[@val='0']/*"):
            if item.get("channel") != "Master":
                continue
            key = item.tag.split("}")[-1]
            value = item.get("val", "")
            if key == "Volume" and value.isdecimal() and 0 <= int(value) <= 100:
                volume = int(value) / 100
            elif key == "Mute" and value in ("0", "1"):
                mute = value == "1"
    return volume, mute


async def async_listen(hass, host, on_change, monitor):
    """Retry independently of the media player's normal polling."""
    session = async_get_clientsession(hass)
    while True:
        monitor.reset()
        try:
            peer, local = await hass.async_add_executor_job(_addresses, host)
            await _subscribe(session, peer, local, on_change, monitor)
            _LOGGER.debug("Refreshing RenderingControl subscription at %s", host)
        except (aiohttp.ClientError, OSError, ValueError) as err:
            _LOGGER.debug("Volume events unavailable at %s, continuing to poll: %s", host, err)
            await monitor.wait_for_power_on(_RETRY)


async def _subscribe(session, peer, local, on_change, monitor):
    """Keep one subscription alive and release its socket on reload or failure."""
    url = f"http://{peer}:8080/RenderingControl/evt"
    path = "/" + secrets.token_hex(16)
    sid = None
    pending = None
    last_seq = None

    def apply(seq, values):
        nonlocal last_seq
        # Sequence numbers wrap from 2**32 - 1 to 1. Polling repairs gaps.
        if last_seq is not None and not 0 < (seq - last_seq) % (1 << 32) < (1 << 31):
            return
        last_seq = seq
        if values != (None, None):
            monitor.notified(*values)
            on_change(*values)

    async def notify(request):
        nonlocal pending
        sender = request.headers.get("SID")
        if (request.remote != peer or not sender
                or request.headers.get("NTS") != "upnp:propchange"):
            raise web.HTTPPreconditionFailed
        try:
            seq = int(request.headers.get("SEQ", ""))
            if not 0 <= seq < 1 << 32:
                raise ValueError
            values = parse_change(await request.read())
        except (ValueError, ET.ParseError, LookupError) as err:
            raise web.HTTPBadRequest from err
        if sid is not None and sender != sid:
            raise web.HTTPPreconditionFailed
        if sid is None:
            # The initial notification can arrive before SUBSCRIBE returns.
            pending = (sender, seq, values)
        else:
            apply(seq, values)
        return web.Response()

    app = web.Application(client_max_size=16384)
    app.router.add_route("NOTIFY", path, notify)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
    await runner.setup()
    try:
        await web.TCPSite(runner, local, 0).start()
        port = runner.addresses[0][1]
        headers = {"NT": "upnp:event", "CALLBACK": f"<http://{local}:{port}{path}>"}
        while True:
            headers["TIMEOUT"] = "Second-300"
            async with session.request(
                "SUBSCRIBE", url, headers=headers, timeout=_TIMEOUT, allow_redirects=False
            ) as response:
                if response.status != 200 or not response.headers.get("SID"):
                    raise ValueError(f"SUBSCRIBE failed (HTTP {response.status})")
                sid = response.headers["SID"]
                timeout = response.headers.get("TIMEOUT", "Second-300")
                seconds = int(timeout.lower().removeprefix("second-"))
                if seconds <= 0:
                    raise ValueError("Invalid subscription lifetime")
            if pending and pending[0] == sid:
                apply(*pending[1:])
            pending = None
            headers = {"SID": sid}
            # A firewall or a stale callback can leave a valid but silent SID.
            renew_after = min(seconds, 300) * 0.8
            renew_at = asyncio.get_running_loop().time() + renew_after
            if not monitor.ready.is_set():
                async with asyncio.timeout(min(10, renew_after)):
                    await monitor.ready.wait()
            if await monitor.needs_repair(renew_at):
                return
    finally:
        try:
            if sid:
                with suppress(aiohttp.ClientError, OSError):
                    async with session.request(
                        "UNSUBSCRIBE", url, headers={"SID": sid},
                        timeout=aiohttp.ClientTimeout(total=2), allow_redirects=False,
                    ):
                        pass
        finally:
            await runner.cleanup()
