"""The /rain GIF (Phase 11): island radar map on top, a 6 h chart strip below, one fixed palette.

Layers per frame: land/sea fill -> radar levels in NEA's colours (opaque) -> coastline and place
names -> home ring and marker -> time box. Predicted frames are hatched and boxed in orange so
nobody takes them for real radar. Every colour is fixed up front, so the GIF needs no dithering
and the frames stay sharp.

The base map is our own (tools/make_basemap.py, OpenStreetMap data, ODbL), never NEA's graphic.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib import resources

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from iotbot.outside import radar

SCALE = 3
MAP_W = (radar.ISLAND[2] - radar.ISLAND[0]) * SCALE       # 651
MAP_H = (radar.ISLAND[3] - radar.ISLAND[1]) * SCALE       # 360
STRIP_H = 118
FRAME_MS = 300
HOLD = 3                                                   # "now" and the last frame show 3x as long

SEA = (205, 222, 236)
LAND = (238, 236, 228)
INK = (40, 40, 48)
WHITE = (255, 255, 255)
RING = (20, 20, 120)
FORECAST = (230, 120, 0)
BAR = (40, 110, 200)
GRID = (200, 200, 205)
DRY_COLOURS = {"good": (60, 170, 80), "fair": (225, 190, 40), "slow": (235, 150, 60), "rain": (215, 70, 50),
               "night": (150, 150, 160), "-": (200, 200, 205)}


@dataclass(frozen=True, slots=True)
class Hour:
    label: str               # "22"
    rain_pct: int            # 0..100
    drying: str              # good | fair | poor | night | -


@dataclass(frozen=True, slots=True)
class Base:
    fill: Image.Image        # RGB land/sea, MAP_W x MAP_H
    lines: Image.Image       # RGBA coastline + names, drawn over the radar


def load_base() -> Base:
    """The packaged base map; a plain sea if it is missing (the GIF still works)."""
    try:
        pkg = resources.files("iotbot.outside") / "assets"
        fill = Image.open(io.BytesIO((pkg / "basemap_fill.png").read_bytes())).convert("RGB")
        lines = Image.open(io.BytesIO((pkg / "basemap_lines.png").read_bytes())).convert("RGBA")
        if fill.size == lines.size == (MAP_W, MAP_H):
            return Base(fill, lines)
    except (FileNotFoundError, OSError):
        pass
    return Base(Image.new("RGB", (MAP_W, MAP_H), SEA), Image.new("RGBA", (MAP_W, MAP_H), (0, 0, 0, 0)))


def _palette() -> list[tuple[int, int, int]]:
    cols = [SEA, LAND, INK, WHITE, RING, FORECAST, BAR, GRID, *DRY_COLOURS.values(), *radar.LEGEND]
    return list(dict.fromkeys(cols))


PALETTE = _palette()


def _palette_image() -> Image.Image:
    flat = [c for rgb in PALETTE for c in rgb]
    flat += [0] * (768 - len(flat))
    p = Image.new("P", (1, 1))
    p.putpalette(flat)
    return p


_PAL = _palette_image()
_GRID_I = PALETTE.index(GRID)
_WHITE_I = PALETTE.index(WHITE)
_HATCH = ((np.add.outer(np.arange(MAP_H), np.arange(MAP_W)) // 4) % 3 == 0)


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size)
    except (TypeError, OSError):
        return ImageFont.load_default()


def map_frame(base: Base, levels: np.ndarray, home: tuple[float, float], radius_km: float,
              label: str, forecast: bool = False) -> Image.Image:
    """One map frame (RGB, MAP_W x MAP_H). levels: the full 480x480 frame; home: frame px."""
    crop = levels[radar.ISLAND[1]:radar.ISLAND[3], radar.ISLAND[0]:radar.ISLAND[2]]
    big = np.repeat(np.repeat(crop, SCALE, axis=0), SCALE, axis=1)
    if forecast:
        big = np.where(_HATCH, 0, big)
    out = base.fill.copy()
    out.paste(radar.colourise(big), (0, 0), radar.colourise(big))
    out.paste(base.lines, (0, 0), base.lines)
    d = ImageDraw.Draw(out)
    hx = (home[0] - radar.ISLAND[0]) * SCALE + SCALE / 2
    hy = (home[1] - radar.ISLAND[1]) * SCALE + SCALE / 2
    r = radius_km / radar.KM_PER_PX * SCALE
    d.ellipse((hx - r, hy - r, hx + r, hy + r), outline=RING, width=2)
    d.ellipse((hx - 4, hy - 4, hx + 4, hy + 4), fill=RING, outline=WHITE)
    f = _font(15)
    box_fill = FORECAST if forecast else INK
    tw = int(d.textlength(label, font=f))
    d.rectangle((6, 6, 16 + tw, 28), fill=box_fill)
    d.text((11, 9), label, font=f, fill=WHITE)
    return out


def strip(hours: list[Hour], title: str) -> Image.Image:
    """The 6 h chart strip below the map: rain % bars and a drying row."""
    im = Image.new("RGB", (MAP_W, STRIP_H), WHITE)
    d = ImageDraw.Draw(im)
    f, fs = _font(13), _font(11)
    d.text((8, 4), title, font=f, fill=INK)
    if not hours:
        d.text((8, 40), "no outlook right now", font=fs, fill=INK)
        return im
    left, right, top, bottom = 96, MAP_W - 8, 22, 76
    d.text((8, 40), "rain %", font=fs, fill=INK)
    d.text((8, 86), "drying", font=fs, fill=INK)
    w = (right - left) / len(hours)
    d.line((left, bottom, right, bottom), fill=GRID)
    for i, h in enumerate(hours):
        x0 = left + i * w + 6
        x1 = left + (i + 1) * w - 6
        bh = (bottom - top - 12) * max(0, min(100, h.rain_pct)) / 100
        if bh >= 1:
            d.rectangle((x0, bottom - bh, x1, bottom), fill=BAR)
        d.text(((x0 + x1) / 2, bottom - bh - 2), f"{h.rain_pct}%", font=fs, fill=INK, anchor="mb")
        d.rectangle((x0, 82, x1, 100), fill=DRY_COLOURS.get(h.drying, GRID))
        d.text(((x0 + x1) / 2, 91), h.drying, font=fs, fill=WHITE if h.drying != "fair" else INK, anchor="mm")
        d.text(((x0 + x1) / 2, 104), h.label, font=fs, fill=INK, anchor="mt")
    return im


def gif(base: Base, observed: list[tuple[datetime, np.ndarray]], predicted: list[np.ndarray],
        home: tuple[float, float], radius_km: float, hours: list[Hour], strip_title: str) -> bytes:
    """observed: (time, levels) oldest first, the last one = now. predicted: +5 min steps."""
    bottom = strip(hours, strip_title)
    frames: list[Image.Image] = []

    def add(m: Image.Image, n: int = 1) -> None:
        full = Image.new("RGB", (MAP_W, MAP_H + STRIP_H), WHITE)
        full.paste(m, (0, 0))
        full.paste(bottom, (0, MAP_H))
        q = full.quantize(palette=_PAL, dither=Image.Dither.NONE)
        frames.append(q)
        for k in range(1, n):
            # Pillow merges identical frames into one longer frame, and Telegram's GIF-to-MP4 may not
            # keep per-frame delays: each held copy differs by one corner pixel nobody sees
            c = q.copy()
            c.putpixel((MAP_W - 1, MAP_H + STRIP_H - 1), _GRID_I if k % 2 else _WHITE_I)
            frames.append(c)

    for i, (at, lv) in enumerate(observed):
        add(map_frame(base, lv, home, radius_km, f"{at:%H:%M}" + ("  now" if i == len(observed) - 1 else "")),
            HOLD if i == len(observed) - 1 else 1)
    last = observed[-1][0] if observed else None
    for k, lv in enumerate(predicted, 1):
        at = f"{last.replace(second=0) + _minutes(5 * k):%H:%M}" if last else ""
        add(map_frame(base, lv, home, radius_km, f"FORECAST {at} +{5 * k} min (rough)", forecast=True),
            HOLD if k == len(predicted) else 1)
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=FRAME_MS, loop=0,
                   optimize=False, disposal=1)
    return buf.getvalue()


def _minutes(n: int) -> timedelta:
    return timedelta(minutes=n)
