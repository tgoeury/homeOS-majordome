"""
homeos-majordome — majordome/schedule.py
Horaires des services (contrat §C3) : à partir de l'état voulu, de l'horaire
(.schedule) et d'une éventuelle commande manuelle (.manual), dit si un service
doit tourner maintenant et quand cela changera. Module pur : ni fichier, ni Docker.

Les bornes sont converties en UTC avant toute comparaison : deux dates du même
fuseau se comparent en heure murale, ce qui serait faux les nuits de changement d'heure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

_HOUR_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True)
class Schedule:
    days: tuple[int, ...]       # jours ISO : 1 = lundi … 7 = dimanche
    start: time
    end: time                   # avant start : la plage passe minuit


@dataclass(frozen=True)
class Manual:
    state: str                  # up | down
    at: datetime
    until: datetime | None      # None : up jusqu'à l'arrêt, down jusqu'à la prochaine plage


@dataclass(frozen=True)
class Decision:
    state: str                  # up | down
    reason: str                 # desired | schedule | manual
    next_change: datetime | None


def _hour(doc: dict, key: str) -> time:
    value = doc.get(key)
    m = _HOUR_RE.match(value) if isinstance(value, str) else None
    if not m:
        raise ValueError(f"horaire : {key} doit être une heure entre guillemets, « HH:MM » (reçu : {value!r})")
    return time(int(m.group(1)), int(m.group(2)))


def parse_schedule(doc) -> Schedule:
    if not isinstance(doc, dict):
        raise ValueError("horaire : days, start et end attendus")
    unknown = set(doc) - {"days", "start", "end"}
    if unknown:
        raise ValueError(f"horaire : clé inconnue {', '.join(sorted(map(str, unknown)))}")
    days = doc.get("days")
    if not isinstance(days, list) or not days or not all(type(d) is int and 1 <= d <= 7 for d in days):
        raise ValueError("horaire : days doit être une liste non vide de jours, de 1 (lundi) à 7 (dimanche)")
    start, end = _hour(doc, "start"), _hour(doc, "end")
    if start == end:
        raise ValueError("horaire : start et end doivent être différents")
    return Schedule(tuple(sorted(set(days))), start, end)


def _instant(value, key: str) -> datetime:
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"commande manuelle : {key} n'est pas une date ISO ({value!r})") from None
    if moment.tzinfo is None:
        raise ValueError(f"commande manuelle : {key} sans fuseau horaire ({value!r})")
    return moment.astimezone(timezone.utc)


def parse_manual(doc) -> Manual:
    if not isinstance(doc, dict) or doc.get("state") not in ("up", "down"):
        raise ValueError("commande manuelle : state doit être up ou down")
    until = doc.get("until")
    return Manual(doc["state"], _instant(doc.get("at"), "at"),
                  None if until is None else _instant(until, "until"))


def _window(s: Schedule, day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """Plage commencée ce jour-là, en UTC."""
    end_day = day if s.end > s.start else day + timedelta(days=1)
    return (datetime.combine(day, s.start, tz).astimezone(timezone.utc),
            datetime.combine(end_day, s.end, tz).astimezone(timezone.utc))


def window_at(s: Schedule, now: datetime, tz: ZoneInfo) -> tuple[datetime, datetime] | None:
    """Plage en cours, ou None. Celle d'hier compte si elle passe minuit."""
    today = now.astimezone(tz).date()
    for day in (today - timedelta(days=1), today):
        if day.isoweekday() in s.days:
            start, end = _window(s, day, tz)
            if start <= now < end:
                return start, end
    return None


def next_start(s: Schedule, now: datetime, tz: ZoneInfo) -> datetime:
    """Début de la prochaine plage, strictement après `now`."""
    today = now.astimezone(tz).date()
    for offset in range(9):
        day = today + timedelta(days=offset)
        if day.isoweekday() in s.days:
            start, _ = _window(s, day, tz)
            if start > now:
                return start
    raise ValueError("horaire : aucune plage à venir")      # impossible : days n'est jamais vide


def decide(desired: str, sched: Schedule | None, manual: Manual | None,
           now: datetime, tz: ZoneInfo) -> Decision:
    if manual is not None:
        until = manual.until
        if until is None and manual.state == "down" and sched is not None:
            until = next_start(sched, manual.at, tz)
        if until is None or now < until:
            return Decision(manual.state, "manual", until)
    if sched is None:
        return Decision("up" if desired == "up" else "down", "desired", None)
    window = window_at(sched, now, tz)
    if window:
        return Decision("up", "schedule", window[1])
    return Decision("down", "schedule", next_start(sched, now, tz))
