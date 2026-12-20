"""Prepare and serve a single HA speech clip to the receiver."""

import asyncio
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import web
from homeassistant.exceptions import HomeAssistantError

from .dlna import Track
from .events import _addresses

LEAD_IN_MS = 3000


async def _encode(binary, audio, path):
    """Provide a seekable MP3 with a known length and silent lead-in."""
    proc = await asyncio.create_subprocess_exec(
        binary,
        "-nostdin",
        "-loglevel",
        "error",
        "-protocol_whitelist",
        "pipe",
        "-i",
        "pipe:0",
        "-map",
        "0:a:0",
        "-map_metadata",
        "-1",
        "-af",
        f"adelay={LEAD_IN_MS}:all=1,apad=pad_dur=0.4",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-b:a",
        "160k",
        path,
        stdin=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(30):
            await proc.communicate(audio)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode:
        raise HomeAssistantError("Cannot convert speech to MP3")


@asynccontextmanager
async def speech_track(hass, host, media_id):
    """Only HA TTS content is rendered here. Never fetch arbitrary user URLs."""
    from homeassistant.components import ffmpeg, tts

    peer, local = await hass.async_add_executor_job(_addresses, host)
    _, audio = await tts.async_get_media_source_audio(hass, media_id)
    if not audio:
        raise HomeAssistantError("No audio returned by TTS")
    folder = await hass.async_add_executor_job(TemporaryDirectory)
    runner = web.AppRunner(web.Application(), access_log=None, shutdown_timeout=1)
    try:
        path = Path(folder.name) / "speech.mp3"
        await _encode(ffmpeg.get_ffmpeg_manager(hass).binary, audio, path)

        async def serve(request):
            if request.remote != peer:
                raise web.HTTPNotFound()
            return web.FileResponse(
                path,
                headers={
                    "Content-Type": "audio/mpeg",
                    "Cache-Control": "no-store",
                    "transferMode.dlna.org": "Streaming",
                },
            )

        route = f"/{secrets.token_urlsafe(24)}.mp3"
        runner.app.router.add_get(route, serve)
        await runner.setup()
        await web.TCPSite(runner, local, 0).start()
        port = runner.addresses[0][1]
        yield Track(f"http://{local}:{port}{route}", "audio/mpeg", "Home Assistant")
    finally:
        try:
            await runner.cleanup()
        finally:
            await hass.async_add_executor_job(folder.cleanup)
