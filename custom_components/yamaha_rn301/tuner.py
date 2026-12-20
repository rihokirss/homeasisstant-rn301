"""Regional tuner ranges and presets."""

import asyncio
import time
import xml.etree.ElementTree as ET
from decimal import Decimal

from homeassistant.exceptions import HomeAssistantError

# The Tuner ignores preset selections (with RC="0") for about 0.7 seconds
# after the input is selected
TUNER_START_DELAY = 1


def frequency_text(tuning):
    current = tuning.find("Freq/Current")
    if current is None:
        return None
    exp = int(current.findtext("Exp", "0"))
    value = int(current.findtext("Val")) / 10**exp
    return f"{tuning.findtext('Band')} {value if exp else int(value)} {current.findtext('Unit')}"


def frequency_xml(config, band, frequency, step=None):
    """Use the regional grid advertised by this receiver."""
    grid = config.find(f"Tuner/Config/Range_and_Step/{band}")
    if grid is None:
        raise HomeAssistantError("Tuner range unavailable")
    try:
        low, high, increment = (int(grid.findtext(f"{key}/Val")) for key in ("Min", "Max", "Step"))
        exp = int(grid.findtext("Step/Exp"))
        unit = grid.findtext("Step/Unit")
        if increment <= 0 or exp not in (0, 1, 2) or unit not in ("MHz", "kHz"):
            raise ValueError
        if step:
            value = int(frequency) + increment * step
            if value > high:
                value = low
            elif value < low:
                value = high
        else:
            value = Decimal(frequency) * 10**exp
        if not low <= value <= high or (value - low) % increment:
            raise ValueError
    except (ValueError, TypeError, ArithmeticError) as err:
        raise HomeAssistantError(f"Invalid {band} frequency or tuning grid") from err
    return (
        f"<Freq><{band}><Val>{int(value)}</Val><Exp>{exp}</Exp><Unit>{unit}</Unit></{band}></Freq>"
    )


class Tuner:
    """Tune by band, absolute frequency, step or stored preset."""

    _radio_retry = 0

    async def _sync_radio(self, online):
        """Learn the regional grid once. Optional tuner errors never block playback."""
        radio = self._radio
        if online and not radio.ranges and time.monotonic() >= self._radio_retry:
            self._radio_retry = time.monotonic() + 300
            try:
                config = await self._read_tuner("Config")
                for band in ("FM", "AM"):
                    grid = config.find(f"Tuner/Config/Range_and_Step/{band}")
                    if grid is not None:
                        scale = 10 ** int(grid.findtext("Step/Exp"))
                        radio.ranges[band] = tuple(
                            int(grid.findtext(f"{k}/Val")) / scale for k in ("Min", "Max", "Step")
                        )
                if radio.ranges and self._source != "Tuner":
                    info = await self._read_tuner("Play_Info")
                    radio.update(True, info.find("Tuner/Play_Info/Tuning"))
            except (HomeAssistantError, ValueError, TypeError, ArithmeticError):
                pass
        if online != radio.online:
            radio.update(online)

    async def _tune(self, kind, value):
        band = kind.upper()
        step = None
        if kind == "band":
            band = value.upper()
        if kind == "tuning_step":
            step = {"up": 1, "down": -1}.get(value.lower())
            if not step:
                raise HomeAssistantError("Use up or down for tuning_step")
            if self._source != "Tuner":
                raise HomeAssistantError("Select Tuner before stepping")
            tuning = await self._read_tuner("Play_Info")
            band = tuning.findtext("Tuner/Play_Info/Tuning/Band")
            value = tuning.findtext("Tuner/Play_Info/Tuning/Freq/Current/Val")
        if band not in ("FM", "AM"):
            raise HomeAssistantError("Use FM or AM")
        command = f"<Band>{band}</Band>"
        if kind != "band":
            command = frequency_xml(await self._read_tuner("Config"), band, value, step)
        if self._source != "Tuner":
            await self.async_select_source("Tuner")
        await self._wait_for_tuner()
        await self._do_api_put(
            f"<Tuner><Play_Control><Tuning>{command}</Tuning></Play_Control></Tuner>"
        )

    async def _read_tuner(self, key):
        data = await self._do_api_get(f"<Tuner><{key}>GetParam</{key}></Tuner>")
        try:
            return ET.fromstring(data)
        except ET.ParseError as err:
            raise HomeAssistantError("Cannot read tuner settings") from err

    async def _wait_for_tuner(self):
        if self._selected_at is not None:
            await asyncio.sleep(self._selected_at + TUNER_START_DELAY - time.monotonic())

    async def _step_preset(self, step):
        """Select the next (step 1) or previous (step -1) stored Tuner preset."""
        # The preset is read from the receiver too: the polled one may be
        # old, e.g. right after switching to the Tuner
        try:
            items = ET.fromstring(
                await self._do_api_get(
                    "<Tuner><Play_Control><Preset><Preset_Sel_Item>GetParam</Preset_Sel_Item></Preset></Play_Control></Tuner>"
                )
            ).find("Tuner/Play_Control/Preset/Preset_Sel_Item")
            current = ET.fromstring(
                await self._do_api_get("<Tuner><Play_Info>GetParam</Play_Info></Tuner>")
            ).findtext("Tuner/Play_Info/Preset/Preset_Sel")
        except ET.ParseError as e:
            raise HomeAssistantError(
                f"Cannot read the presets from the receiver at {self._host}"
            ) from e
        # The first item, "No Preset", is read-only; the others are the stored presets
        presets = (
            [item.findtext("Param") for item in items if item.findtext("RW") == "RW"]
            if items is not None
            else []
        )
        if not presets:
            raise HomeAssistantError("The receiver has no Tuner presets stored")
        if current in presets:
            preset = presets[(presets.index(current) + step) % len(presets)]
        else:
            preset = presets[0 if step > 0 else -1]
        await self._select_preset(preset)

    async def _select_preset(self, preset):
        if not str(preset).isdecimal():
            raise HomeAssistantError("Use a numeric preset")
        await self._wait_for_tuner()
        await self._do_api_put(
            f"<Tuner><Play_Control><Preset><Preset_Sel>{preset}</Preset_Sel></Preset></Play_Control></Tuner>"
        )
        self._current_preset = preset
