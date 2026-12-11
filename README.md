# NOOP for Home Assistant

Receive your WHOOP strap's daily scores, sleep sessions and workouts from the **NOOP** iPhone app into
Home Assistant, without WHOOP's cloud. NOOP sends the data one way, after each sync, to this
integration on your own Home Assistant; nothing is sent back to the phone except receipts.

It implements the receiver side of NOOP's self-hosted push protocol 1.0 (`docs/PUSH_PROTOCOL.md` in the
NOOP repository) for the `dailyMetric`, `sleepSession` and `workout` streams. The iPhone side needs a NOOP
build with self-hosted push for iOS (for example the `fjfuen/foop` fork, 12.1.6 or later).

## What you get

One Home Assistant device per phone (for example `NOOP WHOOP (3a34)`). NOOP keeps a re-added strap's history
under two ids (`my-whoop` and `whoop-<serial>`) and its screens combine them; this integration combines them
the same way, so you get one device with sensors:

| Sensor | Unit | Notes |
|---|---|---|
| Recovery | % | latest scored day; attribute `day` |
| Strain | | NOOP's 0–100 scale |
| HRV | ms | |
| Resting heart rate | bpm | |
| Sleep duration, Deep / REM / Light sleep | min | |
| Sleep efficiency | % | |
| Sleep disturbances, Respiratory rate, Blood oxygen, Skin temperature, Steps, Active energy | | when NOOP computes them |
| Last sleep start / end | timestamp | attributes: resting HR, HRV |
| Last sleep efficiency | % | |
| Last workout | sport | attributes: start, end, duration, strain, heart rate, energy, distance |

Daily sensors show the most recent day that has a value; the `day` attribute says which day that is.
History is kept by Home Assistant's recorder like any other sensor.

## Strap alarm (two-way, optional)

If you turn on **Let Home Assistant change the alarm** in NOOP (Settings → Experimental → Self-hosted push),
the WHOOP device also gets:

| Entity | What it does |
|---|---|
| Alarm (switch) | turns the strap alarm on or off |
| Alarm time (time) | the wake time |
| Alarm on Monday … Sunday (switches, under Configuration) | which days it rings; all on = every day |
| Next alarm (sensor) | when the strap will next buzz, as the phone last reported |

Changes made in the app show up here, and changes made here are applied by the phone, which arms the strap.
The phone checks in about every 5 minutes while the strap is connected, after each sync, and when you open
NOOP, so an edit here takes effect within a few minutes. Until then the entities carry
`waiting_for_phone: true` and Next alarm is unknown. If both sides change the alarm before the phone checks
in, the Home Assistant change wins. Days given their own wake time in the app keep it; they are listed in
Next alarm's `custom_times_set_in_app` attribute.

The alarm uses its own endpoint, `/api/noop_push/alarm`, with the same token. It is the only thing the phone
reads from Home Assistant.

## Install (HACS)

1. HACS → **⋮ → Custom repositories** → add `https://github.com/fjfuen/noop-homeassistant`, category
   **Integration**.
2. Install **NOOP (WHOOP strap, self-hosted)** and restart Home Assistant.
3. **Settings → Devices & services → Add integration → NOOP**. The dialog shows the **endpoint URL** and an
   **access token**. Copy both.
4. In NOOP on the iPhone: **Settings → Experimental → Self-hosted push** → paste the endpoint and token →
   **Save token** → **Test connection** → turn on **Push after each sync** → **Push now**.

Sensors appear after the first push. Every phone (for example yours and a partner's) uses the same
endpoint and token; each phone and strap gets its own device.

To see the token again or replace it: **Settings → Devices & services → NOOP → Configure**.

## Requirements and security

- Home Assistant must be reachable from the phone over **HTTPS** (Nabu Casa, or your own domain with a
  certificate). Plain `http://` works only to a private IP address such as `http://192.168.1.20:8123`,
  and then only on your home network.
- The endpoint (`/api/noop_push`) uses its own random access token, not a Home Assistant login, so the
  phone never holds a token that can control your home.
- Data is stored in Home Assistant's `.storage` folder and is removed when you delete the integration.

## How it works

The phone sends at most the last 14 days, and only days that changed since the last acknowledged push.
Each request replaces a window of days. The receiver applies a window only when all of its parts have
arrived, remembers every batch so retries are harmless, and acknowledges only after the data is saved.

## Development

```bash
pip install pytest-homeassistant-custom-component
python -m pytest -q
```

`custom_components/noop/receiver.py` is the protocol logic and has no Home Assistant imports.
