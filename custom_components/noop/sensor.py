"""Sensors for NOOP: the latest daily scores, last sleep and last workout per strap."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import NoopConfigEntry, NoopRuntime, runtime_rows
from .const import COMPUTED_SUFFIX, DOMAIN, SIGNAL_DATA_UPDATED
from .receiver import parse_scope_key


@dataclass(frozen=True)
class Strap:
    """One strap as seen from one phone: NOOP keeps imported rows under ``id`` and its own computed
    rows under ``id-noop``; both belong to the same strap."""

    source_id: str
    base_id: str

    @property
    def key(self) -> str:
        return f"{self.source_id}_{self.base_id}"

    @property
    def device_ids(self) -> tuple[str, str]:
        return (self.base_id + COMPUTED_SUFFIX, self.base_id)  # computed first: preferred on a tie

    @property
    def label(self) -> str:
        base = self.base_id
        if base == "my-whoop":
            name = "WHOOP"
        elif base.lower().startswith("whoop-"):
            name = "WHOOP " + base[6:]
        else:
            name = base
        return f"{name} ({self.source_id[:4]})"


def strap_for(source_id: str, device_id: str) -> Strap:
    base = device_id[: -len(COMPUTED_SUFFIX)] if device_id.endswith(COMPUTED_SUFFIX) else device_id
    return Strap(source_id, base)


def _rows(runtime: NoopRuntime, strap: Strap, stream: str) -> list[tuple[int, dict[str, Any]]]:
    """(priority, row) for every row of ``stream`` belonging to ``strap``; lower priority wins ties."""
    priorities = {device_id: p for p, device_id in enumerate(strap.device_ids)}
    out: list[tuple[int, dict[str, Any]]] = []
    for key, rows in runtime_rows(runtime).items():
        src, dev, st = parse_scope_key(key)
        if src == strap.source_id and st == stream and dev in priorities:
            out.extend((priorities[dev], r) for r in rows.values())
    return out


def latest_daily(runtime: NoopRuntime, strap: Strap, field: str) -> tuple[Any, str] | None:
    """The most recent non-null ``field`` from dailyMetric and its day; computed rows win a same-day tie."""
    best: tuple[str, int, Any] | None = None
    for priority, row in _rows(runtime, strap, "dailyMetric"):
        value = row["data"].get(field)
        if value is None:
            continue
        day = row["key"]["day"]
        cand = (day, -priority, value)
        if best is None or cand[:2] > best[:2]:
            best = cand
    return None if best is None else (best[2], best[0])


def latest_by_start(runtime: NoopRuntime, strap: Strap, stream: str) -> dict[str, Any] | None:
    best: tuple[int, int, dict[str, Any]] | None = None
    for priority, row in _rows(runtime, strap, stream):
        cand = (row["key"]["startTs"], -priority, row)
        if best is None or cand[:2] > best[:2]:
            best = cand
    return None if best is None else best[2]


def _ts(value: Any) -> datetime | None:
    return datetime.fromtimestamp(value, tz=timezone.utc) if isinstance(value, (int, float)) else None


@dataclass(frozen=True, kw_only=True)
class NoopSensorDescription(SensorEntityDescription):
    """``value_fn`` returns (state, extra attributes)."""

    value_fn: Callable[[NoopRuntime, Strap], tuple[Any, dict[str, Any]] | None]


def _daily(field: str, scale: float = 1.0, digits: int | None = 1) -> Callable[[NoopRuntime, Strap], Any]:
    def fn(runtime: NoopRuntime, strap: Strap) -> tuple[Any, dict[str, Any]] | None:
        found = latest_daily(runtime, strap, field)
        if found is None:
            return None
        value, day = found
        value = value * scale
        if digits == 0:
            value = int(round(value))
        elif digits is not None:
            value = round(value, digits)
        return value, {"day": day}

    return fn


def _sleep(fn: Callable[[dict[str, Any]], Any]) -> Callable[[NoopRuntime, Strap], Any]:
    def wrapper(runtime: NoopRuntime, strap: Strap) -> tuple[Any, dict[str, Any]] | None:
        row = latest_by_start(runtime, strap, "sleepSession")
        if row is None:
            return None
        data = row["data"]
        return fn(row), {
            "start": _ts(row["key"]["startTs"]),
            "end": _ts(data.get("endTs")),
            "resting_hr": data.get("restingHr"),
            "hrv": data.get("avgHrv"),
        }

    return wrapper


def _last_workout(runtime: NoopRuntime, strap: Strap) -> tuple[Any, dict[str, Any]] | None:
    row = latest_by_start(runtime, strap, "workout")
    if row is None:
        return None
    d = row["data"]
    duration = d.get("durationS")
    return row["key"]["sport"], {
        "start": _ts(row["key"]["startTs"]),
        "end": _ts(d.get("endTs")),
        "duration_min": round(duration / 60, 1) if isinstance(duration, (int, float)) else None,
        "strain": d.get("strain"),
        "avg_hr": d.get("avgHr"),
        "max_hr": d.get("maxHr"),
        "energy_kcal": d.get("energyKcal"),
        "distance_m": d.get("distanceM"),
        "source": d.get("source"),
    }


MEASURE = SensorStateClass.MEASUREMENT
MINUTES = UnitOfTime.MINUTES

SENSORS: tuple[NoopSensorDescription, ...] = (
    NoopSensorDescription(key="recovery", translation_key="recovery", native_unit_of_measurement=PERCENTAGE,
                          state_class=MEASURE, icon="mdi:battery-heart-variant", value_fn=_daily("recovery", digits=0)),
    NoopSensorDescription(key="strain", translation_key="strain", state_class=MEASURE, icon="mdi:fire",
                          value_fn=_daily("strain")),
    NoopSensorDescription(key="hrv", translation_key="hrv", native_unit_of_measurement=UnitOfTime.MILLISECONDS,
                          state_class=MEASURE, icon="mdi:heart-pulse", value_fn=_daily("avgHrv")),
    NoopSensorDescription(key="resting_hr", translation_key="resting_hr", native_unit_of_measurement="bpm",
                          state_class=MEASURE, icon="mdi:heart", value_fn=_daily("restingHr", digits=0)),
    NoopSensorDescription(key="sleep_duration", translation_key="sleep_duration", native_unit_of_measurement=MINUTES,
                          device_class=SensorDeviceClass.DURATION, state_class=MEASURE,
                          value_fn=_daily("totalSleepMin", digits=0)),
    NoopSensorDescription(key="sleep_efficiency", translation_key="sleep_efficiency",
                          native_unit_of_measurement=PERCENTAGE, state_class=MEASURE, icon="mdi:sleep",
                          value_fn=_daily("efficiency", scale=100, digits=0)),
    NoopSensorDescription(key="deep_sleep", translation_key="deep_sleep", native_unit_of_measurement=MINUTES,
                          device_class=SensorDeviceClass.DURATION, state_class=MEASURE,
                          value_fn=_daily("deepMin", digits=0)),
    NoopSensorDescription(key="rem_sleep", translation_key="rem_sleep", native_unit_of_measurement=MINUTES,
                          device_class=SensorDeviceClass.DURATION, state_class=MEASURE,
                          value_fn=_daily("remMin", digits=0)),
    NoopSensorDescription(key="light_sleep", translation_key="light_sleep", native_unit_of_measurement=MINUTES,
                          device_class=SensorDeviceClass.DURATION, state_class=MEASURE,
                          value_fn=_daily("lightMin", digits=0)),
    NoopSensorDescription(key="disturbances", translation_key="disturbances", state_class=MEASURE,
                          icon="mdi:sleep-off", value_fn=_daily("disturbances", digits=0)),
    NoopSensorDescription(key="respiratory_rate", translation_key="respiratory_rate",
                          native_unit_of_measurement="breaths/min", state_class=MEASURE, icon="mdi:lungs",
                          value_fn=_daily("respRateBpm")),
    NoopSensorDescription(key="spo2", translation_key="spo2", native_unit_of_measurement=PERCENTAGE,
                          state_class=MEASURE, icon="mdi:water-percent", value_fn=_daily("spo2Pct")),
    NoopSensorDescription(key="skin_temperature", translation_key="skin_temperature",
                          native_unit_of_measurement=UnitOfTemperature.CELSIUS, state_class=MEASURE,
                          icon="mdi:thermometer", value_fn=_daily("skinTempDevC", digits=2)),
    NoopSensorDescription(key="steps", translation_key="steps", native_unit_of_measurement="steps",
                          state_class=MEASURE, icon="mdi:shoe-print", value_fn=_daily("steps", digits=0)),
    NoopSensorDescription(key="active_energy", translation_key="active_energy",
                          native_unit_of_measurement=UnitOfEnergy.KILO_CALORIE, state_class=MEASURE,
                          icon="mdi:fire-circle", value_fn=_daily("activeKcalEst", digits=0)),
    NoopSensorDescription(key="last_sleep_start", translation_key="last_sleep_start",
                          device_class=SensorDeviceClass.TIMESTAMP,
                          value_fn=_sleep(lambda r: _ts(r["key"]["startTs"]))),
    NoopSensorDescription(key="last_sleep_end", translation_key="last_sleep_end",
                          device_class=SensorDeviceClass.TIMESTAMP,
                          value_fn=_sleep(lambda r: _ts(r["data"].get("endTs")))),
    NoopSensorDescription(key="last_sleep_efficiency", translation_key="last_sleep_efficiency",
                          native_unit_of_measurement=PERCENTAGE, icon="mdi:sleep",
                          value_fn=_sleep(lambda r: None if r["data"].get("efficiency") is None
                                          else round(r["data"]["efficiency"] * 100))),
    NoopSensorDescription(key="last_workout", translation_key="last_workout", icon="mdi:run",
                          value_fn=_last_workout),
)


def known_straps(runtime: NoopRuntime) -> set[Strap]:
    return {strap_for(src, dev) for src, dev, _ in map(parse_scope_key, runtime_rows(runtime))}


async def async_setup_entry(hass: HomeAssistant, entry: NoopConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    runtime = entry.runtime_data
    added: set[Strap] = set()

    @callback
    def add_new() -> None:
        new = sorted(known_straps(runtime) - added, key=lambda s: s.key)
        if not new:
            return
        added.update(new)
        async_add_entities(NoopSensor(runtime, strap, desc) for strap in new for desc in SENSORS)

    add_new()

    @callback
    def on_update(_changed: set[str]) -> None:
        add_new()

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_DATA_UPDATED, on_update))


class NoopSensor(SensorEntity):
    """One metric of one strap."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    entity_description: NoopSensorDescription

    def __init__(self, runtime: NoopRuntime, strap: Strap, description: NoopSensorDescription) -> None:
        self.entity_description = description
        self._runtime = runtime
        self._strap = strap
        self._attr_unique_id = f"{strap.key}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, strap.key)},
            name=f"NOOP {strap.label}",
            manufacturer="NOOP",
            model="WHOOP strap via NOOP",
        )
        self._refresh()

    def _refresh(self) -> None:
        result = self.entity_description.value_fn(self._runtime, self._strap)
        if result is None:
            self._attr_native_value = None
            self._attr_extra_state_attributes = {}
        else:
            self._attr_native_value, self._attr_extra_state_attributes = result

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_DATA_UPDATED, self._on_update))

    @callback
    def _on_update(self, changed: set[str]) -> None:
        for scope in changed:
            src, dev, _ = parse_scope_key(scope)
            if strap_for(src, dev) == self._strap:
                self._refresh()
                self.async_write_ha_state()
                return
