"""Alarm wake time."""

from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import NoopConfigEntry, NoopRuntime
from .alarm_entity import NoopAlarmEntity, setup_alarm_platform


async def async_setup_entry(hass: HomeAssistant, entry: NoopConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    setup_alarm_platform(hass, entry, async_add_entities, lambda runtime, source: [AlarmTime(runtime, source)])


class AlarmTime(NoopAlarmEntity, TimeEntity):
    """The wake time (days with their own time set in the app keep it; see the next-alarm sensor)."""

    _attr_icon = "mdi:alarm"

    def __init__(self, runtime: NoopRuntime, source: str) -> None:
        super().__init__(runtime, source, "alarm_time")

    @property
    def native_value(self) -> time:
        minutes = self.alarm["minutes"]
        return time(minutes // 60, minutes % 60)

    async def async_set_value(self, value: time) -> None:
        await self._edit(minutes=value.hour * 60 + value.minute)
