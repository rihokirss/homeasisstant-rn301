"""Snapshot and restore the receiver around one announcement."""

import asyncio
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from homeassistant.components.media_player import MediaPlayerState
from homeassistant.exceptions import HomeAssistantError

from .dlna import Track


@dataclass(frozen=True)
class Status:
    on: bool
    source: str
    volume: int


async def read_status(player):
    data = await player._do_api_get("<Main_Zone><Basic_Status>GetParam</Basic_Status></Main_Zone>")
    try:
        root = ET.fromstring(data)
        power = root.findtext(".//Power")
        source = root.findtext(".//Input_Sel")
        volume = int(root.findtext(".//Volume/Lvl/Val"))
        if power not in ("Standby", "On") or not source or not 0 <= volume <= 100:
            raise ValueError
        return Status(power == "On", player._reverse_mapping.get(source, source), volume)
    except (ET.ParseError, TypeError, ValueError) as err:
        raise HomeAssistantError("Cannot determine receiver state for announcement") from err


@dataclass
class Announcement:
    before: Status
    state: MediaPlayerState
    station: str | None
    track: Track | None
    changed_volume: int | None = None
    selected: bool = False

    @classmethod
    async def capture(cls, player):
        before = await read_status(player)
        state = player.state
        station = player.media_channel
        if before.on and before.source == "Net Radio":
            data = await player._do_api_get(
                "<NET_RADIO><Play_Info>GetParam</Play_Info></NET_RADIO>"
            )
            if data:
                info = ET.fromstring(data)
                station = info.findtext(".//Station")
                state = (
                    MediaPlayerState.PLAYING
                    if info.findtext(".//Playback_Info") == "Play"
                    else MediaPlayerState.IDLE
                )
        track = player._track if before.on and before.source == "Server" else None
        return cls(before, state, station, track)

    async def prepare(self, player):
        if not self.before.on:
            await player._set_power_state(True)
        if self.before.source != "Server" or not self.before.on:
            await player._select_input("Server")
        self.selected = True
        target = player._announcement_volume
        if target and (target != self.before.volume or not self.before.on):
            await player.async_set_volume_level(target / 100)
            self.changed_volume = target

        deadline = time.monotonic() + 6
        while True:
            status = await read_status(player)
            if status.on and status.source == "Server" and (not target or status.volume == target):
                player._source, player._device_source = "Server", "SERVER"
                break
            if time.monotonic() >= deadline or status.source not in ("Server", self.before.source):
                raise HomeAssistantError("Receiver did not reach the requested input and volume")
            await asyncio.sleep(0.2)
        if not self.before.on:
            # The network interface becomes ready before the output relay closes.
            await asyncio.sleep(2)
            status = await read_status(player)
            if not status.on or status.source != "Server":
                raise HomeAssistantError("Receiver changed during startup")

    async def restore(self, player, *, interrupted=False):
        status = await read_status(player)
        if not status.on:
            return
        if self.changed_volume is not None and status.volume == self.changed_volume:
            await player.async_set_volume_level(self.before.volume / 100)
        if interrupted:
            return
        if status.source != "Server":
            if not self.selected and not self.before.on and status.source == self.before.source:
                await player._set_power_state(False)
            return
        if not self.before.on:
            try:
                if self.before.source != "Server":
                    await player._select_input(self.before.source)
            finally:
                await player._set_power_state(False)
        else:
            await player._resume_input(self.before.source, self.track, self.state, self.station)
