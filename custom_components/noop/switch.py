"""Alarm on/off and per-weekday switches."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import NoopConfigEntry, NoopRuntime
from .alarm_entity import WEEKDAYS, NoopAlarmEntity, setup_alarm_platform


async def async_setup_entry(hass: HomeAssistant, entry: NoopConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    def build(runtime: NoopRuntime, source: str) -> list[SwitchEntity]:
        return [AlarmSwitch(runtime, source), *(AlarmDaySwitch(runtime, source, day, name) for day, name in WEEKDAYS)]

    setup_alarm_platform(hass, entry, async_add_entities, build)


class AlarmSwitch(NoopAlarmEntity, SwitchEntity):
    """The strap alarm itself."""

    _attr_icon = "mdi:alarm"

    def __init__(self, runtime: NoopRuntime, source: str) -> None:
        super().__init__(runtime, source, "alarm")

    @property
    def is_on(self) -> bool:
        return self.alarm["enabled"]

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._edit(enabled=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._edit(enabled=False)


class AlarmDaySwitch(NoopAlarmEntity, SwitchEntity):
    """Whether the alarm rings on one weekday. All days on is stored as "every day"."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:calendar-week"

    def __init__(self, runtime: NoopRuntime, source: str, day: int, name: str) -> None:
        super().__init__(runtime, source, f"alarm_{name}")
        self._day = day

    def _days(self) -> set[int]:
        return set(self.alarm["weekdays"]) or set(range(1, 8))

    @property
    def is_on(self) -> bool:
        return self._day in self._days()

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._edit(weekdays=sorted(self._days() | {self._day}))

    async def async_turn_off(self, **kwargs: Any) -> None:
        days = self._days() - {self._day}
        if not days:
            raise HomeAssistantError("The alarm needs at least one day. Turn the alarm off instead.")
        await self._edit(weekdays=sorted(days))
