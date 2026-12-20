"""Coordinate AVTransport and Yamaha input changes without mixing their states."""

import asyncio
import logging
import time
import xml.etree.ElementTree as ET
from contextlib import AsyncExitStack, suppress

from homeassistant.components.media_player import MediaPlayerState
from homeassistant.exceptions import HomeAssistantError

from .announcement import Announcement
from .const import DEFAULT_ANNOUNCEMENT_VOLUME
from .dlna import resolve_track, transport
from .speech import speech_track

_LOGGER = logging.getLogger(__name__)


class Renderer:
    """Only take ownership of streams started by this player."""

    _track = None
    _announcement = None
    _announcement_volume = DEFAULT_ANNOUNCEMENT_VOLUME

    async def _transport(self, action, **params):
        return await transport(self.hass, self._host, action, **params)

    async def _release_renderer(self, stop=False):
        task, self._announcement = self._announcement, None
        if task and task is not asyncio.current_task():
            if stop and self._track:
                with suppress(HomeAssistantError):
                    await self._transport("Stop")
                stop = False
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        if self._track:
            self._track = None
            self._media_meta = {}
            if stop:
                with suppress(HomeAssistantError):
                    await self._transport("Stop")

    async def _push(self, track):
        await self._transport(
            "SetAVTransportURI", CurrentURI=track.url, CurrentURIMetaData=track.metadata()
        )
        await self._transport("Play", Speed="1")
        self._last_song = None
        self._track = track
        self._media_play_position = self._media_play_position_updated = None
        self._media_meta = {"song": track.title, "artist": track.artist, "album": track.album}
        self._set_playback_info("Play")

    async def _play_url(self, kind, url, announce=False, extra=None, **kwargs):
        async with self._push_lock, AsyncExitStack() as stack:
            if self._announcement and announce:
                raise HomeAssistantError("An announcement is already playing")
            if announce and url.startswith("media-source://tts/"):
                track = await stack.enter_async_context(speech_track(self.hass, self._host, url))
            else:
                track = await resolve_track(self.hass, self.entity_id, kind, url, extra or {})
            if announce:
                await self._start_announcement(track, stack)
                return
            if self._pwstate in (None, MediaPlayerState.OFF):
                raise HomeAssistantError("Turn on the receiver before playback")
            previous = (self._source, self._track, self._pwstate, self.media_channel)
            await self._release_renderer(stop=True)
            await self._cancel_list_task()
            if self._source != "Server":
                await self.async_select_source("Server")
            try:
                await self._push(track)
            except HomeAssistantError:
                with suppress(HomeAssistantError):
                    await self._restore_input(*previous)
                raise

    async def _start_announcement(self, track, stack):
        previous = await Announcement.capture(self)
        await self._release_renderer(stop=True)
        await self._cancel_list_task()
        try:
            await previous.prepare(self)
            await self._push(track)
        except (Exception, asyncio.CancelledError):
            with suppress(HomeAssistantError):
                await previous.restore(self)
            raise
        self._announcement = self.hass.async_create_background_task(
            self._wait_for_end(track, previous, stack.pop_all()), "Yamaha announcement"
        )

    async def _restore_input(self, source, track, state, station):
        """Check the physical input before restoring. Never undo a remote change."""
        data = await self._do_api_get(
            "<Main_Zone><Basic_Status>GetParam</Basic_Status></Main_Zone>"
        )
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            return
        if (
            root.findtext(".//Power") != "On"
            or root.findtext(".//Input_Sel") != "SERVER"
            or self._source != "Server"
        ):
            return
        await self._resume_input(source, track, state, station)

    async def _resume_input(self, source, track, state, station):
        if track and state == MediaPlayerState.PLAYING:
            await self._push(track)
        elif source and source != "Server":
            await self._select_input(source)
            if source == "Net Radio" and state == MediaPlayerState.PLAYING:
                await self._media_play_control("Play")
                info = await self._do_api_get(
                    "<NET_RADIO><Play_Info>GetParam</Play_Info></NET_RADIO>"
                )
                if station and "<Playback_Info>Stop<" in info:
                    await self._resume_station(station)

    async def _wait_for_end(self, track, previous, stack):
        """Keep speech available until playback finishes, even between polls."""
        interrupted = False
        try:
            async with stack:
                try:
                    deadline = time.monotonic() + 300
                    failures = 0
                    while self._track is track and time.monotonic() < deadline:
                        await asyncio.sleep(0.5)
                        try:
                            state = await self._transport("GetTransportInfo")
                        except HomeAssistantError:
                            failures += 1
                            if failures >= 3:
                                raise
                            continue
                        failures = 0
                        if state in ("STOPPED", "NO_MEDIA_PRESENT"):
                            break
                    else:
                        await self._transport("Stop")
                except asyncio.CancelledError:
                    interrupted = True
                    raise
                finally:
                    if not interrupted and self._track is track:
                        self._track = None
                        self._media_meta = {}
                    await previous.restore(self, interrupted=interrupted)
        except HomeAssistantError as err:
            _LOGGER.warning("Cannot finish Yamaha announcement: %s", err)
        finally:
            if self._announcement is asyncio.current_task():
                self._announcement = None
                self.async_schedule_update_ha_state(True)

    async def _poll_renderer(self):
        track = self._track
        state = await self._transport("GetTransportInfo")
        if self._track is not track:
            return
        if state in ("STOPPED", "NO_MEDIA_PRESENT") and not self._announcement:
            await self._release_renderer()
            self._nullify_media_fields()
        else:
            self._set_playback_info("Pause" if state == "PAUSED_PLAYBACK" else "Play")
