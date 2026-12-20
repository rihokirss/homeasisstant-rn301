"""Integration checks for tuner, URL playback and receiver configuration."""

import asyncio
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.yamaha_rn301.const import DOMAIN
from custom_components.yamaha_rn301.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.yamaha_rn301.tuner import frequency_text, frequency_xml

from .conftest import ENTITY_ID, HOST, VERSION, setup_entry

GRID = """<YAMAHA_AV><Tuner><Config><Range_and_Step>
<FM><Min><Val>8750</Val></Min><Max><Val>10800</Val></Max>
<Step><Val>5</Val><Exp>2</Exp><Unit>MHz</Unit></Step></FM>
<AM><Min><Val>531</Val></Min><Max><Val>1611</Val></Max>
<Step><Val>9</Val><Exp>0</Exp><Unit>kHz</Unit></Step></AM>
</Range_and_Step></Config></Tuner></YAMAHA_AV>"""


async def player(hass, config_entry):
    await setup_entry(hass, config_entry)
    return hass.data["media_player"].get_entity(ENTITY_ID)


def test_tuning_grid():
    config = ET.fromstring(GRID)
    assert "<Val>531</Val>" in frequency_xml(config, "AM", "1611", 1)
    assert "<Val>10800</Val>" in frequency_xml(config, "FM", "8750", -1)
    for value in ("87.51", "999", "NaN", "<Val>", "Infinity"):
        with pytest.raises(HomeAssistantError):
            frequency_xml(config, "FM", value)
    assert (
        frequency_text(
            ET.fromstring(
                "<Tuning><Band>AM</Band><Freq><Current><Val>1089</Val><Exp>0</Exp>"
                "<Unit>kHz</Unit></Current></Freq></Tuning>"
            )
        )
        == "AM 1089 kHz"
    )


async def test_tuner(hass, receiver, config_entry, monkeypatch):
    monkeypatch.setattr("custom_components.yamaha_rn301.tuner.TUNER_START_DELAY", 0)
    entity = await player(hass, config_entry)
    get = entity._do_api_get

    async def read(query):
        if "<Tuner><Config>" in query:
            return GRID
        return await get(query)

    monkeypatch.setattr(entity, "_do_api_get", read)
    await entity.async_play_media("fm", "99.1")
    assert receiver.input == "TUNER"
    assert "<FM><Val>9910</Val>" in receiver.puts[-1]
    await entity.async_play_media("tuning_step", "down")
    assert "<FM><Val>9775</Val>" in receiver.puts[-1]
    await entity.async_play_media("band", "am")
    assert "<Band>AM</Band>" in receiver.puts[-1]
    await entity.async_play_media("am", "1089")
    assert "<AM><Val>1089</Val>" in receiver.puts[-1]


async def test_dlna(hass, receiver, config_entry, aioclient_mock):
    receiver.input = "OPTICAL"
    entity = await player(hass, config_entry)
    calls = []
    state = "PLAYING"

    async def answer(method, url, data):
        action = ET.fromstring(data)[0][0]
        calls.append(action)
        key = action.tag.split("}")[-1]
        return AiohttpClientMockResponse(
            "post",
            url,
            text=f"<Envelope><{key}Response><CurrentTransportState>{state}</CurrentTransportState></{key}Response></Envelope>",
        )

    aioclient_mock.post(f"http://{HOST}:8080/AVTransport/ctrl", side_effect=answer)
    url = "http://nas/music.flac?a=1&b=2"
    await hass.services.async_call(
        "media_player",
        "play_media",
        {
            "entity_id": ENTITY_ID,
            "media_content_type": "music",
            "media_content_id": url,
            "extra": {"title": "A & B", "artist": "<artist>", "thumb": "http://nas/art.jpg"},
        },
        blocking=True,
    )
    assert receiver.input == "SERVER"
    assert calls[0].findtext("CurrentURI") == url
    meta = ET.fromstring(calls[0].findtext("CurrentURIMetaData"))
    assert meta.findtext(".//{*}artist") == "<artist>"
    assert "audio/flac:DLNA.ORG_OP=00" in meta.find(".//{*}res").get("protocolInfo")
    assert entity.media_title == "A & B"
    assert entity.media_image_url == "http://nas/art.jpg"
    assert meta.findtext(".//{*}albumArtURI") == entity.media_image_url
    picture = hass.states.get(ENTITY_ID).attributes["entity_picture"]
    assert picture.startswith(f"/api/media_player_proxy/{ENTITY_ID}?")
    await entity.async_media_pause()
    assert calls[-1].tag.endswith("}Pause")
    await entity.async_media_play()
    assert calls[-1].tag.endswith("}Play")
    state = "STOPPED"
    await entity.async_update()
    assert entity.state == "idle"
    assert entity.media_image_url is None


@pytest.mark.parametrize("manual", [True, False])
async def test_announcement(hass, receiver, config_entry, manual):
    receiver.input = "NET RADIO"
    entity = await player(hass, config_entry)
    entity._transport = AsyncMock(return_value="STOPPED")
    with patch(
        "custom_components.yamaha_rn301.dlna.media_source.async_resolve_media",
        return_value=SimpleNamespace(url="http://ha/tts.mp3", mime_type="audio/mpeg"),
    ) as resolve:
        await entity.async_play_media(
            "music", "media-source://media_source/local/test.mp3", announce=True
        )
        resolve.assert_awaited_once()
    assert receiver.input == "SERVER"
    if manual:
        receiver.input = "OPTICAL"
    await asyncio.wait_for(entity._announcement, 3)
    assert receiver.input == ("OPTICAL" if manual else "NET RADIO")
    assert entity._track is None


async def test_failed_play(hass, receiver, config_entry):
    receiver.input = "OPTICAL"
    entity = await player(hass, config_entry)
    entity._transport = AsyncMock(side_effect=HomeAssistantError("AVTransport"))
    with pytest.raises(HomeAssistantError, match="HTTP"):
        await entity.async_play_media("music", "https://nas/track")
    assert not receiver.puts
    with pytest.raises(HomeAssistantError, match="AVTransport"):
        await entity.async_play_media("music", "http://nas/stream")
    assert receiver.input == "OPTICAL"


async def test_network(hass, receiver, config_entry):
    async def setting(hass, host, path):
        return ET.fromstring(
            {
                "Network_Standby": "<x>On</x>",
                "Network_Name": "<x>Office</x>",
                "MAC_Address_Filter": "<x><Mode>Off</Mode><Address>secret</Address></x>",
                "Status": "<x>Unavailable</x>",
            }[path.split("/")[-1]]
        )

    with (
        patch("custom_components.yamaha_rn301.network.read_setting", setting),
        patch("custom_components.yamaha_rn301.diagnostics.read_setting", setting),
    ):
        await setup_entry(hass, config_entry)
        reg = er.async_get(hass)
        switch = reg.async_get_entity_id(
            "switch", DOMAIN, config_entry.entry_id + "_network_standby"
        )
        name = reg.async_get_entity_id("text", DOMAIN, config_entry.entry_id + "_network_name")
        assert hass.states.get(switch).state == "on"
        assert hass.states.get(name).state == "Office"
        await hass.services.async_call("switch", "turn_off", {"entity_id": switch}, blocking=True)
        assert "<Network_Standby>Off" in receiver.puts[-1]
        await hass.services.async_call(
            "text", "set_value", {"entity_id": name, "value": "A & B"}, blocking=True
        )
        assert "<Network_Name>A &amp; B" in receiver.puts[-1]
        assert await async_get_config_entry_diagnostics(hass, config_entry) == {
            "volume_events_ready": False,
            "tuner_ranges": {},
            "network_standby": "On",
            "firmware": VERSION,
            "mac_filter": "Off",
            "update_status": "Unavailable",
        }


async def test_device_radio_controls(hass, receiver, config_entry, monkeypatch):
    from custom_components.yamaha_rn301.media_player import YamahaRn301MP

    original = YamahaRn301MP._do_api_get

    async def read(entity, query):
        if "<Tuner><Config>" in query:
            return GRID
        return await original(entity, query)

    monkeypatch.setattr(YamahaRn301MP, "_do_api_get", read)
    monkeypatch.setattr("custom_components.yamaha_rn301.tuner.TUNER_START_DELAY", 0)
    entity = await player(hass, config_entry)
    reg = er.async_get(hass)

    def lookup(domain, key):
        result = reg.async_get_entity_id(domain, DOMAIN, config_entry.entry_id + "_" + key)
        assert reg.async_get(result).device_id == reg.async_get(ENTITY_ID).device_id
        return result

    fm = lookup("number", "fm_frequency")
    am = lookup("number", "am_frequency")
    band = lookup("select", "band")
    assert hass.states.get(fm).attributes["step"] == 0.05
    assert hass.states.get(am).attributes["min"] == 531
    assert hass.states.get(band).state == "FM"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": fm, "value": 99.15}, blocking=True
    )
    assert "<Val>9915</Val>" in receiver.puts[-1]
    await hass.services.async_call(
        "select", "select_option", {"entity_id": band, "option": "AM"}, blocking=True
    )
    assert "<Band>AM</Band>" in receiver.puts[-1]
    receiver.power = "Standby"
    await entity.async_update()
    assert hass.states.get(fm).state == "unavailable"
    assert hass.states.get(band).state == "unavailable"


async def test_ha_library(hass, receiver, config_entry):
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "media_source", {})
    entity = await player(hass, config_entry)
    root = await entity.async_browse_media()
    assert any(item.media_content_id == "media-source://" for item in root.children)
    library = await entity.async_browse_media("folder", "media-source://")
    assert library.can_expand


async def test_announcement_reselects_bookmark_when_play_is_ignored(hass, receiver, config_entry):
    receiver.input = "NET RADIO"
    receiver.station = "Raadio 2"
    entity = await player(hass, config_entry)
    entity._transport = AsyncMock(return_value="STOPPED")
    await entity.async_play_media("music", "http://ha/test.mp3", announce=True)
    receiver.station = ""
    receiver.playback = "Stop"
    await asyncio.wait_for(entity._announcement, 6)
    assert receiver.input == "NET RADIO"
    assert receiver.station == "Raadio 2"
    assert receiver.playback == "Play"


@pytest.mark.parametrize("fail", [False, True])
async def test_standby_announcement(hass, receiver, config_entry, fail):
    receiver.input = "OPTICAL"
    receiver.power = "Standby"
    receiver.volume = 51
    receiver.start_up_refusals = 1
    entity = await player(hass, config_entry)
    entity._transport = AsyncMock(return_value="STOPPED")
    if fail:
        entity._transport.side_effect = HomeAssistantError("AVTransport")
        with pytest.raises(HomeAssistantError, match="AVTransport"):
            await entity.async_play_media("music", "http://ha/test.mp3", announce=True)
    else:
        await entity.async_play_media("music", "http://ha/test.mp3", announce=True)
        assert (receiver.power, receiver.input, receiver.volume) == ("On", "SERVER", 30)
        await asyncio.wait_for(entity._announcement, 3)
    assert (receiver.power, receiver.input, receiver.volume) == ("Standby", "OPTICAL", 51)


async def test_manual_volume_wins(hass, receiver, config_entry):
    receiver.input = "OPTICAL"
    entity = await player(hass, config_entry)
    entity._transport = AsyncMock(return_value="STOPPED")
    await entity.async_play_media("music", "http://ha/test.mp3", announce=True)
    receiver.volume = 37
    await entity._announcement
    assert (receiver.input, receiver.volume) == ("OPTICAL", 37)


async def test_tts_clip_lifetime(hass, receiver, config_entry):
    from contextlib import asynccontextmanager
    from custom_components.yamaha_rn301.dlna import Track

    receiver.input = "OPTICAL"
    entity = await player(hass, config_entry)
    entity._transport = AsyncMock(return_value="STOPPED")
    open_clips = []

    @asynccontextmanager
    async def clip(*args):
        open_clips.append(args[-1])
        try:
            yield Track("http://ha/clip.mp3", "audio/mpeg", "Test")
        finally:
            open_clips.clear()

    with patch("custom_components.yamaha_rn301.playback.speech_track", clip):
        await entity.async_play_media("music", "media-source://tts/test", announce=True)
        assert open_clips == ["media-source://tts/test"]
        await entity.async_select_source("CD")
    assert not open_clips
    assert (receiver.volume, receiver.input) == (25, "CD")


async def test_standby_music_does_not_wake(hass, receiver, config_entry):
    receiver.power = "Standby"
    entity = await player(hass, config_entry)
    with pytest.raises(HomeAssistantError, match="Turn on"):
        await entity.async_play_media("music", "http://ha/track.mp3")
    assert receiver.puts == []


async def test_bookmark_controls(hass, receiver, config_entry):
    receiver.input = "NET RADIO"
    receiver.playback = "Stop"
    receiver.station = ""
    entity = await player(hass, config_entry)
    await entity.async_media_play()
    assert receiver.station == "Sky Plus"
    assert entity.source == "Net Radio"
    assert "Raadio 2" not in entity.source_list
    await entity.async_media_previous_track()
    assert receiver.station == "Raadio 2"
    await entity.async_media_next_track()
    assert receiver.station == "Sky Plus"
    await entity.async_media_next_track()
    await entity.async_media_stop()
    receiver.station = ""
    await entity.async_media_play()
    assert receiver.station == "Raadio 2"
