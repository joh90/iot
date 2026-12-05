"""/rain (Phase 11): records the NEA radar every 5 min and builds the rain card on request.

The recorder keeps the last hour of decoded frames in memory, runs the nowcast for home as each
frame arrives (the slow part on a Pi 3: ~3.5 s), saves the PNG to state/radar/ (one folder per day,
packed into a zip after midnight, 30 days kept) and logs a summary row per frame to
logs/radar-YYYY-MM.jsonl: what the calibration needs, kept long after the frames are pruned.

A card is the map (last hour + 60 min forecast, 6 h strip) and a caption whose every number comes
from code. If the radar is missing the caption still goes out, saying so.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import subprocess
import time
import zipfile
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np

from iotbot.outside import calibrate, nowcast, outlook, radar, rainmap
from iotbot.outside.nea import NeaClient, NeaError
from iotbot.outside.weather import COMPASS, Outside, Unclear, km
from iotbot.store import JsonlLog

logger = logging.getLogger(__name__)

FEED = "weather-radar-images/70km"
STEP_S = 300
POLL_AT_S = (90, 180, 360)         # after each nominal 5-min time: NEA writes the frame around then
KEEP_FRAMES = 13                   # the last hour, inclusive
NOWCAST_FRAMES = 7
KEEP_DAYS = 30
CARD_REUSE_S = 60
STALE_S = 20 * 60                  # older radar: say how old it is
IMAGE_TIMEOUT_S = 10.0
MAX_IMAGE_BYTES = 1_000_000
IMAGE_HOSTS = (".amazonaws.com", ".data.gov.sg")   # where data.gov.sg's presigned frame URLs point
GAP_FILL_S = 30 * 60
WINDOW_S = 60 * 60                 # the GIF's "last hour": frames older than this behind the newest are left out
CREDIT = ("Data: data.gov.sg (Singapore Open Data Licence), Open-Meteo.com (CC BY 4.0); "
          "map (c) OpenStreetMap contributors")


@dataclass(slots=True)
class Card:
    gif: bytes | None
    caption: str
    key: str                       # hash of the animation + caption: the same key reuses the Telegram file_id
    summary: str = ""              # the caption without the credit line (what the chat tool returns)
    filename: str = "rain.mp4"     # rain.mp4 (ffmpeg) or rain.gif (fallback)


class RadarArchive:
    """state/radar/YYYY-MM-DD/HHMM.png today; YYYY-MM-DD.zip (stored, not compressed) for past days."""

    def __init__(self, directory: Path, tz: ZoneInfo, keep_days: int = KEEP_DAYS):
        self.dir = directory
        self.tz = tz
        self.keep_days = keep_days

    def save(self, at: datetime, png: bytes) -> None:
        day = self.dir / f"{at:%Y-%m-%d}"
        day.mkdir(parents=True, exist_ok=True)
        tmp = day / f".{at:%H%M}.tmp"
        tmp.write_bytes(png)                      # no fsync: a lost frame on a power cut is fine
        tmp.replace(day / f"{at:%H%M}.png")

    def recent(self, now: datetime, n: int) -> list[tuple[datetime, bytes]]:
        """The newest n frames on disk at or before now (today's and yesterday's folders/zips)."""
        out: list[tuple[datetime, bytes]] = []
        for d in (now.date() - timedelta(days=1), now.date()):
            out += self._day(d)
        out = [x for x in out if x[0] <= now]
        return out[-n:]

    def _day(self, d: date) -> list[tuple[datetime, bytes]]:
        frames: dict[str, bytes] = {}
        folder = self.dir / f"{d:%Y-%m-%d}"
        z = self.dir / f"{d:%Y-%m-%d}.zip"
        # Both can exist: a late frame for a day that was already packed lands in a new folder
        try:
            if z.exists():
                with zipfile.ZipFile(z) as f:
                    for name in f.namelist():
                        frames[name[:4]] = f.read(name)
        except (OSError, zipfile.BadZipFile) as e:
            logger.warning("Radar archive %s unreadable: %s", z.name, e)
        try:
            if folder.is_dir():
                for p in folder.glob("[0-9][0-9][0-9][0-9].png"):
                    frames[p.stem] = p.read_bytes()
        except OSError as e:
            logger.warning("Radar archive %s unreadable: %s", folder.name, e)
        out = []
        for k in sorted(frames):
            try:
                out.append((self._at(d, k), frames[k]))
            except ValueError:
                continue
        return out

    def _at(self, d: date, hhmm: str) -> datetime:
        return datetime(d.year, d.month, d.day, int(hhmm[:2]), int(hhmm[2:4]), tzinfo=self.tz)

    def tidy(self, today: date) -> None:
        """Pack finished days into zips and drop days older than keep_days."""
        if not self.dir.is_dir():
            return
        for folder in sorted(p for p in self.dir.iterdir() if p.is_dir()):
            try:
                d = date.fromisoformat(folder.name)
            except ValueError:
                continue
            if d >= today:
                continue
            tmp = self.dir / f".{folder.name}.zip.tmp"
            done = self.dir / f"{folder.name}.zip"
            pngs = {p.name: p for p in folder.glob("[0-9][0-9][0-9][0-9].png")}
            try:
                with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
                    if done.exists():             # packed already (a frame came in late): keep what is in it
                        try:
                            with zipfile.ZipFile(done) as old:
                                for name in old.namelist():
                                    if name in pngs:
                                        continue
                                    try:
                                        z.writestr(name, old.read(name))
                                    except (OSError, zipfile.BadZipFile) as e:
                                        logger.warning("Radar archive %s/%s unreadable: %s", done.name, name, e)
                        except (OSError, zipfile.BadZipFile) as e:
                            logger.warning("Radar archive %s unreadable, repacking: %s", done.name, e)
                    for name in sorted(pngs):
                        z.write(pngs[name], name)
                tmp.replace(done)
            except OSError as e:                  # disk full: keep the folder, try again tomorrow
                logger.warning("Radar archive %s not packed: %s", folder.name, e)
                tmp.unlink(missing_ok=True)
                continue
            shutil.rmtree(folder, ignore_errors=True)
        cutoff = today - timedelta(days=self.keep_days)
        for z in self.dir.glob("????-??-??.zip"):
            try:
                if date.fromisoformat(z.stem) < cutoff:
                    z.unlink()
            except (ValueError, OSError):
                continue


def bearing_word(deg: float) -> str:
    return COMPASS[int((deg % 360 + 11.25) // 22.5) % 16]


def nea_window(p2h: int | None, minutes: int) -> float:
    """NEA's 2 h chance spread over a shorter window (even chance per minute): 65% in 2 h is
    about 23% in any 30 min."""
    if p2h is None:
        return 0.0
    return 1 - (1 - p2h / 100) ** (minutes / 120)


class Rain:
    def __init__(self, nea: NeaClient, outside: Outside, archive: RadarArchive, log: JsonlLog, tz: str,
                 home_latlon: tuple[float, float] | None = None, radius_km: float = 5.0,
                 meteo: outlook.OpenMeteo | None = None, clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, state_dir: Path | None = None):
        self.nea = nea
        self.outside = outside
        self.archive = archive
        self.log = log
        self.tz = ZoneInfo(tz)
        self.home_latlon = home_latlon
        self.radius_km = radius_km
        self.meteo = meteo or outlook.OpenMeteo(clock=clock)
        self._clock = clock
        self._sleep = sleep
        self.frames: deque[tuple[datetime, np.ndarray]] = deque(maxlen=KEEP_FRAMES)
        self.nc: nowcast.Nowcast | None = None
        self.nc_at: datetime | None = None         # the frame the nowcast was run on
        self._home: tuple[float, float] | None = None
        self._task: asyncio.Task | None = None
        self._base: rainmap.Base | None = None
        self._tidied: date | None = None
        self._outlook_logged: datetime | None = None
        self._last: tuple[float, tuple, Card] | None = None
        self._gif_cache: tuple[tuple, bytes] | None = None
        self._render_task: asyncio.Task | None = None
        self._ready: tuple[float, Card] | None = None     # the last finished card, served during a build
        self.ffmpeg = shutil.which("ffmpeg")       # None: GIF (Telegram shrinks those, see rainmap.mp4)
        # One heavy job at a time (nowcast or card GIF, each up to ~50 MB on the Pi), and a card
        # asked for while the new frame's nowcast runs waits for it instead of leaving it out
        self._work = asyncio.Lock()
        self.state_dir = state_dir or archive.dir.parent
        self.calibration = calibrate.load(self.state_dir)
        self._refit_month: str | None = None
        self.file_ids: dict[str, str] = {}           # card key -> Telegram file_id (the newest few)

    def now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), self.tz)

    # ---- recorder ----------------------------------------------------------------------
    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:                 # the recorder first: it is what starts render tasks
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        if self._render_task is not None:
            self._render_task.cancel()
            await asyncio.gather(self._render_task, return_exceptions=True)
        await self.meteo.aclose()

    async def _run(self) -> None:
        try:
            await self.warm()
        except Exception:  # noqa: BLE001 -- the recorder must survive anything
            logger.exception("Radar warm start failed")
        while True:
            now = self._clock()
            slot = now - now % STEP_S
            for off in POLL_AT_S:
                wait = slot + off - self._clock()
                if wait > 0:
                    await self._sleep(wait)
                try:
                    if await self.tick(slot):
                        break
                except Exception:  # noqa: BLE001
                    logger.exception("Radar tick failed")
            else:
                logger.info("Radar frame for %s missing", datetime.fromtimestamp(slot, self.tz).strftime("%H:%M"))
            nxt = slot + STEP_S - self._clock()
            if nxt > 0:
                await self._sleep(nxt)

    async def warm(self) -> None:
        """Fill the last hour from the archive, then from NEA's day listing (newest first)."""
        now = self.now()
        for at, png in await asyncio.to_thread(self.archive.recent, now, KEEP_FRAMES):
            if (now - at).total_seconds() > WINDOW_S + STEP_S:
                continue                                   # left over from before a long stop
            try:
                self._add(at, await asyncio.to_thread(self._decode, png))
            except radar.RadarError as e:
                logger.info("Radar archive frame %s: %s", at, e)
        if self.frames and (now - self.frames[-1][0]).total_seconds() < STEP_S * 2:
            await self._after_frame(log=False)
            return
        try:
            f = await self.nea.get(FEED, {"date": f"{now:%Y-%m-%d}"}, fresh_s=60)
        except NeaError as e:
            logger.info("Radar warm start: %s", e)
            return
        recs = sorted(f.data.get("records") or [], key=lambda r: r.get("timestamp", ""))[-KEEP_FRAMES:]
        for rec in recs:
            await self._fetch(rec, log=False)
        if self.frames:
            await self._after_frame(log=False)

    async def tick(self, slot_ts: float | None = None) -> bool:
        """One poll: True once the frame for the 5-min slot (default: the current one) is in hand
        (a late, older frame is kept but the slot is polled again)."""
        if slot_ts is None:
            slot_ts = self._clock() - self._clock() % STEP_S
        slot = datetime.fromtimestamp(slot_ts, self.tz)
        f = await self.nea.get(FEED, fresh_s=60)
        recs = f.data.get("records") or []
        if not recs:
            return False
        rec = max(recs, key=lambda r: r.get("timestamp", ""))
        at = datetime.fromisoformat(rec["timestamp"]).astimezone(self.tz)
        if self.frames and at <= self.frames[-1][0]:
            return at >= slot
        await self._fill_gap(at)
        if not await self._fetch(rec, log=True):
            return False
        await self._after_frame(log=True)
        today = self.now().date()
        if self._tidied != today:
            self._tidied = today
            await asyncio.to_thread(self.archive.tidy, today)
        await self._maybe_refit()
        return at >= slot

    async def _fill_gap(self, at: datetime) -> None:
        """Frames missed between the last one and `at` (up to GAP_FILL_S), from NEA's day listing:
        without them the motion chain restarts from one frame."""
        if not self.frames:
            return
        last = self.frames[-1][0]
        gap = (at - last).total_seconds()
        if gap <= STEP_S * 1.5 or gap > GAP_FILL_S:
            return
        recs: list[dict] = []
        for d in sorted({last.date(), at.date()}):          # a gap across midnight spans two listings
            try:
                f = await self.nea.get(FEED, {"date": f"{d:%Y-%m-%d}"}, fresh_s=60)
            except NeaError:
                return
            recs += f.data.get("records") or []
        for rec in sorted(recs, key=lambda r: r.get("timestamp", "")):
            try:
                t = datetime.fromisoformat(rec["timestamp"]).astimezone(self.tz)
            except (KeyError, TypeError, ValueError):
                continue
            if last < t < at:
                await self._fetch(rec, log=False)

    async def _maybe_refit(self) -> None:
        """Once a month (from the 1st, after 03:00, any later day if missed): refit unless this
        month's fit is already saved."""
        now = self.now()
        month = f"{now:%Y-%m}"
        fitted = str((self.calibration or {}).get("fitted", ""))
        if self._refit_month == month or now.hour < 3 or (
                (self.calibration or {}).get("source") == "pi" and fitted.startswith(month)):
            return
        self._refit_month = month
        try:
            await self.refit()
        except Exception:  # noqa: BLE001 -- a failed refit keeps the old fit
            logger.exception("Rain calibration refit failed")

    async def _fetch(self, rec: dict, log: bool) -> bool:
        try:
            at = datetime.fromisoformat(rec["timestamp"]).astimezone(self.tz)
            url = httpx.URL(rec["image"]["url"])
            if url.scheme != "https" or not url.host.endswith(IMAGE_HOSTS):
                raise ValueError(f"unexpected image host {url.host!r}")
            async with asyncio.timeout(IMAGE_TIMEOUT_S):
                # presigned, expires in 20 min: never retried later; capped, a frame is ~1-30 KB
                async with self.nea.http.stream("GET", url) as r:
                    r.raise_for_status()
                    buf = bytearray()
                    async for chunk in r.aiter_bytes():
                        buf += chunk
                        if len(buf) > MAX_IMAGE_BYTES:
                            raise ValueError("image too large")
            png = bytes(buf)
            levels = await asyncio.to_thread(self._decode, png)
        except (KeyError, TypeError, ValueError, httpx.HTTPError, httpx.InvalidURL, TimeoutError,
                radar.RadarError) as e:
            logger.info("Radar image %s: %s", rec.get("timestamp"), e or e.__class__.__name__)
            return False
        if self.frames and at <= self.frames[-1][0]:
            return True
        self._add(at, levels)
        try:
            await asyncio.to_thread(self.archive.save, at, png)
        except OSError as e:                       # disk full: the map keeps working from memory
            logger.warning("Radar frame %s not archived: %s", at, e)
        if not log:
            await self._log_filled(at, levels)
        return True

    async def _log_filled(self, at: datetime, levels: np.ndarray) -> None:
        """A frame fetched late (gap fill, warm start) gets no nowcast, but its rain at home is still
        the truth for the forecasts before it: log that much so the refit can use them."""
        home = await self.home_px()
        if home is None:
            return
        vals = levels[radar.disc(*home, self.radius_km)]
        cover = float((vals >= radar.RAIN_LEVEL).mean()) if vals.size else 0.0
        await self.log.append_async({"kind": "frame", "at": at.isoformat(), "cover": round(cover, 4),
                                     "level": int(vals.max()) if vals.size else 0,
                                     "persist": cover >= nowcast.COVER, "filled": True})

    @staticmethod
    def _decode(png: bytes) -> np.ndarray:
        return radar.decode(png).levels

    def _add(self, at: datetime, levels: np.ndarray) -> None:
        if self.frames and at <= self.frames[-1][0]:
            return
        self.frames.append((at, levels))

    def consecutive(self) -> list[tuple[datetime, np.ndarray]]:
        """The newest frames with no gap (a gap would double the apparent speed)."""
        out = list(self.frames)
        for i in range(len(out) - 1, 0, -1):
            if (out[i][0] - out[i - 1][0]).total_seconds() > STEP_S * 1.5:
                return out[i:]
        return out

    def chances(self, nc: nowcast.Nowcast) -> tuple[float, float]:
        """(30 min, 60 min) chance at home from the radar: calibrated when a fit is loaded."""
        c = self.calibration or {}
        p30 = calibrate.apply(c.get("p30"), calibrate.row(nc.p30, nc.persist, nc.now_cover, nc.nearest_km))
        p60 = calibrate.apply(c.get("p60"), calibrate.row(nc.p60, nc.persist, nc.now_cover, nc.nearest_km))
        c30 = nc.p30 if p30 is None else p30
        c60 = nc.p60 if p60 is None else p60
        return c30, max(c60, c30)                  # the 60 min window holds the first 30

    async def refit(self) -> bool:
        """Monthly: refit the calibration from the last two months of frame rows (the Pi's own
        data, no PC). Keeps the current fit when there is too little data."""
        now = self.now()
        rows: list[dict] = []
        for back in (1, 0):
            y, m = (now.year, now.month - back) if now.month - back >= 1 else (now.year - 1, 12)
            rows += await asyncio.to_thread(lambda y=y, m=m: list(self.log.read_month(y, m, ('"kind":"frame"',))))
        fit = await asyncio.to_thread(calibrate.refit, rows, nowcast.COVER, now.date())
        if fit is None:
            logger.info("Rain calibration: %d rows, too few to refit", len(rows))
            return False
        path = self.state_dir / "rain_calibration.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(fit, indent=1) + "\n")
        tmp.replace(path)
        self.calibration = fit
        logger.info("Rain calibration refitted on %d rows", fit["rows"])
        return True

    def status(self) -> str:
        """One line for /status: is the recorder keeping up?"""
        if not self.frames:
            return "Radar: no frames yet"
        at = self.frames[-1][0]
        age = int((self.now() - at).total_seconds() // 60)
        cal = (self.calibration or {}).get("source", "first fit") if self.calibration else "none"
        return (f"Radar: last frame {at:%H:%M} ({age} min ago), {len(self.frames)} in memory, "
                f"calibration: {cal}")

    async def home_px(self) -> tuple[float, float] | None:
        if self._home is None:
            loc = self.home_latlon
            if loc is None:
                try:
                    _, loc = await self.outside._area_loc(self.outside.home)
                except (NeaError, Unclear, KeyError, TypeError):
                    return None
            self._home = radar.to_px(*loc)
        return self._home

    async def _after_frame(self, log: bool) -> None:
        home = await self.home_px()
        run = self.consecutive()[-NOWCAST_FRAMES:]
        if home is None or not run:
            return
        async with self._work:
            nc = await asyncio.to_thread(nowcast.nowcast, [lv for _, lv in run], home, self.radius_km)
            self.nc, self.nc_at = nc, run[-1][0]
        self._prerender_soon()
        if log:
            at = run[-1][0]
            await self.log.append_async({
                "kind": "frame", "at": at.isoformat(), "frames": len(run),
                "rain_px": int((run[-1][1] >= radar.RAIN_LEVEL).sum()),
                "cover": round(nc.now_cover, 4), "level": nc.now_level, "dx": round(nc.motion.dx, 2),
                "dy": round(nc.motion.dy, 2), "pairs": nc.motion.pairs, "p30": round(nc.p30, 3),
                "p60": round(nc.p60, 3), "persist": nc.persist,
                "c30": round(self.chances(nc)[0], 3), "c60": round(self.chances(nc)[1], 3),
                "near_km": None if nc.nearest_km is None else round(nc.nearest_km, 1), "eta": nc.eta_min})
            await self._log_outlook(at)

    async def _log_outlook(self, at: datetime) -> None:
        """Once an hour: what the outlook said, so it can be checked against the gauges later."""
        hour = at.replace(minute=0, second=0, microsecond=0)
        if self._outlook_logged == hour:
            return
        self._outlook_logged = hour
        hours, nea2h, _ = await self._outlook()
        await self.log.append_async({"kind": "outlook", "at": at.isoformat(), "nea2h": nea2h,
                                     "hours": [[h.start.strftime("%H"), h.rain_pct, h.drying, h.score]
                                               for h in hours]})

    # ---- the card ----------------------------------------------------------------------
    async def _outlook(self) -> tuple[list[outlook.HourOut], str | None, float]:
        now = self.now()
        om, om_at = await self.meteo.hourly()
        nea2h = await self._nea2h()
        nea24 = await self._nea24()
        r60 = None
        if self.nc is not None and self.frames and self.nc_at == self.frames[-1][0] and self._fresh():
            r60 = self.chances(self.nc)[1]
        return outlook.blend(now, om, nea2h, nea24, r60), nea2h, om_at

    def _fresh(self) -> bool:
        return bool(self.frames) and (self.now() - self.frames[-1][0]).total_seconds() <= STALE_S

    async def _nea2h(self) -> str | None:
        try:
            f = await self.nea.get("two-hr-forecast")
            item = f.data["items"][0]
            end = (item.get("valid_period") or {}).get("end")
            if end and datetime.fromisoformat(end) < self.now():
                return None                                # served from an old cache: over
            return next((x["forecast"] for x in item["forecasts"] if x["area"] == self.outside.home), None)
        except (NeaError, KeyError, IndexError, TypeError, ValueError):
            return None

    async def _nea24(self) -> list[tuple[datetime, datetime, str]]:
        try:
            f = await self.nea.get("twenty-four-hr-forecast")
            reg = self.outside.home_regions[0]
            out = []
            for p in f.data["records"][0]["periods"]:
                tp = p["timePeriod"]
                out.append((datetime.fromisoformat(tp["start"]), datetime.fromisoformat(tp["end"]),
                            p["regions"][reg]["text"]))
            return out
        except (NeaError, KeyError, IndexError, TypeError, ValueError):
            return []

    async def _gauges(self) -> str | None:
        """'Gauges within 5 km: ...' from the last 30 min of 5-minute readings."""
        home = self.home_latlon
        if home is None:
            try:
                _, home = await self.outside._area_loc(self.outside.home)
            except (NeaError, Unclear, KeyError, TypeError):
                return None
        try:
            f = await self.nea.get("rainfall", {"date": f"{self.now():%Y-%m-%d}"}, fresh_s=120)
            d = f.data
            near = {s["id"] for s in d["stations"] if km(home, (s["location"]["latitude"],
                                                                s["location"]["longitude"])) <= self.radius_km}
            readings = sorted(d["readings"], key=lambda r: r["timestamp"])[-6:]
            if readings and (self.now() - datetime.fromisoformat(readings[-1]["timestamp"])).total_seconds() > 900:
                return None                                # NEA down, old cache: not "the last 30 min"
        except (NeaError, KeyError, TypeError, ValueError):
            return None
        if not near or not readings:
            return None
        totals: dict[str, float] = {}
        for r in readings:
            for x in r["data"]:
                if x["stationId"] in near and isinstance(x.get("value"), (int, float)):
                    totals[x["stationId"]] = totals.get(x["stationId"], 0.0) + float(x["value"])
        if not totals:
            return None
        mins = 5 * len(readings)
        top = max(totals.values())
        if top <= 0:
            return f"Gauges within {self.radius_km:g} km: no rain in the last {mins} min"
        wet = sum(1 for v in totals.values() if v > 0)
        return (f"Gauges within {self.radius_km:g} km: up to {top:.1f} mm in the last {mins} min "
                f"({wet} of {len(totals)} wet)")

    def _home_line(self, nc: nowcast.Nowcast | None, fresh: bool, updating: bool = False) -> str:
        r = f"Home ({self.radius_km:g} km)"
        if updating and fresh:
            return f"{r}: radar forecast updating, ask again in a minute"
        if nc is None or not fresh:
            return f"{r}: radar not available right now"
        if nc.now_cover >= nowcast.COVER:
            return f"{r}: {radar.category(nc.now_level)} rain, {round(100 * nc.now_cover)}% of the area"
        dry = "dry" if nc.now_level == 0 else "drizzle at most (light echo)"
        if nc.nearest_km is None:
            return f"{r}: {dry}, no rain on the radar"
        if nc.now_cover > 0:
            return f"{r}: mostly dry, {radar.category(nc.now_level)} rain over {max(1, round(100 * nc.now_cover))}% of the area"
        where = f"nearest rain {nc.nearest_km:.0f} km to the {bearing_word(nc.nearest_from or 0)}"
        move = ""
        if nc.motion.pairs and nc.motion.kmh >= 3:
            move = f", moving {bearing_word(nc.motion.towards)} at {nc.motion.kmh:.0f} km/h"
        return f"{r}: {dry}, {where}{move}"

    async def card(self) -> Card:
        """The card with its animation. It is built in the background after each new frame (about
        30 s on a Pi 3 at the sharp size). Asked while that build runs, the last finished card goes
        out at once instead (at most one frame older, and it says its own time)."""
        ready = self._ready
        if self._work.locked() and ready is not None and self._clock() - ready[0] < STALE_S:
            return ready[1]
        async with self._work:
            card = await self._card()
            if not self._caption_updating(card):
                self._ready = (self._clock(), card)
            return card

    async def summary(self) -> str:
        """The caption alone, for the chat tool: fast, no GIF and no waiting on the background build."""
        return (await self._caption())[0]

    async def _caption(self) -> tuple[str, dict[str, Any]]:
        """(summary, what the GIF needs). The nowcast is used only if it was run on the newest frame."""
        newest = self.frames[-1][0] if self.frames else None
        frames = [f for f in self.frames if newest and (newest - f[0]).total_seconds() <= WINDOW_S]
        nc = self.nc if (self.nc is not None and self.nc_at == newest) else None
        fresh = self._fresh()
        hours, nea2h, om_at = await self._outlook()
        gauges = await self._gauges()
        now = self.now()
        predicted = nc.frames if (nc is not None and fresh) else []
        lines = []
        if frames:
            age = int((now - frames[-1][0]).total_seconds() // 60)
            head = f"Rain map {frames[-1][0]:%H:%M}"
            if not fresh:
                head += f" (radar {age} min old, NEA late)"
            elif predicted:
                head += " (last hour + 60 min forecast, rough)"
            else:
                head += " (last hour)"
            now_label = "now" if fresh else f"{age} min old"
        else:
            head = f"Rain {now:%H:%M} (no radar right now)"
            now_label = ""
        updating = bool(frames) and nc is None and self._home is not None
        lines += [head, "", self._home_line(nc, fresh, updating=updating)]
        p2 = outlook.nea_pct(nea2h)
        if nc is not None and fresh:
            c30, c60 = self.chances(nc)
            p30 = max(c30, nea_window(p2, 30))
            p60 = max(c60, nea_window(p2, 60), p30)
            lines.append(f"Next 30 min: {round(100 * p30)}%  Next 60 min: {round(100 * p60)}% (rough)")
            if nc.eta_min and nc.now_cover < nowcast.COVER:
                lines.append(f"Radar: rain may reach home in ~{nc.eta_min} min")
        if nea2h:
            lines.append(f"NEA 2 h, {self.outside.home}: {nea2h}")
        if gauges:
            lines.append(gauges)
        lines += ["", outlook.laundry_line(hours, bool(nc and fresh and nc.persist),
                                           nc.eta_min if nc is not None and fresh else None, now)]
        if not om_at:
            lines.append("6 h outlook: models not available, NEA text only")
        parts = {"newest": newest, "nc_at": self.nc_at if nc is not None else None, "frames": frames,
                 "predicted": predicted, "hours": hours, "now_label": now_label, "updating": updating}
        return "\n".join(lines), parts

    async def _card(self) -> Card:
        summary, parts = await self._caption()
        reuse = (parts["newest"], parts["nc_at"])
        if self._last is not None:
            at, key, last = self._last
            if self._clock() - at < CARD_REUSE_S and key == reuse:
                return last
        caption = summary + "\n\n" + CREDIT
        gif = await self._gif_for(parts)
        key = hashlib.sha256((gif or b"") + caption.encode()).hexdigest()[:20]     # same bytes = same file_id
        card = Card(gif, caption, key, summary, "rain.gif" if gif and gif[:4] == b"GIF8" else "rain.mp4")
        if not parts["updating"]:                  # "ask again in a minute" must not be served for a minute
            self._last = (self._clock(), reuse, card)
        return card

    @staticmethod
    def _caption_updating(card: Card) -> bool:
        return "radar forecast updating" in card.summary

    def _gif_key(self, parts: dict[str, Any]) -> tuple:
        return (parts["newest"], parts["nc_at"], len(parts["frames"]), parts["now_label"],
                tuple((h.start, h.rain_pct, h.drying) for h in parts["hours"]))

    async def _gif_for(self, parts: dict[str, Any]) -> bytes | None:
        """The GIF for these inputs: the background build's if it matches, else built now."""
        home = await self.home_px()
        if not parts["frames"] or home is None:
            return None
        key = self._gif_key(parts)
        if self._gif_cache is not None and self._gif_cache[0] == key:
            return self._gif_cache[1]
        gif = await asyncio.to_thread(self._gif, parts["frames"], parts["predicted"], home, parts["hours"],
                                      parts["now_label"])
        self._gif_cache = (key, gif)
        return gif

    def _prerender_soon(self) -> None:
        """Start the background GIF build for the newest frame (one at a time)."""
        if self._render_task is None or self._render_task.done():
            self._render_task = asyncio.create_task(self._prerender())

    async def _prerender(self) -> None:
        try:
            async with self._work:
                card = await self._card()
                if not self._caption_updating(card):
                    self._ready = (self._clock(), card)
        except Exception:  # noqa: BLE001 -- a failed build is retried by the next /rain or frame
            logger.exception("Rain GIF background build failed")

    def _gif(self, frames: list[tuple[datetime, np.ndarray]], predicted: list[np.ndarray],
             home: tuple[float, float], hours: list[outlook.HourOut], now_label: str) -> bytes:
        if self._base is None:
            self._base = rainmap.load_base()
        strip = [rainmap.Hour(f"{h.start:%H}", h.rain_pct, h.drying) for h in hours]
        args = (self._base, frames, predicted, home, self.radius_km, strip,
                "Next 6 h: rain chance and laundry drying (rough)")
        if self.ffmpeg:
            try:
                return rainmap.mp4(*args, now_label=now_label, ffmpeg=self.ffmpeg)
            except (OSError, subprocess.SubprocessError) as e:
                logger.warning("Rain MP4 failed, sending a GIF instead: %s", e)
        return rainmap.gif(*args, now_label=now_label, step=3)
