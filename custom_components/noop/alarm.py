"""Two-way strap-alarm sync between Home Assistant and the NOOP app (fork extension, not protocol 1.0).

Home Assistant holds one alarm document per phone (``sourceId``) with a revision counter. The phone
checks in with what it has and the revision it last saw:

* never seen before            -> the phone's alarm becomes revision 1;
* the phone changed it locally and its base revision is current -> the phone's alarm becomes the next
  revision (an edit made in the app reaches Home Assistant);
* otherwise                     -> Home Assistant's document stands and the phone applies it. That
  includes a conflict, where both sides changed since the last sync: an edit made in Home Assistant is
  an explicit remote instruction, so it wins.

The phone confirms by checking in again with the new revision, which records it as applied.
Weekdays are Calendar numbers, 1 = Sunday ... 7 = Saturday; an empty list means every day.
"""

from __future__ import annotations

import time
from http import HTTPStatus
from typing import Any

from .receiver import ProtocolError, _UUID_RE

MAX_BODY = 8 * 1024


def _bad(code: str = "invalid_alarm") -> ProtocolError:
    return ProtocolError(HTTPStatus.UNPROCESSABLE_ENTITY, code)


def normalize_weekdays(days: Any) -> list[int]:
    if not isinstance(days, list) or not all(isinstance(d, int) and not isinstance(d, bool) for d in days):
        raise _bad()
    clean = sorted(set(days))
    if any(d < 1 or d > 7 for d in clean):
        raise _bad()
    return [] if len(clean) == 7 else clean


def validate_alarm(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _bad()
    enabled, minutes = raw.get("enabled"), raw.get("minutes")
    if not isinstance(enabled, bool):
        raise _bad()
    if not isinstance(minutes, int) or isinstance(minutes, bool) or not 0 <= minutes < 24 * 60:
        raise _bad()
    return {"enabled": enabled, "minutes": minutes, "weekdays": normalize_weekdays(raw.get("weekdays", []))}


def _opt_int(value: Any) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise _bad()
    return value


def _overrides(raw: Any) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _bad()
    out: dict[str, int] = {}
    for day, minutes in raw.items():
        if day not in {str(d) for d in range(1, 8)}:
            raise _bad()
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 0 <= minutes < 24 * 60:
            raise _bad()
        out[day] = minutes
    return out


class AlarmBook:
    """All phones' alarm documents. ``state`` is the JSON-serialisable store payload."""

    def __init__(self, state: dict[str, Any] | None) -> None:
        self.state: dict[str, Any] = state if isinstance(state, dict) else {"phones": {}}
        self.state.setdefault("phones", {})

    @property
    def phones(self) -> dict[str, dict[str, Any]]:
        return self.state["phones"]

    def sync(self, body: Any, now: float | None = None) -> dict[str, Any]:
        """Handle one phone check-in; returns the response body. Raises ProtocolError on bad input."""
        if not isinstance(body, dict):
            raise _bad()
        source = body.get("sourceId")
        if not isinstance(source, str) or not _UUID_RE.match(source):
            raise _bad("invalid_source")
        base = body.get("baseRevision")
        if not isinstance(base, int) or isinstance(base, bool) or base < 0:
            raise _bad()
        changed = body.get("localChanged")
        if not isinstance(changed, bool):
            raise _bad()
        alarm = validate_alarm(body.get("alarm"))
        next_fire = _opt_int(body.get("nextFireTs"))
        overrides = _overrides(body.get("overrides"))
        now = time.time() if now is None else now

        phone = self.phones.get(source)
        if phone is None:
            phone = {"revision": 1, "alarm": alarm, "origin": "phone", "appliedRevision": 1}
            self.phones[source] = phone
        elif base == phone["revision"]:
            if alarm == phone["alarm"]:
                phone["appliedRevision"] = base
            elif changed:
                phone["revision"] += 1
                phone["alarm"] = alarm
                phone["origin"] = "phone"
                phone["appliedRevision"] = phone["revision"]
            # else: the phone runs something else without having changed it (an apply that did not take);
            # the document stands and is handed back again.
        # The phone reports what is actually armed; only meaningful once it runs the current revision.
        if phone["appliedRevision"] == phone["revision"]:
            phone["nextFireTs"] = next_fire
            phone["overrides"] = overrides
        phone["lastSeen"] = now
        return {"revision": phone["revision"], "alarm": dict(phone["alarm"])}

    def edit(self, source: str, **changes: Any) -> dict[str, Any]:
        """An edit made in Home Assistant. Returns the new alarm."""
        phone = self.phones[source]
        alarm = dict(phone["alarm"])
        alarm.update(changes)
        alarm = validate_alarm(alarm)
        if alarm != phone["alarm"]:
            phone["alarm"] = alarm
            phone["revision"] += 1
            phone["origin"] = "home_assistant"
        return alarm

    def pending(self, source: str) -> bool:
        phone = self.phones[source]
        return phone.get("appliedRevision") != phone["revision"]
