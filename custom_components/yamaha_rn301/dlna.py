"""One-track AVTransport renderer on the R-N301's SERVER input."""

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import aiohttp
from homeassistant.components import media_source
from homeassistant.components.media_player import async_process_play_media_url
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import DEFAULT_TIMEOUT

SERVICE = "urn:schemas-upnp-org:service:AVTransport:1"
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
FORMATS = {
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
}
ALIASES = {
    "audio/mp3": "audio/mpeg",
    "audio/x-flac": "audio/flac",
    "audio/x-wav": "audio/wav",
    "audio/x-m4a": "audio/mp4",
}


@dataclass(frozen=True)
class Track:
    url: str = field(repr=False)
    mime: str
    title: str
    artist: str | None = None
    album: str | None = None
    art: str | None = field(default=None, repr=False)

    def metadata(self):
        """DIDL is serialized once here and again as SOAP character data."""
        root = ET.Element(
            "DIDL-Lite",
            {
                "xmlns": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
                "xmlns:dc": "http://purl.org/dc/elements/1.1/",
                "xmlns:upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
            },
        )
        item = ET.SubElement(root, "item", id="1", parentID="0", restricted="1")
        for key, value in (
            ("dc:title", self.title),
            ("upnp:class", "object.item.audioItem.musicTrack"),
            ("upnp:artist", self.artist),
            ("upnp:album", self.album),
            ("upnp:albumArtURI", self.art),
        ):
            if value:
                ET.SubElement(item, key).text = value
        op = "01" if self.mime == "audio/mp4" else "00"
        protocol = f"http-get:*:{self.mime}:DLNA.ORG_OP={op};DLNA.ORG_FLAGS=01700000000000000000000000000000"
        ET.SubElement(item, "res", protocolInfo=protocol).text = self.url
        return ET.tostring(root, encoding="unicode")


async def resolve_track(hass, entity_id, kind, url, extra):
    """Let HA sign local files and TTS URLs. Never log the resulting URL."""
    if media_source.is_media_source_id(url):
        resolved = await media_source.async_resolve_media(hass, url, entity_id)
        url, kind = resolved.url, resolved.mime_type
    url = async_process_play_media_url(hass, url)
    parsed = urlsplit(url)
    if parsed.scheme != "http" or not parsed.hostname or parsed.username is not None:
        raise HomeAssistantError("Use an HTTP audio URL reachable from the receiver")
    mime = extra.get("mime_type") or kind or ""
    if not mime.startswith("audio/"):
        mime = FORMATS.get(parsed.path.rsplit(".", 1)[-1].lower(), "audio/mpeg")
    mime = ALIASES.get(mime, mime)
    if mime not in FORMATS.values():
        raise HomeAssistantError("Use MP3, FLAC, WAV or M4A audio")
    metadata = extra.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    title = extra.get("title") or metadata.get("title") or "Home Assistant"
    artist = extra.get("artist") or metadata.get("artist")
    album = extra.get("album") or metadata.get("album")
    art = extra.get("thumb") or metadata.get("album_art_uri")
    if art and not art.startswith(("http://", "https://")):
        art = None
    return Track(url, mime, title, artist, album, art)


async def transport(hass, host, action, **params):
    envelope = ET.Element(
        "s:Envelope",
        {"xmlns:s": SOAP, "s:encodingStyle": "http://schemas.xmlsoap.org/soap/encoding/"},
    )
    body = ET.SubElement(envelope, "s:Body")
    command = ET.SubElement(body, f"u:{action}", {"xmlns:u": SERVICE})
    ET.SubElement(command, "InstanceID").text = "0"
    for key, value in params.items():
        ET.SubElement(command, key).text = value
    headers = {"SOAPAction": f'"{SERVICE}#{action}"', "Content-Type": 'text/xml; charset="utf-8"'}
    try:
        async with async_get_clientsession(hass).post(
            f"http://{host}:8080/AVTransport/ctrl",
            headers=headers,
            data=ET.tostring(envelope, encoding="utf-8", xml_declaration=True),
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT),
        ) as response:
            if response.status == 200:
                root = ET.fromstring(await response.read())
                if root.find(f".//{{*}}{action}Response") is not None:
                    return root.findtext(".//{*}CurrentTransportState")
    except (TimeoutError, aiohttp.ClientError, ET.ParseError):
        pass
    raise HomeAssistantError(f"Yamaha AVTransport {action} failed")
