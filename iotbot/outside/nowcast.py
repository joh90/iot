"""0-60 min rain nowcast from the last radar frames (Phase 11): one motion vector, slide forward.

ELI5: compare the last few radar pictures, see which way the rain blobs slid and how far, and
slide the newest picture on by the same amount. A small crowd of slides with slightly different
speeds and directions gives the chance: 14 of 25 reach home = 56%.

Honest limits (research, 2026-12): in Singapore rain grows and dies in place more than it moves,
so "it stays where it is" (persistence) is hard to beat even at +15..35 min, and a storm that
forms overhead is never seen coming. The % is marked rough, persistence is logged next to every
forecast, and past ~30 min the radar's weight fades towards NEA's 2 h text.

How far the map's predicted frames go (110 days of archive, rain on the island map, rain cells
blurred to ~5 km, 1 = perfect, ~0.5 = useful): sliding scores 0.67 at +30 min, 0.54 at +45 and 0.44
at +60, against 0.61 / 0.48 / 0.40 for "it stays where it is"; by +90..+120 the lead over that is
0.01-0.02. So the map shows +60 min and no further.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from iotbot.outside import radar

STEP_MIN = 5
MAX_KMH = 60.0                    # faster than this is a bad match, not weather
MIN_PAIRS = 2                     # one frame pair alone (a run of 3 after a gap) cannot show agreement
AGREE_PX = 1.5                    # px per 5 min: pairs this close to the median agree
PRED_STEPS = 12                   # predicted frames, +5..+60 min (see the docstring)
MIN_RAIN_PX = 150                 # too little rain on both frames to see motion
PAIR_LAGS = (2, 3)                # frames apart (10 and 15 min)
COVER = 0.02                      # rain "at home": at least 2% of the disc (~18 px, ~1.5 km2) at RAIN_LEVEL+
SPEEDS = (0.7, 0.85, 1.0, 1.15, 1.3)
TURNS = (-25.0, -12.0, 0.0, 12.0, 25.0)
_PAD = 96


@dataclass(frozen=True, slots=True)
class Motion:
    dx: float                     # px per 5 min, east positive
    dy: float                     # px per 5 min, south positive
    pairs: int                    # frame pairs that agreed on it (0 = none, zero motion)

    @property
    def kmh(self) -> float:
        return math.hypot(self.dx, self.dy) * radar.KM_PER_PX * 60 / STEP_MIN

    @property
    def towards(self) -> float:
        return radar.bearing(self.dx, self.dy)


STILL = Motion(0.0, 0.0, 0)


@dataclass(slots=True)
class Nowcast:
    now_cover: float                       # share of the home disc with rain now
    now_level: int                         # heaviest level in the disc now (0 = dry)
    motion: Motion
    p30: float                             # chance of rain at home in the next 30 min (radar only)
    p60: float                             # same for the next 60 min (includes the first 30)
    persist: bool                          # persistence forecast: rain now = rain later
    nearest_km: float | None               # nearest echo to home (None = no rain in the frame)
    nearest_from: float | None             # compass bearing from home to it
    eta_min: int | None                    # first lead (min) the central member reaches home
    frames: list[np.ndarray] = field(default_factory=list)   # predicted levels, +5..+60 min


def motion(frames: list[np.ndarray]) -> Motion:
    """One rain-weighted vector from frame pairs PAIR_LAGS apart (frames oldest first, 5 min
    apart, no gaps). The median of the pairs; STILL when there is too little rain or no agreement."""
    found: list[tuple[float, float]] = []
    for lag in PAIR_LAGS:
        for i in range(len(frames) - lag):
            v = _shift(frames[i], frames[i + lag], lag)
            if v is not None:
                found.append((v[0] / lag, v[1] / lag))
    if len(found) < MIN_PAIRS:
        return STILL
    dx = float(np.median([v[0] for v in found]))
    dy = float(np.median([v[1] for v in found]))
    # Agreement: most pairs must point the same way (unrelated speckle gives scattered vectors),
    # and the speed is capped as a whole, not per axis (a square search reaches ~82 km/h diagonally)
    near = sum(1 for x, y in found if math.hypot(x - dx, y - dy) <= AGREE_PX)
    if near * 2 < len(found) or math.hypot(dx, dy) * radar.KM_PER_PX * 60 / STEP_MIN > MAX_KMH:
        return STILL
    return Motion(dx, dy, near)


def _shift(a: np.ndarray, b: np.ndarray, lag: int) -> tuple[int, int] | None:
    """The integer (dx, dy) that best moves a onto b, by FFT cross-correlation of the rain
    fields; small shifts win ties so a still field does not invent motion."""
    if (a > 0).sum() < MIN_RAIN_PX or (b > 0).sum() < MIN_RAIN_PX:
        return None
    fa = np.minimum(a, 20).astype(np.float32)
    fb = np.minimum(b, 20).astype(np.float32)
    fa -= fa.mean()
    fb -= fb.mean()
    n = radar.SIZE + _PAD
    corr = np.fft.irfft2(np.conj(np.fft.rfft2(fa, (n, n))) * np.fft.rfft2(fb, (n, n)), (n, n))
    maxpx = int(MAX_KMH * lag * STEP_MIN / 60 / radar.KM_PER_PX)
    r = np.arange(-maxpx, maxpx + 1)
    win = corr[np.ix_(r % n, r % n)]                   # rows = dy, cols = dx
    if win.max() <= 0:
        return None
    yy, xx = np.meshgrid(r, r, indexing="ij")
    win = win - (np.hypot(xx, yy) * 1e-6 * float(win.max()))
    iy, ix = np.unravel_index(int(np.argmax(win)), win.shape)
    if abs(r[ix]) == maxpx or abs(r[iy]) == maxpx:     # on the edge of the search: not a real peak
        return None
    return int(r[ix]), int(r[iy])


def shifted(levels: np.ndarray, dx: float, dy: float) -> np.ndarray:
    """The field moved by (dx, dy) px, nearest pixel, dry where it comes in from outside."""
    sx, sy = round(dx), round(dy)
    out = np.zeros_like(levels)
    h, w = levels.shape
    if abs(sx) >= w or abs(sy) >= h:
        return out
    src = levels[max(0, -sy):h - max(0, sy), max(0, -sx):w - max(0, sx)]
    out[max(0, sy):max(0, sy) + src.shape[0], max(0, sx):max(0, sx) + src.shape[1]] = src
    return out


def nowcast(frames: list[np.ndarray], home: tuple[float, float], radius_km: float,
            m: Motion | None = None, predict: bool = True) -> Nowcast:
    """frames: consecutive levels, oldest first, newest = now. home: (x, y) px in the frame.
    `m`: a motion already worked out for these frames (the backtest reuses it for many points);
    `predict` False skips the predicted frames."""
    now = frames[-1]
    mask = radar.disc(home[0], home[1], radius_km)
    rain = now >= radar.RAIN_LEVEL
    cover = float(rain[mask].mean()) if mask.any() else 0.0
    level = int(now[mask].max()) if mask.any() else 0
    m = motion(frames) if m is None else m
    home_disc = _Disc(mask)
    hits30 = hits60 = 0
    members = 0
    eta = None
    for s in SPEEDS:
        for t in TURNS:
            a = math.radians(t)
            mdx = (m.dx * math.cos(a) - m.dy * math.sin(a)) * s
            mdy = (m.dx * math.sin(a) + m.dy * math.cos(a)) * s
            members += 1
            h30 = h60 = False
            for lead in range(1, 13):
                # rain at home at this lead = rain now at home moved back along the motion
                c = home_disc.cover(rain, -mdx * lead, -mdy * lead)
                if c >= COVER:
                    if lead <= 6:
                        h30 = True
                    else:
                        h60 = True
                    if s == 1.0 and t == 0.0 and eta is None:
                        eta = lead * STEP_MIN
            hits30 += h30
            hits60 += h30 or h60                        # "next 60 min" includes the first 30
    near, frm = _nearest(rain, home)
    preds = [shifted(now, m.dx * lead, m.dy * lead) for lead in range(1, PRED_STEPS + 1)] if predict else []
    return Nowcast(cover, level, m, hits30 / members, hits60 / members, cover >= COVER, near, frm,
                   0 if cover >= COVER else eta, preds)


class _Disc:
    """The home disc cut to its bounding box once, so each moved check only looks at that box."""

    def __init__(self, mask: np.ndarray):
        ys, xs = np.nonzero(mask)
        self.y0, self.x0 = (int(ys.min()), int(xs.min())) if len(ys) else (0, 0)
        self.local = mask[self.y0:int(ys.max()) + 1, self.x0:int(xs.max()) + 1] if len(ys) else mask[:0, :0]
        self.n = int(self.local.sum())

    def cover(self, rain: np.ndarray, dx: float, dy: float) -> float:
        """Share of rain under the disc moved by (dx, dy); 0 when it mostly left the frame (no data)."""
        if not self.n:
            return 0.0
        h, w = rain.shape
        ty0, tx0 = self.y0 + round(dy), self.x0 + round(dx)
        cy0, cx0 = max(0, ty0), max(0, tx0)
        cy1, cx1 = min(h, ty0 + self.local.shape[0]), min(w, tx0 + self.local.shape[1])
        if cy1 <= cy0 or cx1 <= cx0:
            return 0.0
        part = self.local[cy0 - ty0:cy1 - ty0, cx0 - tx0:cx1 - tx0]
        if int(part.sum()) < self.n // 2:
            return 0.0
        return float(rain[cy0:cy1, cx0:cx1][part].mean())


def _cover_at(rain: np.ndarray, mask: np.ndarray, dx: float, dy: float) -> float:
    return _Disc(mask).cover(rain, dx, dy)


def _nearest(rain: np.ndarray, home: tuple[float, float]) -> tuple[float | None, float | None]:
    ys, xs = np.nonzero(rain)
    if not len(xs):
        return None, None
    d = np.hypot(xs - home[0], ys - home[1])
    i = int(d.argmin())
    return float(d[i] * radar.KM_PER_PX), radar.bearing(xs[i] - home[0], ys[i] - home[1])
