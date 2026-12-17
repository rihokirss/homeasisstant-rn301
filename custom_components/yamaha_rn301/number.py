"""Home Assistant sleep timer, independent of the receiver's SLEEP key."""

from datetime import timedelta
import logging
from math import ceil

from homeassistant.components.number import NumberMode, RestoreNumber
from homeassistant.const import CONF_HOST, UnitOfTime
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .api import async_put
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry, async_add_entities):
    """Add an editable countdown in whole minutes."""
    async_add_entities([SleepTimer(entry)])


class SleepTimer(RestoreNumber):
    """Schedule standby at a fixed deadline, updating the countdown each minute."""

    _attr_has_entity_name = True
    _attr_translation_key = "sleep_timer"
    _attr_icon = "mdi:timer-outline"
    _attr_should_poll = False
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_native_min_value = 0
    _attr_native_max_value = 120
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_native_value = 0

    def __init__(self, entry):
        self._host = entry.data[CONF_HOST]
        self._attr_unique_id = f"{entry.entry_id}_sleep_timer"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        self._cancel_tick = None
        self._deadline = None

    async def async_added_to_hass(self):
        """Resume a pending deadline, never send a missed command on startup."""
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel)
        previous = await self.async_get_last_state()
        if previous and (raw := previous.attributes.get("finishes_at")):
            deadline = dt_util.parse_datetime(raw)
            now = dt_util.utcnow()
            if deadline and deadline.tzinfo and deadline > now:
                self._schedule(deadline, now)

    @callback
    def _cancel(self):
        if self._cancel_tick is not None:
            self._cancel_tick()
            self._cancel_tick = None
        self._deadline = None
        self._attr_native_value = 0
        self._attr_extra_state_attributes = {}

    async def async_set_native_value(self, value):
        """A positive duration replaces the previous timer. Zero cancels it."""
        if not float(value).is_integer():
            raise ServiceValidationError("Set the sleep timer in whole minutes")
        self._cancel()
        if value:
            now = dt_util.utcnow()
            self._schedule(now + timedelta(minutes=value), now)
        self.async_write_ha_state()

    @callback
    def _schedule(self, deadline, now):
        self._deadline = deadline
        minutes = ceil((deadline - now).total_seconds() / 60)
        self._attr_native_value = minutes
        self._attr_extra_state_attributes = {"finishes_at": deadline.isoformat()}

        async def tick(_scheduled_time):
            # An already queued callback may run after cancellation or replacement.
            if self._deadline is not deadline:
                return
            self._cancel_tick = None
            current = dt_util.utcnow()
            if current < deadline:
                self._schedule(deadline, current)
                self.async_write_ha_state()
                return
            self._cancel()
            self.async_write_ha_state()
            try:
                await async_put(
                    self.hass, self._host,
                    "<System><Power_Control><Power>Standby</Power></Power_Control></System>",
                )
            except HomeAssistantError as err:
                _LOGGER.error("Sleep timer could not turn off %s: %s", self._host, err)

        self._cancel_tick = async_track_point_in_utc_time(
            self.hass, tick, deadline - timedelta(minutes=minutes - 1)
        )
