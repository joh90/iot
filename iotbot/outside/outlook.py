"""0-6 h rain outlook and laundry drying (Phase 11), hour by hour, pure code.

Inputs: Open-Meteo's model forecast for a fixed point at Singapore's centre (the owner's choice:
nothing about home leaves the bot; the models' grid is 9-25 km anyway), NEA's 2 h area text and
24 h region text, and the radar nowcast for the first hour. Day one is a rough blend (max of the
sources, the research's "safe and explainable" start); the logs let us calibrate it later.

ELI5: the radar is looking out of the window, the models are the TV weather forecast, and NEA's
text is the forecaster's own words. For each hour we take the most worried of them.

Drying (exposed window poles): an evaporation rate from temperature, humidity, wind and sun
(drycloth's formula, notes/drying.md 5.1), with rain as a veto, not just a lower score.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
SG_CENTRE = (1.35, 103.82)
HOURS = 6
FRESH_S = 1800
STALE_MAX_S = 6 * 3600
TIMEOUT_S = 5.0
FIELDS = ("precipitation_probability", "precipitation", "temperature_2m", "relative_humidity_2m",
          "wind_speed_10m", "shortwave_radiation")

# NEA text -> rough % (research outlook.md, the single starting table; replace after calibration).
# First match wins: longer phrases first ("partly cloudy" before "cloudy")
NEA_PCT = (
    ("heavy thundery", 75), ("thundery", 65), ("moderate rain", 60), ("heavy rain", 70), ("heavy showers", 70),
    ("passing showers", 45), ("light showers", 45), ("light rain", 45), ("showers", 60), ("rain", 55),
    ("partly cloudy", 5), ("cloudy", 15), ("windy", 15), ("overcast", 15), ("fair", 5), ("hazy", 5),
    ("mist", 5), ("sunny", 5),
)

RAIN_VETO = 50          # exposed poles: this chance or more in an hour = "rain"
RAIN_WORRY = 30
DAY = (7, 19)           # hours that can dry at all; outside = "night"


@dataclass(frozen=True, slots=True)
class HourOut:
    start: datetime
    rain_pct: int | None   # None = no source had this hour
    drying: str            # good | fair | slow | rain | night
    score: int             # 0..100 drying potential (before the rain veto)


def nea_pct(text: str | None) -> int | None:
    t = (text or "").lower()
    for word, pct in NEA_PCT:
        if word in t:
            return pct
    return None


def bh(t: float) -> float:
    """Saturation humidity ratio (kg/kg) at t degC (drycloth's polynomial)."""
    return (2e-6 * t ** 4 + 2e-4 * t ** 3 + 0.0095 * t ** 2 + 0.337 * t + 4.9034) / 1000


def drying_score(temp_c: float, rh: float, wind_kmh: float, ghi: float) -> int:
    """0..100: evaporation for an exposed line; 1.0 mm/h ~ the best realistic Singapore hour."""
    wind_ms = max(0.0, wind_kmh) / 3.6
    air = (25 + 19 * 0.5 * wind_ms) * bh(temp_c) * max(1 - rh / 100, 0)
    sun = 0.25 * max(ghi, 0.0) / 2.45e6 * 3600
    return max(0, min(100, round(100 * (air + sun))))


def drying_label(score: int, rain_pct: int, hour: int, ghi: float) -> str:
    if rain_pct >= RAIN_VETO:
        return "rain"
    if not DAY[0] <= hour < DAY[1] and ghi < 20:
        return "night"
    if score >= 55:
        return "good"
    if score >= 30:
        return "fair"
    return "slow"


class OpenMeteo:
    """Hourly model forecast for SG_CENTRE: keyless, cached, stale on failure (like NeaClient)."""

    def __init__(self, http: httpx.AsyncClient | None = None, clock: Callable[[], float] = time.time):
        self.http = http or httpx.AsyncClient(timeout=TIMEOUT_S, headers={"User-Agent": "iotbot (home use)"})
        self._clock = clock
        self._data: dict[str, Any] | None = None
        self._at = 0.0
        self._failed = 0.0
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self.http.aclose()

    async def hourly(self) -> tuple[dict[str, list[Any]] | None, float]:
        """(hourly arrays, fetched at) or (None, 0) when nothing usable."""
        async with self._lock:
            now = self._clock()
            if self._data is not None and now - self._at < FRESH_S:
                return self._data, self._at
            if now - self._failed >= 60:
                try:
                    params = {"latitude": SG_CENTRE[0], "longitude": SG_CENTRE[1], "hourly": ",".join(FIELDS),
                              "timezone": "Asia/Singapore", "forecast_hours": 12}
                    async with asyncio.timeout(TIMEOUT_S):
                        r = await self.http.get(OPEN_METEO, params=params)
                    r.raise_for_status()
                    h = r.json()["hourly"]
                    if not isinstance(h, dict) or not isinstance(h.get("time"), list) or not all(isinstance(h.get(k), list) and len(h[k]) == len(h["time"]) for k in FIELDS):
                        raise ValueError("missing fields")
                    self._data, self._at = h, self._clock()
                    return h, self._at
                except (httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError) as e:
                    logger.info("Open-Meteo failed: %s", e or e.__class__.__name__)
                    self._failed = now
            if self._data is not None and now - self._at <= STALE_MAX_S:
                return self._data, self._at
            return None, 0.0


def blend(now: datetime, om: dict[str, list[Any]] | None, nea2h: str | None,
          nea24: list[tuple[datetime, datetime, str]], radar60: float | None) -> list[HourOut]:
    """HOURS hourly blocks starting at the current hour. Each hour's chance = the max of: the model
    (max of the hour and its neighbours: convection timing is +-1-2 h), NEA's 2 h text (first two
    hours), NEA's 24 h text for the period, and the radar (first hour).

    Open-Meteo's precipitation_probability and shortwave_radiation describe the PRECEDING hour, so
    the block T..T+1 takes them from the row stamped T+1; temperature, humidity and wind are
    instantaneous and come from row T."""
    start = now.replace(minute=0, second=0, microsecond=0)
    rows: dict[datetime, dict[str, Any]] = {}
    if om:
        for i, t in enumerate(om["time"]):
            try:
                at = datetime.fromisoformat(t).replace(tzinfo=now.tzinfo)
            except (TypeError, ValueError):
                continue
            rows[at] = {k: om[k][i] for k in FIELDS}

    def ending(at: datetime, field: str) -> Any:
        return rows.get(at + timedelta(hours=1), {}).get(field)        # the value for the hour at..at+1

    out = []
    p2 = nea_pct(nea2h)
    for k in range(HOURS):
        at = start + timedelta(hours=k)
        srcs: list[int] = []
        near = [ending(at + timedelta(hours=d), "precipitation_probability") for d in (-1, 0, 1)]
        vals = [v for v in near if isinstance(v, (int, float))]
        if vals:
            srcs.append(round(max(vals)))
        if p2 is not None and k < 2:
            srcs.append(p2)
        for s0, e0, text in nea24:
            if s0 <= at < e0 and (p := nea_pct(text)) is not None:
                srcs.append(p)
        if radar60 is not None and k == 0:
            srcs.append(round(100 * radar60))
        pct = max(srcs) if srcs else None
        r = rows.get(at) or {}
        temp, rh, wind = (r.get(x) for x in ("temperature_2m", "relative_humidity_2m", "wind_speed_10m"))
        ghi = ending(at, "shortwave_radiation")
        if all(isinstance(v, (int, float)) for v in (temp, rh, wind, ghi)):
            score = drying_score(temp, rh, wind, ghi)
            label = drying_label(score, pct or 0, at.hour, ghi)
        else:
            score, label = 0, "rain" if (pct or 0) >= RAIN_VETO else "-"
        out.append(HourOut(at, pct, label, score))
    return out


def laundry_line(hours: list[HourOut], raining_now: bool, eta_min: int | None, now: datetime | None = None) -> str:
    """One line for the caption: when to hang and when to bring it in (exposed poles)."""
    if not hours:
        return "Laundry: no outlook right now."
    if raining_now:
        return "Laundry: raining at home now, keep it in."
    if eta_min is not None and eta_min <= 30:
        return f"Laundry: rain may reach home in ~{eta_min} min, bring it in."
    now = now or hours[0].start
    if len(hours) > 1 and hours[0].start + timedelta(hours=1) - now < timedelta(minutes=30):
        hours = hours[1:]                                  # under 30 min left in this hour: start from the next
    if all(h.drying == "-" for h in hours):
        return "Laundry: no drying outlook right now (models not available)."

    def at(h: HourOut) -> str:
        return "now" if h.start <= now else f"{h.start:%H:%M}"

    if hours[0].drying == "night":
        day = next((h for h in hours if h.drying != "night"), None)
        if day is None:
            return "Laundry: night, almost no drying until the morning."
        if day.drying == "rain":
            return f"Laundry: night now; rain likely from {day.start:%H:%M} ({day.rain_pct}%)."
        if day.drying == "-":
            return "Laundry: night now; no drying outlook for the morning yet."
        after = hours[hours.index(day):]
        good = next((h for h in after if h.drying in ("good", "fair")), None)
        rain = next((h for h in after if h.drying == "rain"), None)
        if good is not None and (rain is None or good.start < rain.start):
            return f"Laundry: night now; {good.drying} drying from {good.start:%H:%M}."
        return f"Laundry: night now; slow drying from {day.start:%H:%M} (humid)."
    good = [h for h in hours if h.drying in ("good", "fair")]
    if not good:
        rain = next((h for h in hours if h.drying == "rain"), None)
        if rain is not None:
            return f"Laundry: not a hanging time, rain likely from {at(rain)} ({rain.rain_pct}%)."
        if hours[0].drying == "slow":
            run = 1
            while run < len(hours) and hours[run].drying == "slow":
                run += 1
            if run == len(hours):
                return f"Laundry: slow drying for the next {run} h (humid)."
            end = hours[run - 1].start + timedelta(hours=1)
            then = ", then night" if hours[run].drying == "night" else ""
            return f"Laundry: slow drying until {end:%H:%M} (humid){then}."
        return "Laundry: almost no drying in the next few hours."
    first = good[0]
    run = [first]
    for h in hours[hours.index(first) + 1:]:
        if h.drying not in ("good", "fair"):
            break
        run.append(h)
    end = run[-1].start + timedelta(hours=1)
    words = "good" if any(h.drying == "good" for h in run) else "fair"
    line = f"Laundry: {words} from {at(first)} to {end:%H:%M}"
    rain = next((h for h in hours[hours.index(first):] if h.drying == "rain"), None)
    if rain is not None:
        bring = rain.start - timedelta(minutes=15)
        if bring <= now:
            line += f", bring it in now (rain {rain.rain_pct}% from {at(rain)})"
        else:
            line += f", bring in by {bring:%H:%M} (rain {rain.rain_pct}% from {rain.start:%H:%M})"
    worry = [h.rain_pct for h in run if h.rain_pct is not None and h.rain_pct >= RAIN_WORRY]
    if worry and rain is None:
        line += f", rain worry {max(worry)}%"
    return line + "."
