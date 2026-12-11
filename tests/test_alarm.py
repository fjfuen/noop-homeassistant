"""Two-way alarm sync: the pure rules, then the endpoint and entities inside Home Assistant."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.noop.alarm import AlarmBook
from custom_components.noop.const import ALARM_PATH, CONF_TOKEN, DOMAIN
from custom_components.noop.receiver import ProtocolError

SRC = "3a3486dd-5030-4e17-a00d-a781399890f9"
SEVEN = {"enabled": True, "minutes": 420, "weekdays": [2, 3, 4, 5, 6]}
HDR = {"Authorization": "Bearer tok", "Content-Type": "application/json"}


def checkin(base=0, changed=False, alarm=SEVEN, next_fire=None, overrides=None):
    return {"sourceId": SRC, "baseRevision": base, "localChanged": changed, "alarm": alarm,
            "nextFireTs": next_fire, "overrides": overrides or {}}


def test_first_checkin_adopts_phone_alarm():
    book = AlarmBook(None)
    assert book.sync(checkin(changed=True), now=1) == {"revision": 1, "alarm": SEVEN}
    assert not book.pending(SRC)


def test_home_assistant_edit_reaches_phone_and_is_confirmed():
    book = AlarmBook(None)
    book.sync(checkin(changed=True, next_fire=100))
    book.edit(SRC, minutes=390)
    assert book.pending(SRC)
    resp = book.sync(checkin(base=1, next_fire=100))
    assert resp == {"revision": 2, "alarm": {**SEVEN, "minutes": 390}}
    assert book.pending(SRC)
    assert book.phones[SRC]["nextFireTs"] == 100  # stale report not taken while pending
    book.sync(checkin(base=2, alarm=resp["alarm"], next_fire=200))
    assert not book.pending(SRC)
    assert book.phones[SRC]["nextFireTs"] == 200


def test_app_edit_reaches_home_assistant():
    book = AlarmBook(None)
    book.sync(checkin(changed=True))
    off = {**SEVEN, "enabled": False}
    assert book.sync(checkin(base=1, changed=True, alarm=off)) == {"revision": 2, "alarm": off}
    assert book.phones[SRC]["origin"] == "phone"


def test_conflict_home_assistant_wins():
    book = AlarmBook(None)
    book.sync(checkin(changed=True))
    book.edit(SRC, minutes=360)
    resp = book.sync(checkin(base=1, changed=True, alarm={**SEVEN, "minutes": 480}))
    assert resp["alarm"]["minutes"] == 360 and resp["revision"] == 2


def test_noop_edit_and_weekday_normalisation():
    book = AlarmBook(None)
    book.sync(checkin(changed=True))
    book.edit(SRC, minutes=420)
    assert book.phones[SRC]["revision"] == 1
    book.edit(SRC, weekdays=[1, 2, 3, 4, 5, 6, 7])
    assert book.phones[SRC]["alarm"]["weekdays"] == []


@pytest.mark.parametrize("bad", [
    {"enabled": "yes", "minutes": 1},
    {"enabled": True, "minutes": 1440},
    {"enabled": True, "minutes": 5, "weekdays": [0]},
    {"enabled": True, "minutes": 5, "weekdays": [True]},
])
def test_invalid_alarm_rejected(bad):
    with pytest.raises(ProtocolError):
        AlarmBook(None).sync(checkin(changed=True, alarm=bad))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


async def test_endpoint_and_entities(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_TOKEN: "tok"}, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = await hass_client_no_auth()

    assert (await client.post(ALARM_PATH, json=checkin(), headers={"Content-Type": "application/json"})).status == 401
    resp = await client.post(ALARM_PATH, json=checkin(changed=True, next_fire=1796983200,
                                                       overrides={"7": 540}), headers=HDR)
    assert resp.status == 200
    assert await resp.json() == {"revision": 1, "alarm": SEVEN}
    await hass.async_block_till_done()

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [d.name for d in devices] == ["NOOP WHOOP (3a34)"]
    assert hass.states.get("switch.noop_whoop_3a34_alarm").state == "on"
    assert hass.states.get("time.noop_whoop_3a34_alarm_time").state == "07:00:00"
    assert hass.states.get("switch.noop_whoop_3a34_alarm_on_monday").state == "on"
    assert hass.states.get("switch.noop_whoop_3a34_alarm_on_sunday").state == "off"
    nxt = hass.states.get("sensor.noop_whoop_3a34_next_alarm")
    assert nxt.state == "2026-12-11T10:00:00+00:00"
    assert nxt.attributes["custom_times_set_in_app"] == {"saturday": "09:00"}

    await hass.services.async_call("time", "set_value", {"entity_id": "time.noop_whoop_3a34_alarm_time",
                                                         "time": "06:15:00"}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.noop_whoop_3a34_alarm_on_sunday"},
                                   blocking=True)
    assert hass.states.get("time.noop_whoop_3a34_alarm_time").state == "06:15:00"
    assert hass.states.get("switch.noop_whoop_3a34_alarm").attributes["waiting_for_phone"] is True
    assert hass.states.get("sensor.noop_whoop_3a34_next_alarm").state == "unknown"

    resp = await client.post(ALARM_PATH, json=checkin(base=1), headers=HDR)
    body = await resp.json()
    assert body == {"revision": 3, "alarm": {"enabled": True, "minutes": 375, "weekdays": [1, 2, 3, 4, 5, 6]}}
    await client.post(ALARM_PATH, json=checkin(base=3, alarm=body["alarm"], next_fire=1796991300), headers=HDR)
    await hass.async_block_till_done()
    assert hass.states.get("switch.noop_whoop_3a34_alarm").attributes["waiting_for_phone"] is False
    assert hass.states.get("sensor.noop_whoop_3a34_next_alarm").state == "2026-12-11T12:15:00+00:00"

    for _, name in [(2, "monday"), (3, "tuesday"), (4, "wednesday"), (5, "thursday"), (6, "friday"), (1, "sunday")][:-1]:
        await hass.services.async_call("switch", "turn_off", {"entity_id": f"switch.noop_whoop_3a34_alarm_on_{name}"},
                                       blocking=True)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("switch", "turn_off",
                                       {"entity_id": "switch.noop_whoop_3a34_alarm_on_sunday"}, blocking=True)

    # Survives a reload.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("switch.noop_whoop_3a34_alarm_on_sunday").state == "on"
    assert hass.states.get("switch.noop_whoop_3a34_alarm_on_monday").state == "off"
