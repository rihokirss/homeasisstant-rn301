"""RenderingControl notifications and polling coexistence."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from xml.sax.saxutils import escape

from aiohttp import web
import pytest
from homeassistant.helpers.entity_component import async_update_entity

from custom_components.yamaha_rn301 import events
from .conftest import ENTITY_ID, setup_entry


def _body(fields):
    inner = ('<Event xmlns="urn:schemas-upnp-org:metadata-1-0/RCS/">'
             f'<InstanceID val="0">{fields}</InstanceID></Event>')
    return ('<e:propertyset xmlns:e="urn:schemas-upnp-org:event-1-0">'
            f'<e:property><LastChange>{escape(inner)}</LastChange></e:property>'
            '</e:propertyset>').encode()


@pytest.mark.parametrize(("fields", "expected"), [
    ('<Volume channel="Master" val="12"/><Mute val="0" channel="Master"/>', (0.12, False)),
    ('<Mute channel="Master" val="1"/>', (None, True)),
    ('<Volume val="0" channel="Master"/>', (0, None)),
    ('<Volume channel="Master" val="100"/>', (1, None)),
    ('<Volume channel="Master" val="101"/><Mute val="3" channel="Master"/>', (None, None)),
    ('<Volume channel="LF" val="10"/><Volume channel="Master" val="bad"/>', (None, None)),
])
def test_decode(fields, expected):
    assert events.parse_change(_body(fields)) == expected


async def test_live_update_and_unload(hass, config_entry, receiver):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def listen(hass, host, on_change, monitor):
        nonlocal send
        send = on_change
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    send = None
    with patch("custom_components.yamaha_rn301.media_player.async_listen", listen):
        await setup_entry(hass, config_entry)
    assert started.is_set()
    send(0.13, None)
    send(None, True)
    attrs = hass.states.get(ENTITY_ID).attributes
    assert attrs["volume_level"] == 0.13
    assert attrs["is_volume_muted"] is True
    assert attrs["source"] == "Server"

    # An event racing an older status response wins for that field only.
    original = receiver._basic_status

    def stale_status():
        send(0.17, None)
        return original()

    receiver._basic_status = stale_status
    await async_update_entity(hass, ENTITY_ID)
    attrs = hass.states.get(ENTITY_ID).attributes
    assert attrs["volume_level"] == 0.17
    assert attrs["is_volume_muted"] is False
    receiver._basic_status = original
    await async_update_entity(hass, ENTITY_ID)
    assert hass.states.get(ENTITY_ID).attributes["volume_level"] == 0.25
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert stopped.is_set()


async def test_subscription(monkeypatch):
    """Emulate early NOTIFY, incremental updates, failed renewal and cleanup."""
    peer = "192.0.2.1"
    changed = Mock()
    runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock(), addresses=[("192.0.2.2", 1234)])
    handlers = []

    def make_runner(app, **kwargs):
        handlers.extend(route.handler for route in app.router.routes())
        return runner

    monkeypatch.setattr(web, "AppRunner", make_runner)
    monkeypatch.setattr(web, "TCPSite", Mock(return_value=SimpleNamespace(start=AsyncMock())))
    monitor = events.VolumeMonitor()
    monitor.needs_repair = AsyncMock(return_value=False)

    async def notify(seq, sid="uuid:1", remote=peer, body=None):
        headers = {"NTS": "upnp:propchange", "SEQ": str(seq), "SID": sid}
        request = SimpleNamespace(remote=remote, headers=headers, read=AsyncMock(
            return_value=body or _body('<Mute channel="Master" val="1"/>')))
        return await handlers[0](request)

    methods = []

    @asynccontextmanager
    async def request(method, url, headers, **kwargs):
        methods.append(method)
        assert url == "http://192.0.2.1:8080/RenderingControl/evt"
        response = SimpleNamespace(status=200, headers={"SID": "uuid:1", "TIMEOUT": "Second-60"})
        if "CALLBACK" in headers:
            assert headers["CALLBACK"].startswith("<http://192.0.2.2:1234/")
            assert (await notify(0)).status == 200
            changed.assert_not_called()
        elif method == "SUBSCRIBE":
            assert headers["SID"] == "uuid:1"
            changed.assert_called_once_with(None, True)
            await notify(2, body=_body('<Volume channel="Master" val="44"/>'))
            await notify(2)
            await notify(1)
            assert changed.call_count == 2
            changed.assert_called_with(0.44, None)
            for args in ({"sid": "uuid:2"}, {"remote": "192.0.2.3"}):
                with pytest.raises(web.HTTPPreconditionFailed):
                    await notify(3, **args)
            with pytest.raises(web.HTTPBadRequest):
                await notify(3, body=b"bad XML")
            response.status = 412
        else:
            assert headers == {"SID": "uuid:1"}
        yield response

    with pytest.raises(ValueError, match="412"):
        await events._subscribe(SimpleNamespace(request=request), peer, "192.0.2.2", changed, monitor)
    assert methods == ["SUBSCRIBE", "SUBSCRIBE", "UNSUBSCRIBE"]
    assert monitor.needs_repair.await_args.args[0] - asyncio.get_running_loop().time() == pytest.approx(48, abs=1)
    runner.cleanup.assert_awaited_once()


async def test_retry_after_receiver_outage(hass, monkeypatch):
    """Retry a failed subscription without waiting for the next receiver poll."""
    retry = asyncio.Event()
    calls = []

    async def subscribe(session, peer, local, on_change, monitor):
        calls.append(peer)
        if len(calls) == 1:
            raise ConnectionRefusedError
        retry.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(events, "_addresses", lambda host: (host, "192.0.2.2"))
    monkeypatch.setattr(events, "_subscribe", subscribe)
    monkeypatch.setattr(events, "_RETRY", 0)
    task = hass.async_create_background_task(
        events.async_listen(hass, "192.0.2.1", Mock(), events.VolumeMonitor()), "test event retry"
    )
    try:
        await asyncio.wait_for(retry.wait(), 2)
        assert calls == ["192.0.2.1", "192.0.2.1"]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("polled", [(0.23, False), (0.25, True)])
async def test_poll_replaces_silent_subscription(hass, receiver, config_entry, monkeypatch, polled):
    """The first mismatching poll should trigger one fresh subscription."""
    ready = asyncio.Event()
    restarted = asyncio.Event()
    active = 0

    async def subscribe(session, peer, local, on_change, monitor):
        nonlocal active
        assert active == 0
        active += 1
        try:
            if ready.is_set():
                restarted.set()
                await asyncio.Event().wait()
            monitor.notified(0.25, False)
            ready.set()
            assert await monitor.needs_repair(hass.loop.time() + 240)
        finally:
            active -= 1

    monkeypatch.setattr(events, "_addresses", lambda host: (host, "192.0.2.2"))
    monkeypatch.setattr(events, "_subscribe", subscribe)
    monkeypatch.setattr(events, "_NOTIFY_GRACE", 0)
    await setup_entry(hass, config_entry)
    await asyncio.wait_for(ready.wait(), 2)
    receiver.volume = round(polled[0] * 100)
    receiver.mute = "On" if polled[1] else "Off"
    await async_update_entity(hass, ENTITY_ID)
    await asyncio.wait_for(restarted.wait(), 2)
    attrs = hass.states.get(ENTITY_ID).attributes
    assert (attrs["volume_level"], attrs["is_volume_muted"]) == polled
    assert receiver.puts == []


async def test_late_event_and_rate_limit(monkeypatch):
    monitor = events.VolumeMonitor()
    monkeypatch.setattr(events, "_NOTIFY_GRACE", 0)
    now = asyncio.get_running_loop().time
    monitor.notified(0.25, False)
    monitor.polled(0.26, False)
    monitor.notified(0.26, None)
    assert not await monitor.needs_repair(now() + 0.02)
    monitor.polled(0.26, True)
    monitor.notified(0.27, None)  # Volume does not account for missing mute.
    assert await monitor.needs_repair(now() + 1)
    monitor.reset()
    monitor.notified(0.27, True)
    monitor.polled(0.30, True)
    assert not await monitor.needs_repair(now() + 0.02)


@pytest.mark.parametrize("source", ["remote", "home_assistant", "retry"])
async def test_power_on_resubscribes_once(hass, receiver, config_entry, monkeypatch, source):
    """Refresh on a confirmed wake, including during the offline retry delay."""
    calls = 0
    ready = asyncio.Event()
    restarted = asyncio.Event()

    async def subscribe(session, peer, local, on_change, monitor):
        nonlocal calls
        calls += 1
        if calls == 1:
            ready.set()
            if source == "retry":
                raise ConnectionRefusedError
        else:
            restarted.set()
        monitor.notified(0.25, False)
        assert await monitor.needs_repair(hass.loop.time() + 240)

    monkeypatch.setattr(events, "_addresses", lambda host: (host, "192.0.2.2"))
    monkeypatch.setattr(events, "_subscribe", subscribe)
    await setup_entry(hass, config_entry)
    await asyncio.wait_for(ready.wait(), 2)
    await async_update_entity(hass, ENTITY_ID)
    receiver.power = "Standby"
    await async_update_entity(hass, ENTITY_ID)
    assert calls == 1
    if source == "home_assistant":
        await hass.services.async_call(
            "media_player", "turn_on", {"entity_id": ENTITY_ID}, blocking=True
        )
    else:
        receiver.power = "On"
        await async_update_entity(hass, ENTITY_ID)
    await asyncio.wait_for(restarted.wait(), 2)
    await async_update_entity(hass, ENTITY_ID)
    await hass.async_block_till_done()
    assert calls == 2


async def test_wake_interrupts_missing_event_delay():
    monitor = events.VolumeMonitor()
    monitor.notified(0.2, False)
    monitor.polled(0.25, False)
    task = asyncio.create_task(monitor.needs_repair(asyncio.get_running_loop().time() + 240))
    await asyncio.sleep(0)
    monitor.powered_on()
    assert await asyncio.wait_for(task, 1)
    monitor.reset()
    assert not monitor.ready.is_set()
    assert not await monitor.wait_for_power_on(0.01)
