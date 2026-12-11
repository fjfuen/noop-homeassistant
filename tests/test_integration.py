"""Home Assistant tests: config flow, the protocol endpoint, and sensors."""

from __future__ import annotations

import gzip
import json
import uuid

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.noop.const import API_PATH, CONF_TOKEN, DOMAIN
import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/ in every test of this module."""
    yield

TOKEN = "test-token-123"
SRC = "3a3486dd-5030-4e17-a00d-a781399890f9"
HDR = {"Authorization": f"Bearer {TOKEN}", "NOOP-Push-Accept-Version": "1.0"}
POST_HDR = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/x-ndjson; charset=utf-8"}


def batch(stream, records, start, end, device="whoop-4C0810001-noop", source=SRC):
    selector = "day" if stream == "dailyMetric" else "startTs"
    header = {"type": "batch", "protocolVersion": "1.0", "batchId": str(uuid.uuid4()), "sourceId": source,
              "deviceId": device, "stream": stream, "delivery": "replace_window", "recordCount": len(records),
              "startCursor": None, "endCursor": None,
              "window": {"replacementId": str(uuid.uuid4()), "selector": selector, "startInclusive": start,
                         "endExclusive": end, "part": 1, "parts": 1}}
    lines = [header] + [{"type": "record", **r} for r in records]
    return ("\n".join(json.dumps(x) for x in lines) + "\n").encode(), header


async def setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_TOKEN: TOKEN}, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow_creates_single_entry_with_token(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    token = result["description_placeholders"]["token"]
    assert len(token) >= 40
    assert result["description_placeholders"]["url"].endswith(API_PATH)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_TOKEN: token}
    again = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert again["type"] is FlowResultType.ABORT


async def test_endpoint_auth_and_capabilities(hass: HomeAssistant, hass_client_no_auth) -> None:
    await setup(hass)
    client = await hass_client_no_auth()
    resp = await client.get(API_PATH, headers={"NOOP-Push-Accept-Version": "1.0"})
    assert resp.status == 401
    resp = await client.get(API_PATH, headers={**HDR, "Authorization": "Bearer wrong"})
    assert resp.status == 401
    resp = await client.get(API_PATH, headers={**HDR, "NOOP-Push-Accept-Version": "2.0"})
    assert resp.status == 406
    assert (await resp.json())["code"] == "unsupported_version"
    resp = await client.get(API_PATH, headers=HDR)
    assert resp.status == 200
    caps = await resp.json()
    assert caps["streams"] == ["dailyMetric", "sleepSession", "workout"]


async def test_push_creates_sensors_and_updates_them(hass: HomeAssistant, hass_client_no_auth) -> None:
    await setup(hass)
    client = await hass_client_no_auth()
    body, header = batch("dailyMetric", [
        {"key": {"day": "2026-12-09"}, "data": {"recovery": 55.0, "avgHrv": 41.25, "efficiency": 0.9,
                                                 "totalSleepMin": 412.0, "restingHr": 52}},
        {"key": {"day": "2026-12-10"}, "data": {"recovery": 72.4, "strain": 38.96}},
    ], "2026-12-01", "2026-12-11")
    resp = await client.post(API_PATH, data=body, headers=POST_HDR)
    assert resp.status == 200, await resp.text()
    ack = await resp.json()
    assert ack == {"protocolVersion": "1.0", "batchId": header["batchId"], "stream": "dailyMetric",
                   "deviceId": "whoop-4C0810001-noop", "endCursor": None, "acceptedRows": 2, "status": "accepted"}
    await hass.async_block_till_done()

    recovery = hass.states.get("sensor.noop_whoop_3a34_recovery")
    assert recovery is not None, sorted(hass.states.async_entity_ids("sensor"))
    assert recovery.state == "72"
    assert recovery.attributes["day"] == "2026-12-10"
    hrv = hass.states.get("sensor.noop_whoop_3a34_hrv")
    assert hrv.state == "41.2" or hrv.state == "41.3"
    assert hass.states.get("sensor.noop_whoop_3a34_sleep_efficiency").state == "90"

    # Gzip works, and a newer push for the same day replaces the value.
    body2, _ = batch("dailyMetric", [{"key": {"day": "2026-12-10"}, "data": {"recovery": 80.0}}],
                     "2026-12-10", "2026-12-11")
    resp = await client.post(API_PATH, data=gzip.compress(body2), headers={**POST_HDR, "Content-Encoding": "gzip"})
    assert resp.status == 200
    await hass.async_block_till_done()
    assert hass.states.get("sensor.noop_whoop_3a34_recovery").state == "80"

    # Sleep and workout sensors.
    body3, _ = batch("sleepSession", [{"key": {"startTs": 1796869000},
                                       "data": {"endTs": 1796893000, "userEdited": False, "efficiency": 0.94}}],
                     1796796000, 1796968800)
    assert (await client.post(API_PATH, data=body3, headers=POST_HDR)).status == 200
    body4, _ = batch("workout", [{"key": {"startTs": 1796800000, "sport": "Running"},
                                  "data": {"endTs": 1796803600, "source": "noop", "durationS": 3600.0}}],
                     1796796000, 1796968800)
    assert (await client.post(API_PATH, data=body4, headers=POST_HDR)).status == 200
    await hass.async_block_till_done()
    assert hass.states.get("sensor.noop_whoop_3a34_last_sleep_end").state == "2026-12-10T08:56:40+00:00"
    workout = hass.states.get("sensor.noop_whoop_3a34_last_workout")
    assert workout.state == "Running"
    assert workout.attributes["duration_min"] == 60.0


async def test_rejections_return_protocol_error_bodies(hass: HomeAssistant, hass_client_no_auth) -> None:
    await setup(hass)
    client = await hass_client_no_auth()
    body, _ = batch("hrSample", [], 0, 1)
    resp = await client.post(API_PATH, data=body, headers=POST_HDR)
    assert resp.status == 422
    assert await resp.json() == {"type": "error", "protocolVersion": "1.0", "code": "unsupported_stream"}
    resp = await client.post(API_PATH, data=b"{}", headers={**POST_HDR, "Content-Type": "application/json"})
    assert resp.status == 415


async def test_data_survives_reload(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await setup(hass)
    client = await hass_client_no_auth()
    body, _ = batch("dailyMetric", [{"key": {"day": "2026-12-10"}, "data": {"recovery": 66.0}}],
                    "2026-12-10", "2026-12-11")
    assert (await client.post(API_PATH, data=body, headers=POST_HDR)).status == 200
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.noop_whoop_3a34_recovery").state == "66"
    # A retry of the same batch after reload returns the same acknowledgement.
    resp = await client.post(API_PATH, data=body, headers=POST_HDR)
    assert resp.status == 200


async def test_whoop_ids_from_one_phone_are_one_device(hass: HomeAssistant, hass_client_no_auth) -> None:
    """The app keeps scores under my-whoop(-noop) and a re-added strap's live data under whoop-<serial>;
    both are one strap. Devices left by 0.1.0's per-id split are removed."""
    from homeassistant.helpers import device_registry as dr

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_TOKEN: TOKEN}, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    for old in ("my-whoop", "whoop-4C0810001"):
        registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{SRC}_{old}")})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert dr.async_entries_for_config_entry(registry, entry.entry_id) == []

    client = await hass_client_no_auth()
    pushes = [
        batch("dailyMetric", [{"key": {"day": "2026-12-08"}, "data": {"strain": 39.0}}],
              "2026-11-27", "2026-12-11", device="whoop-4C0810001-noop"),
        batch("dailyMetric", [{"key": {"day": "2026-12-10"}, "data": {"strain": 43.5, "recovery": 37.0}}],
              "2026-11-27", "2026-12-11", device="my-whoop-noop"),
        batch("sleepSession", [{"key": {"startTs": 1796535360}, "data": {"endTs": 1796560320, "userEdited": False}}],
              1795672800, 1796968800, device="whoop-4C0810001-noop"),
        batch("sleepSession", [{"key": {"startTs": 1796881080}, "data": {"endTs": 1796905260, "userEdited": False,
                                                                        "efficiency": 0.95}}],
              1795672800, 1796968800, device="my-whoop-noop"),
        batch("workout", [{"key": {"startTs": 1796500000, "sport": "Row machine"},
                           "data": {"endTs": 1796502000, "source": "noop"}}],
              1795672800, 1796968800, device="whoop-4C0810001"),
    ]
    for body, _ in pushes:
        assert (await client.post(API_PATH, data=body, headers=POST_HDR)).status == 200
    await hass.async_block_till_done()

    devices = dr.async_entries_for_config_entry(registry, entry.entry_id)
    assert [d.name for d in devices] == [f"NOOP WHOOP ({SRC[:4]})"]
    assert hass.states.get("sensor.noop_whoop_3a34_strain").state == "43.5"
    assert hass.states.get("sensor.noop_whoop_3a34_recovery").state == "37"
    assert hass.states.get("sensor.noop_whoop_3a34_last_sleep_end").state == "2026-12-10T12:21:00+00:00"
    assert hass.states.get("sensor.noop_whoop_3a34_last_sleep_efficiency").state == "95"
    assert hass.states.get("sensor.noop_whoop_3a34_last_workout").state == "Row machine"
