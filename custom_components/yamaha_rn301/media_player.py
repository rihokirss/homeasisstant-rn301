import asyncio
import logging
import time
import xml.etree.ElementTree as ET
from contextlib import suppress
from datetime import datetime
from typing import Optional
from xml.sax.saxutils import escape

import aiohttp
import homeassistant.helpers.config_validation as cv
import homeassistant.util.dt as dt_util
import voluptuous as vol
from homeassistant.components.media_player import (
    PLATFORM_SCHEMA,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    RepeatMode,
)
from homeassistant.components.media_player.const import MediaType
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store

from .api import async_get_system_info, async_post, async_put
from .browser import LIST_SOURCES, LIST_STORAGE_MAX_AGE, MediaBrowser
from .const import DEFAULT_NAME, DOMAIN, CONF_ANNOUNCEMENT_VOLUME, DEFAULT_ANNOUNCEMENT_VOLUME
from .events import VolumeMonitor, async_listen
from .playback import Renderer
from .tuner import Tuner, frequency_text

# Consecutive failed polls before the entity is reported unavailable; the
# receiver occasionally misses a poll in standby
MAX_FAILED_UPDATES = 3
# The receiver may still report the old state for about 0.1 seconds after
# taking Play, Pause or Stop: seconds to wait for it to report the new state
PLAYBACK_WAIT = 1
_BASE_FEATURES = (
    MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.TURN_ON
    | MediaPlayerEntityFeature.TURN_OFF
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
)
_TRANSPORT = (
    MediaPlayerEntityFeature.PLAY | MediaPlayerEntityFeature.PAUSE | MediaPlayerEntityFeature.STOP
)
_SKIP = MediaPlayerEntityFeature.NEXT_TRACK | MediaPlayerEntityFeature.PREVIOUS_TRACK


PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {vol.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string, vol.Required(CONF_HOST): cv.string}
)
SOURCE_MAPPING = {
    "AirPlay": "AirPlay",
    "Optical": "OPTICAL",
    "Coaxial": "COAXIAL",
    "CD": "CD",
    "Spotify": "Spotify",
    "Line 1": "LINE1",
    "Line 2": "LINE2",
    "Line 3": "LINE3",
    "Net Radio": "NET RADIO",
    "Server": "SERVER",
    "Tuner": "TUNER",
}


def _fix_encoding(text):
    """Undo UTF-8 text read as Latin-1, e.g. "PÃ¤ev" for "Päev".

    The receiver does this to the song titles NET RADIO stations send. Text
    that is not such a mix-up, such as a correct "ä", is returned as is.
    """
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


REPEAT_MAPPING = {
    RepeatMode.OFF: "Off",
    RepeatMode.ONE: "One",
    RepeatMode.ALL: "All",
}

_LOGGER = logging.getLogger(__name__)


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    """Set up the media player platform from YAML."""
    async_add_entities(
        [YamahaRn301MP(config.get(CONF_NAME), config.get(CONF_HOST), serial=None, version=None)],
        True,
    )


async def async_setup_entry(hass, entry, async_add_entities):
    """Set up the media player platform from a config entry."""
    host = entry.data[CONF_HOST]
    name = entry.data.get(CONF_NAME, DEFAULT_NAME)
    serial, version = await async_get_system_info(hass, host)
    player = YamahaRn301MP(name, host, entry.entry_id, serial, version)
    player._announcement_volume = entry.options.get(CONF_ANNOUNCEMENT_VOLUME, DEFAULT_ANNOUNCEMENT_VOLUME)
    player._radio = entry.runtime_data
    player._radio.player = player
    async_add_entities([player], True)


class YamahaRn301MP(MediaBrowser, Renderer, Tuner, MediaPlayerEntity):
    _radio = None
    _attr_device_class = MediaPlayerDeviceClass.RECEIVER
    _attr_has_entity_name = True
    _attr_name = None
    # Two steps on the receiver's 0-100 volume scale
    _attr_volume_step = 0.02

    def __init__(self, name, host, unique_id=None, serial=None, version=None):
        self._host = host
        self._push_lock = asyncio.Lock()
        # Config entries pass the entry ID so the entity survives a host change;
        # YAML setups have no entry and keep the host-based ID.
        self._unique_id = unique_id or f"yamaha_rn301_{host.replace('.', '_')}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._unique_id)},
            manufacturer="Yamaha",
            model="R-N301",
            name=name,
            serial_number=serial or None,
            sw_version=version,
            configuration_url=f"http://{host}/",
        )
        self._pwstate = None
        self._volume_monitor = VolumeMonitor()
        self._event_task = None
        self._volume_revision = self._mute_revision = 0
        self._volume = 0
        self._muted = False
        self._source = None
        self._device_source = None
        self._source_list = list(SOURCE_MAPPING.keys())
        self._reverse_mapping = {val: key for key, val in SOURCE_MAPPING.items()}

        self._media_meta = {}
        self._media_playing = False
        self._media_play_position = None
        self._media_play_position_updated = None
        self._media_play_shuffle = None
        self._media_play_repeat = None
        self._current_preset = None
        self._failed_updates = 0
        # time.monotonic() when the receiver was last turned on, and when an
        # input was last selected
        self._turned_on_at = None
        self._selected_at = None
        # The Server track playing last, and the folders tracks were played
        # from in Home Assistant per list source tag, to select it again after Stop
        self._last_song = None
        self._last_station = None
        self._played_from = {}
        # (menu path, menu name) of the list the receiver shows, per list source tag
        self._list_paths = {}
        # Lists read for browsing: "tag|path" -> {'time': ..., 'listing': ...}
        self._list_cache = {}
        self._list_store = None
        # The receiver has one menu position per input: one list operation at a time
        self._list_lock = asyncio.Lock()
        # (cache key, task) of the list being read in the background
        self._list_task = None

    async def async_will_remove_from_hass(self) -> None:
        if self._radio:
            self._radio.update(False)
        await self._release_renderer()
        if self._event_task:
            self._event_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._event_task
        await self._cancel_list_task()
        if self._list_store is not None:
            await self._list_store.async_save(self._list_cache)

    async def async_added_to_hass(self) -> None:
        """Load the browsing lists kept from before, and move an area set on the entity to its device.

        Before 1.5.0 there was no device, so an area could only be set on the
        entity. The entity now represents the device (it has no name of its
        own), and Home Assistant reports an area on such an entity as an issue.
        """
        await super().async_added_to_hass()
        self._list_store = Store(self.hass, 1, f"{DOMAIN}.{self._unique_id}.lists")
        stored = await self._list_store.async_load() or {}
        self._list_cache = {
            key: entry
            for key, entry in stored.items()
            if time.time() - entry["time"] < LIST_STORAGE_MAX_AGE
        }

        self._event_task = self.hass.async_create_background_task(
            async_listen(self.hass, self._host, self._volume_changed, self._volume_monitor),
            f"{DOMAIN} volume events {self.entity_id}",
        )

        entity_registry = er.async_get(self.hass)
        entry = entity_registry.async_get(self.entity_id)
        if entry is None or entry.area_id is None or entry.device_id is None:
            return
        device_registry = dr.async_get(self.hass)
        device = device_registry.async_get(entry.device_id)
        # Leave it to the user when the device is already in another area
        if device is None or device.area_id not in (None, entry.area_id):
            return
        device_registry.async_update_device(device.id, area_id=entry.area_id)
        entity_registry.async_update_entity(self.entity_id, area_id=None)

    def _volume_changed(self, volume, mute):
        """Apply only the fields in this notification, without requesting a poll."""
        previous = self._volume, self._muted
        if volume is not None:
            self._volume_revision += 1
            self._volume = volume
        if mute is not None:
            self._mute_revision += 1
            self._muted = mute
        if previous != (self._volume, self._muted) and self.available:
            _LOGGER.debug(
                "RenderingControl updated %s: volume=%s mute=%s", self.entity_id, volume, mute
            )
            self.async_write_ha_state()

    async def async_update(self) -> None:
        # A poll started before a NOTIFY must not overwrite the newer value.
        volume_revision, mute_revision = self._volume_revision, self._mute_revision
        data = await self._do_api_get(
            "<Main_Zone><Basic_Status>GetParam</Basic_Status></Main_Zone>"
        )
        if not data:
            self._failed_updates += 1
            # Before the first successful update there is no state to keep
            if self._attr_available and (
                self._failed_updates >= MAX_FAILED_UPDATES or self._pwstate is None
            ):
                _LOGGER.warning("Yamaha R-N301 at %s is unreachable", self._host)
                self._attr_available = False
                if self._radio:
                    self._radio.update(False)
            return
        if not self._attr_available:
            _LOGGER.info("Yamaha R-N301 at %s is reachable again", self._host)
        self._attr_available = True
        self._failed_updates = 0
        try:
            tree = ET.fromstring(data)
            for node in tree[0][0]:
                if node.tag == "Power_Control":
                    power = node.findtext("Power")
                    if power == "On":
                        if self._pwstate == MediaPlayerState.OFF:
                            self._volume_monitor.powered_on()
                        self._pwstate = MediaPlayerState.IDLE
                    elif power == "Standby":
                        self._pwstate = MediaPlayerState.OFF
                elif node.tag == "Volume":
                    volume = mute = None
                    for voln in node:
                        if voln.tag == "Lvl" and volume_revision == self._volume_revision:
                            self._volume = volume = int(voln.find("Val").text) / 100
                        elif voln.tag == "Mute" and mute_revision == self._mute_revision:
                            self._muted = mute = voln.text == "On"
                    self._volume_monitor.polled(volume, mute)
                elif node.tag == "Input":
                    txt = node.find("Input_Sel").text
                    self._source = self._reverse_mapping.get(txt, txt)
                    self._device_source = txt.replace(" ", "_")
            if self._radio:
                await self._sync_radio(self._pwstate != MediaPlayerState.OFF)
            if self._track:
                if self._pwstate != MediaPlayerState.OFF and self._source == "Server":
                    await self._poll_renderer()
                    return
                await self._release_renderer()
            if self._pwstate != MediaPlayerState.OFF:
                await self._update_media_playing()
        except ET.ParseError as e:
            _LOGGER.error("Failed to parse XML response: %s", e)
        except Exception as e:
            _LOGGER.error("Error during update: %s", e)

    @property
    def event_stream_ready(self):
        return self._volume_monitor.ready.is_set()

    @property
    def state(self):
        return self._pwstate

    @property
    def supported_features(self):
        flags = _BASE_FEATURES
        if self._source in LIST_SOURCES or "media_source" in self.hass.config.top_level_components:
            flags |= MediaPlayerEntityFeature.BROWSE_MEDIA
        if self._track:
            return flags | _TRANSPORT
        if self._source == "Net Radio":
            return flags | _SKIP | MediaPlayerEntityFeature.PLAY | MediaPlayerEntityFeature.STOP
        if self._source == "Tuner":
            return flags | _SKIP
        if self._source == "Server":
            return (
                flags
                | _TRANSPORT
                | _SKIP
                | MediaPlayerEntityFeature.SHUFFLE_SET
                | MediaPlayerEntityFeature.REPEAT_SET
            )
        if self._source in ("Spotify", "AirPlay"):
            return flags | _TRANSPORT | _SKIP
        return flags

    @property
    def volume_level(self):
        return self._volume

    @property
    def source(self):
        return self._source

    @property
    def source_list(self):
        return self._source_list

    @property
    def unique_id(self) -> str:
        return self._unique_id

    @property
    def is_volume_muted(self) -> bool:
        return self._muted

    @property
    def media_position(self):
        """Duration of current playing media"""
        return self._media_play_position

    @property
    def media_position_updated_at(self):
        """Duration of current playing media"""
        return self._media_play_position_updated

    @property
    def media_title(self):
        """Title of currently playing track"""
        if self._source == "Tuner":
            freq = self._media_meta.get("frequency", "")
            station = self._media_meta.get("station", "")
            song = self._media_meta.get("song", "")

            if self._current_preset:
                title = f"#{self._current_preset}"
            else:
                title = "Tuner"

            if station:
                title += f" {station}"
            if song:
                title += f" • {song}"
            if freq:
                title += f" ({freq})"

            return title
        elif "song" in self._media_meta and "frequency" in self._media_meta:
            return (
                self._media_meta["song"]
                if datetime.now().second < 20
                else self._media_meta["frequency"]
            )
        elif "song" in self._media_meta:
            return self._media_meta.get("song")
        elif "frequency" in self._media_meta:
            return self._media_meta.get("frequency")
        # NET RADIO stations that send no song information
        return self._media_meta.get("station")

    @property
    def media_channel(self):
        """Station of the playing NET RADIO stream"""
        if self._source == "Tuner":
            return None
        return self._media_meta.get("station")

    @property
    def media_image_url(self):
        if self._track:
            return self._track.art
        return self._media_meta.get("art")

    @property
    def media_album_name(self):
        """Album of currently playing track"""
        return self._media_meta.get("album")

    @property
    def media_artist(self) -> Optional[str]:
        """Artist of currently playing track"""
        return self._media_meta.get("artist")

    @property
    def media_content_type(self):
        if self._source == "Net Radio" or self._source == "Tuner":
            return MediaType.CHANNEL
        return MediaType.MUSIC

    @property
    def shuffle(self):
        return self._media_play_shuffle

    async def async_set_shuffle(self, shuffle):
        await self._do_api_put(
            "<{0}><Play_Control><Play_Mode><Shuffle>{1}</Shuffle></Play_Mode></Play_Control></{0}>".format(
                self._device_source, "On" if shuffle else "Off"
            )
        )

    @property
    def repeat(self):
        return self._media_play_repeat

    async def async_set_repeat(self, repeat):
        await self._do_api_put(
            "<{0}><Play_Control><Play_Mode><Repeat>{1}</Repeat></Play_Mode></Play_Control></{0}>".format(
                self._device_source, REPEAT_MAPPING[repeat]
            )
        )

    async def async_turn_on(self):
        """Turn on the amplifier"""
        await self._set_power_state(True)

    async def async_turn_off(self):
        """Turn off the amplifier"""
        await self._release_renderer(stop=True)
        await self._set_power_state(False)

    async def async_set_volume_level(self, volume):
        # The receiver refuses values outside 0-100
        value = max(0, min(100, round(volume * 100)))
        await self._do_api_put(
            "<Main_Zone><Volume><Lvl><Val>{0}</Val><Exp>0</Exp><Unit></Unit></Lvl></Volume></Main_Zone>".format(
                value
            )
        )

    async def async_select_source(self, source):
        await self._release_renderer(stop=True)
        await self._select_input(source)

    async def _select_input(self, source):
        input_sel = SOURCE_MAPPING.get(source, source)
        await self._do_api_put(
            "<Main_Zone><Input><Input_Sel>{0}</Input_Sel></Input></Main_Zone>".format(
                escape(input_sel)
            )
        )
        # Set at once: Home Assistant skips the refresh after this call while a
        # poll that may have read the old input is running
        self._source = self._reverse_mapping.get(input_sel, input_sel)
        self._device_source = input_sel.replace(" ", "_")
        self._selected_at = time.monotonic()

    async def async_mute_volume(self, mute):
        await self._do_api_put(
            "<Main_Zone><Volume><Mute>{0}</Mute></Volume></Main_Zone>".format(
                "On" if mute else "Off"
            )
        )
        self._muted = mute

    async def _media_play_control(self, command):
        await self._do_api_put(
            "<{0}><Play_Control><Playback>{1}</Playback></Play_Control></{0}>".format(
                self._device_source, command
            )
        )
        if command in ("Play", "Pause", "Stop"):
            # So the state refreshed after this call, and Play right after
            # Stop, see the new state
            deadline = time.monotonic() + PLAYBACK_WAIT
            while f"<Playback_Info>{command}<" not in await self._do_api_get(
                f"<{self._device_source}><Play_Info>GetParam</Play_Info></{self._device_source}>"
            ):
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.1)

    async def async_media_play(self):
        """Play media"""
        if self._track:
            return await self._transport("Play", Speed="1")
        if self._source == "Net Radio":
            info = await self._do_api_get("<NET_RADIO><Play_Info>GetParam</Play_Info></NET_RADIO>")
            if "<Playback_Info>Play<" not in info:
                await self._resume_station(self._last_station)
            return
        if (
            self._source == "Server"
            and self._last_song
            and "<Playback_Info>Stop<"
            in await self._do_api_get("<SERVER><Play_Info>GetParam</Play_Info></SERVER>")
        ):
            # After Stop the receiver ignores Play: select the track again.
            # Asked from the receiver, as the state polled right after Stop
            # may still be playing
            await self._play_last_track(LIST_SOURCES["Server"])
            return
        await self._media_play_control("Play")

    async def async_media_pause(self):
        """Pause media"""
        if self._track:
            return await self._transport("Pause")
        await self._media_play_control("Pause")

    async def async_media_stop(self):
        """Stop media"""
        if self._track:
            await self._transport("Stop")
            await self._release_renderer()
            return
        await self._media_play_control("Stop")

    async def async_media_next_track(self):
        if self._source == "Tuner":
            await self._step_preset(1)
        elif self._source == "Net Radio":
            await self._resume_station(self._last_station, step=1)
        else:
            await self._media_play_control("Skip Fwd")

    async def async_media_previous_track(self):
        if self._source == "Tuner":
            await self._step_preset(-1)
        elif self._source == "Net Radio":
            await self._resume_station(self._last_station, step=-1)
        else:
            await self._media_play_control("Skip Rev")

    async def async_play_media(self, media_type, media_id, **kwargs):
        """Play a URL, a media source or a receiver selection."""
        if media_id.startswith(("http://", "https://", "media-source://", "/")):
            return await self._play_url(media_type, media_id, **kwargs)
        src = LIST_SOURCES.get(self._source)
        if media_type in ("fm", "am", "band", "tuning_step"):
            return await self._tune(media_type, media_id)
        if self._source == "Tuner" and media_type == "preset":
            await self._select_preset(media_id)
        elif src is not None and media_id.startswith(f"{src.prefix}_track:"):
            # Navigate to the station or track and play it
            await self._release_renderer(stop=True)
            await self._navigate_and_play(src, media_id)
        elif media_type == "info":
            # Ignore info type media (like "No servers available", page info, etc.)
            return
        else:
            _LOGGER.warning(
                "Play media not supported for source %s with type %s", self._source, media_type
            )

    async def _set_power_state(self, on):
        await self._do_api_put(
            "<System><Power_Control><Power>{0}</Power></Power_Control></System>".format(
                "On" if on else "Standby"
            )
        )
        if on:
            self._turned_on_at = time.monotonic()

    async def _do_api_request(self, data) -> str:
        try:
            status, text = await async_post(self.hass, self._host, data)
            if status != 200:
                _LOGGER.warning("Error doing API request, %d, %s", status, data)
            return text
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            # Logged at debug level: async_update reports the receiver going
            # offline once instead of on every poll.
            _LOGGER.debug("Request to %s failed: %r", self._host, e)
            return ""
        except Exception as e:
            _LOGGER.error("Unexpected error during API request: %s", e)
            return ""

    async def _do_api_get(self, data) -> str:
        request = '<YAMAHA_AV cmd="GET">' + data + "</YAMAHA_AV>"
        response = await self._do_api_request(request)
        return response

    async def _do_api_put(self, data) -> str:
        return await async_put(self.hass, self._host, data, turned_on_at=self._turned_on_at)

    def _nullify_media_fields(self) -> None:
        """Set media fields to null as we don't require them on certain channels"""
        self._media_meta = {}
        self._media_playing = False
        self._pwstate = (
            MediaPlayerState.IDLE if self._pwstate != MediaPlayerState.OFF else MediaPlayerState.OFF
        )
        if self._source != "Tuner":
            self._current_preset = None

    def _set_playback_info(self, text: str) -> None:
        """Set the playback info from xml"""
        if text == "Play" or text == "Assert":
            self._pwstate = (
                MediaPlayerState.PLAYING
                if self._pwstate != MediaPlayerState.OFF
                else MediaPlayerState.OFF
            )
            self._media_playing = True
        elif text == "Pause":
            self._pwstate = (
                MediaPlayerState.PAUSED
                if self._pwstate != MediaPlayerState.OFF
                else MediaPlayerState.OFF
            )
            self._media_playing = True
        else:
            self._media_playing = False

    async def _update_media_playing(self):
        media_meta_mapping = {
            "Artist": "artist",
            "Station": "station",
            "Radio_Text_A": "song",
            "Album": "album",
            "Song": "song",
            "Track": "song",
            "Program_Service": "station",
            "Program_Type": "genre",
            "Radio_Text_B": "description",
        }
        device_mapping = {
            "Spotify": "Spotify",
            "NET_RADIO": "NET_RADIO",
            "SERVER": "SERVER",
            "TUNER": "Tuner",
            "AirPlay": "AirPlay",
        }

        try:
            if self._device_source in device_mapping:
                data = await self._do_api_get(
                    "<{0}><Play_Info>GetParam</Play_Info></{0}>".format(
                        device_mapping[self._device_source]
                    )
                )
                if not data:
                    return
                self._media_meta = {}
                tree = ET.fromstring(data)
                for node in tree[0][0]:
                    try:
                        if node.tag == "Play_Mode":
                            self._media_play_shuffle = node.findtext("Shuffle") == "On"
                            self._media_play_repeat = next(
                                (
                                    mode
                                    for mode, value in REPEAT_MAPPING.items()
                                    if value == node.findtext("Repeat")
                                ),
                                None,
                            )
                        elif node.tag == "Play_Time":
                            self._media_play_position = int(node.text)
                            self._media_play_position_updated = dt_util.utcnow()
                        elif node.tag == "Meta_Info":
                            for meta in node:
                                if meta.tag in media_meta_mapping and meta.text:
                                    self._media_meta[media_meta_mapping[meta.tag]] = _fix_encoding(
                                        meta.text.replace("&amp;", "&")
                                    )
                        elif node.tag == "Album_ART":
                            path = node.findtext("URL") or ""
                            if (
                                node.findtext("Format") in ("JPEG", "PNG", "JPG")
                                and path.startswith("/")
                                and not path.startswith("//")
                            ):
                                self._media_meta["art"] = f"http://{self._host}{path}"
                        elif node.tag == "Playback_Info":
                            self._set_playback_info(node.text)
                        elif node.tag == "Signal_Info":
                            tuned_node = node.find("Tuned")
                            if tuned_node is not None:
                                if self._device_source == "TUNER":
                                    self._pwstate = (
                                        MediaPlayerState.PLAYING
                                        if self._pwstate != MediaPlayerState.OFF
                                        else MediaPlayerState.OFF
                                    )
                                    self._media_playing = True
                                else:
                                    self._set_playback_info(tuned_node.text)
                        elif node.tag == "Tuning":
                            self._media_meta["frequency"] = frequency_text(node)
                            if self._radio:
                                self._radio.update(True, node)
                        elif node.tag == "Preset":
                            self._current_preset = (
                                node.findtext("Preset_Sel")
                                if tree[0][0].findtext("Search_Mode") != "Tuning"
                                else None
                            )
                    except Exception as e:
                        _LOGGER.warning("Error parsing media node: %s", e)
                if self._device_source == "NET_RADIO" and self._media_playing and self.media_channel:
                    self._last_station = self.media_channel
                if (
                    self._device_source == "SERVER"
                    and self._media_playing
                    and self._media_meta.get("song")
                ):
                    self._last_song = self._media_meta["song"]

            else:
                self._nullify_media_fields()
        except ET.ParseError as e:
            _LOGGER.error("Failed to parse XML response in media update: %s", e)
        except Exception as e:
            _LOGGER.exception("Error updating media info: %s", e)
