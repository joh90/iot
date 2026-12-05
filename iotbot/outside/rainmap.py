"""The /rain GIF (Phase 11): island radar map on top, a 6 h chart strip below, one fixed palette.

Layers per frame: land/sea fill -> radar levels in NEA's colours -> coastline and place names ->
home ring and marker -> time box. Predicted frames are hatched and boxed in orange so nobody takes
them for real radar.

Sharpness (2026-12-05): the map is drawn at SCALE 9 (1953 px wide), about what a phone shows full
width, so nothing gets stretched. NEA's island view is only 217x120 data pixels, so the rain is
enlarged as smooth contours (bicubic on the levels and on the rain mask, then cut back to NEA's
33 colours) instead of 9x9 blocks: the same data, clean edges. The palette holds in-between shades
for the text and coastline edges, so they stay smooth instead of snapping to the nearest colour.

Speed on a Pi 3: everything that does not change between frames (base map, coastline, names, ring,
strip) is turned into palette indices once per GIF; a frame is then a few numpy array operations.

The base map is our own (tools/make_basemap.py, OpenStreetMap data, ODbL), never NEA's graphic.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib import resources

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from iotbot.outside import radar

SCALE = 9
U = SCALE // 3                                             # sizes below are in old (SCALE 3) pixels x U
CROP_W = radar.ISLAND[2] - radar.ISLAND[0]                 # 217 data pixels
CROP_H = radar.ISLAND[3] - radar.ISLAND[1]                 # 120
MAP_W = CROP_W * SCALE                                     # 1953
MAP_H = CROP_H * SCALE                                     # 1080
STRIP_H = 118 * U
FRAME_MS = 300
HOLD = 3                                                   # "now" and the last frame show 3x as long
HATCH_PERIOD, HATCH_W = 12, 3                              # forecast frames: thin diagonal gaps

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
RAMP_STEPS = 6
# Colour pairs that meet at anti-aliased edges (text on a box, coastline on sea/land, names' white halo)
RAMPS = [(INK, WHITE), (INK, SEA), (INK, LAND), (WHITE, SEA), (WHITE, LAND), (SEA, LAND), (INK, GRID),
         (WHITE, FORECAST), (WHITE, BAR), (INK, BAR), (WHITE, GRID), (RING, SEA), (RING, LAND),
         *((WHITE, c) for c in DRY_COLOURS.values()), *((INK, c) for c in DRY_COLOURS.values())]


@dataclass(frozen=True, slots=True)
class Hour:
    label: str               # "22"
    rain_pct: int | None     # 0..100, None = no data for that hour
    drying: str              # good | fair | slow | rain | night | -


@dataclass(frozen=True, slots=True)
class Base:
    fill: Image.Image        # RGB land/sea, MAP_W x MAP_H
    lines: Image.Image       # RGBA coastline + names, drawn over the radar


def _palette() -> list[tuple[int, int, int]]:
    cols = [SEA, LAND, INK, WHITE, RING, FORECAST, BAR, GRID, *DRY_COLOURS.values(), *radar.LEGEND]
    for a, b in RAMPS:
        for k in range(1, RAMP_STEPS + 1):
            t = k / (RAMP_STEPS + 1)
            cols.append(tuple(round(x + (y - x) * t) for x, y in zip(a, b, strict=True)))
    cols = list(dict.fromkeys(cols))
    assert len(cols) <= 256
    return cols


PALETTE = _palette()
_FLAT = [c for rgb in PALETTE for c in rgb] + [0] * (768 - 3 * len(PALETTE))


def _palette_image() -> Image.Image:
    p = Image.new("P", (1, 1))
    p.putpalette(_FLAT)
    return p


_PAL = _palette_image()
_I = {c: PALETTE.index(c) for c in (SEA, LAND, INK, WHITE, RING, FORECAST, GRID)}
_LEGEND_I = np.array([0] + [PALETTE.index(c) for c in radar.LEGEND], dtype=np.uint8)    # level -> index
_HATCH = (np.add.outer(np.arange(MAP_H), np.arange(MAP_W)) % HATCH_PERIOD) < HATCH_W


def to_index(im: Image.Image) -> np.ndarray:
    """RGB image -> palette indices (nearest colour, no dithering)."""
    return np.asarray(im.convert("RGB").quantize(palette=_PAL, dither=Image.Dither.NONE), dtype=np.uint8)


def _font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    try:
        return ImageFont.load_default(size)
    except (TypeError, OSError):
        return ImageFont.load_default()


def load_base() -> Base:
    """The packaged base map; a plain sea if it is missing or the wrong size (the GIF still works)."""
    try:
        pkg = resources.files("iotbot.outside") / "assets"
        fill = Image.open(io.BytesIO((pkg / "basemap_fill.png").read_bytes())).convert("RGB")
        lines = Image.open(io.BytesIO((pkg / "basemap_lines.png").read_bytes())).convert("RGBA")
        if fill.size == lines.size == (MAP_W, MAP_H):
            return Base(fill, lines)
    except (FileNotFoundError, OSError):
        pass
    return Base(Image.new("RGB", (MAP_W, MAP_H), SEA), Image.new("RGBA", (MAP_W, MAP_H), (0, 0, 0, 0)))


def smooth_levels(levels: np.ndarray) -> np.ndarray:
    """The island crop of a 480x480 level frame, enlarged SCALE times as smooth contours (uint8 levels).

    Rain where the bicubic-enlarged rain mask is >= 0.5; its level is the enlarged level field
    divided by the enlarged mask (the average level of the rainy neighbours), so dry pixels never
    drag a cell's edge colour down to level 1."""
    crop = levels[radar.ISLAND[1]:radar.ISLAND[3], radar.ISLAND[0]:radar.ISLAND[2]]
    if not crop.any():
        return np.zeros((MAP_H, MAP_W), dtype=np.uint8)
    size = (MAP_W, MAP_H)
    m = np.asarray(Image.fromarray((crop > 0).astype(np.float32), "F").resize(size, Image.Resampling.BICUBIC))
    lv = np.asarray(Image.fromarray(crop.astype(np.float32), "F").resize(size, Image.Resampling.BICUBIC))
    rain = m >= 0.5
    out = np.zeros((MAP_H, MAP_W), dtype=np.uint8)
    out[rain] = np.clip(np.rint(lv[rain] / m[rain]), 1, 33).astype(np.uint8)
    return out


@dataclass(slots=True)
class _Static:
    """Per-GIF layers as palette indices: below the radar (fill), and on top of it (top + where)."""
    fill: np.ndarray         # (MAP_H, MAP_W) land/sea
    top: np.ndarray          # coastline, names, ring and marker composited over land/sea
    where: np.ndarray        # bool: pixels where `top` covers the radar


def _static(base: Base, home: tuple[float, float], radius_km: float) -> _Static:
    over = base.lines.copy()
    d = ImageDraw.Draw(over)
    hx = (home[0] - radar.ISLAND[0]) * SCALE + SCALE / 2
    hy = (home[1] - radar.ISLAND[1]) * SCALE + SCALE / 2
    r = radius_km / radar.KM_PER_PX * SCALE
    d.ellipse((hx - r, hy - r, hx + r, hy + r), outline=(*RING, 255), width=2 * U)
    d.ellipse((hx - 4 * U, hy - 4 * U, hx + 4 * U, hy + 4 * U), fill=(*RING, 255), outline=(*WHITE, 255), width=U)
    top_rgb = base.fill.copy()
    top_rgb.paste(over, (0, 0), over)
    return _Static(to_index(base.fill), to_index(top_rgb), np.asarray(over)[..., 3] >= 128)


def _label(text: str, forecast: bool) -> np.ndarray:
    f = _font(15 * U)
    tw = int(ImageDraw.Draw(Image.new("RGB", (1, 1))).textlength(text, font=f))
    im = Image.new("RGB", (tw + 10 * U, 22 * U), FORECAST if forecast else INK)
    ImageDraw.Draw(im).text((5 * U, 11 * U), text, font=f, fill=WHITE, anchor="lm")
    return to_index(im)


def map_frame(st: _Static, levels: np.ndarray, label: str, forecast: bool = False) -> np.ndarray:
    """One map frame as palette indices (MAP_H, MAP_W). levels: the full 480x480 frame."""
    lv = smooth_levels(levels)
    if forecast:
        lv[_HATCH] = 0
    out = st.fill.copy()
    rain = lv > 0
    out[rain] = _LEGEND_I[lv[rain]]
    out[st.where] = st.top[st.where]
    if forecast:                                           # orange frame round the whole map
        b = 4 * U
        out[:b, :] = out[-b:, :] = _I[FORECAST]
        out[:, :b] = out[:, -b:] = _I[FORECAST]
    box = _label(label, forecast)
    y, x = 6 * U, 6 * U
    out[y:y + box.shape[0], x:x + box.shape[1]] = box[:MAP_H - y, :MAP_W - x]
    return out


def strip(hours: list[Hour], title: str) -> Image.Image:
    """The 6 h chart strip below the map: rain % bars and a drying row (RGB, MAP_W x STRIP_H)."""
    im = Image.new("RGB", (MAP_W, STRIP_H), WHITE)
    d = ImageDraw.Draw(im)
    f, fs = _font(13 * U), _font(11 * U)
    d.text((8 * U, 4 * U), title, font=f, fill=INK)
    if not hours:
        d.text((8 * U, 40 * U), "no outlook right now", font=fs, fill=INK)
        return im
    left, right, top, bottom = 96 * U, MAP_W - 8 * U, 22 * U, 76 * U
    d.text((8 * U, 40 * U), "rain %", font=fs, fill=INK)
    d.text((8 * U, 86 * U), "drying", font=fs, fill=INK)
    w = (right - left) / len(hours)
    d.line((left, bottom, right, bottom), fill=GRID, width=U)
    for i, h in enumerate(hours):
        x0 = left + i * w + 6 * U
        x1 = left + (i + 1) * w - 6 * U
        cx = (x0 + x1) / 2
        if h.rain_pct is None:
            d.text((cx, bottom - 2 * U), "?", font=fs, fill=INK, anchor="mb")
        else:
            bh = (bottom - top - 12 * U) * max(0, min(100, h.rain_pct)) / 100
            if bh >= 1:
                d.rectangle((x0, bottom - bh, x1, bottom), fill=BAR)
            d.text((cx, bottom - bh - 2 * U), f"{h.rain_pct}%", font=fs, fill=INK, anchor="mb")
        d.rectangle((x0, 82 * U, x1, 100 * U), fill=DRY_COLOURS.get(h.drying, GRID))
        ink = INK if h.drying in ("fair", "-") or h.drying not in DRY_COLOURS else WHITE
        d.text((cx, 91 * U), h.drying, font=fs, fill=ink, anchor="mm")
        d.text((cx, 104 * U), h.label, font=fs, fill=INK, anchor="mt")
    return im


def _frames(base: Base, observed: list[tuple[datetime, np.ndarray]], predicted: list[np.ndarray],
            home: tuple[float, float], radius_km: float, hours: list[Hour], strip_title: str,
            now_label: str) -> Iterator[np.ndarray]:
    """Every frame of the animation as palette indices (MAP_H + STRIP_H, MAP_W), holds included."""
    st = _static(base, home, radius_km)
    full = np.empty((MAP_H + STRIP_H, MAP_W), dtype=np.uint8)
    full[MAP_H:] = to_index(strip(hours, strip_title))
    corner = (MAP_H + STRIP_H - 1, MAP_W - 1)
    jobs: list[tuple[np.ndarray, str, bool, int]] = []
    for i, (at, lv) in enumerate(observed):
        last = i == len(observed) - 1
        jobs.append((lv, f"{at:%H:%M}" + (f"  {now_label}" if last and now_label else ""), False, HOLD if last else 1))
    t0 = observed[-1][0] if observed else None
    for k, lv in enumerate(predicted, 1):
        at = f"{t0.replace(second=0) + timedelta(minutes=5 * k):%H:%M}" if t0 else ""
        jobs.append((lv, f"FORECAST {at} +{5 * k} min (rough)", True, HOLD if k == len(predicted) else 1))
    if not jobs:
        full[:MAP_H] = st.fill
        yield full.copy()
        return
    for lv, label, forecast, n in jobs:
        full[:MAP_H] = map_frame(st, lv, label, forecast)
        yield full.copy()
        for k in range(1, n):
            # Pillow merges identical GIF frames, and a player may not keep per-frame delays: each
            # held copy differs by one corner pixel nobody sees
            held = full.copy()
            held[corner] = _I[GRID] if k % 2 else _I[WHITE]
            yield held


def gif(base: Base, observed: list[tuple[datetime, np.ndarray]], predicted: list[np.ndarray],
        home: tuple[float, float], radius_km: float, hours: list[Hour], strip_title: str,
        now_label: str = "now", step: int = 1) -> bytes:
    """observed: (time, levels) oldest first, the last one = the newest. predicted: +5 min steps.
    now_label marks the newest frame ("now", or e.g. "12 min old" when NEA is late). step > 1 keeps
    every step-th pixel: the bot's fallback GIF uses 3 (Pillow holds every frame in memory, and
    Telegram shrinks a GIF to ~320 px anyway)."""
    def image(a: np.ndarray) -> Image.Image:
        im = Image.fromarray(a, "P")
        im.putpalette(_FLAT)
        return im

    def shrunk() -> Iterator[np.ndarray]:
        prev = None
        for k, a in enumerate(_frames(base, observed, predicted, home, radius_km, hours, strip_title, now_label)):
            small = np.ascontiguousarray(a[::step, ::step]) if step > 1 else a
            if prev is not None and np.array_equal(small, prev):
                small = small.copy()                   # a held frame lost its marker pixel in the shrink
                small[-1, -1] = _I[GRID] if k % 2 else _I[WHITE]
            prev = small
            yield small

    it = (image(a) for a in shrunk())
    first = next(it)
    buf = io.BytesIO()
    first.save(buf, "GIF", save_all=True, append_images=it, duration=FRAME_MS, loop=0, optimize=False, disposal=1)
    return buf.getvalue()


_RGB = np.array(PALETTE + [(0, 0, 0)] * (256 - len(PALETTE)), dtype=np.uint8)      # index -> RGB
MP4_TIMEOUT_S = 180
# Telegram turns an uploaded GIF into a small, low-bitrate MP4 (live 2026-12-05: 651x478 GIF ->
# 320x236 at 40 kbit/s). An H.264 MP4 with no sound is stored as is, so the bot encodes its own.
# x264 at CRF 18 with the "animation" tune keeps flat colours and thin lines clean; yuv420p and
# even dimensions are what every phone plays; faststart lets it start before the download ends.
# Memory: at 1954x1434 x264's lookahead, B-frames and extra refs buffer ~16 MB per frame (385-645 MB
# measured), far over the Pi's 256 MB cap. One thread, no lookahead, no B-frames, one ref: ~65 MB.
MP4_ARGS = ("-c:v", "libx264", "-preset", "faster", "-tune", "animation", "-crf", "18", "-threads", "1",
            "-x264-params", "rc-lookahead=0:sync-lookahead=0:bframes=0:ref=1", "-pix_fmt", "yuv420p",
            "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2:color=white", "-movflags", "+faststart", "-an")


def mp4(base: Base, observed: list[tuple[datetime, np.ndarray]], predicted: list[np.ndarray],
        home: tuple[float, float], radius_km: float, hours: list[Hour], strip_title: str,
        now_label: str = "now", ffmpeg: str = "ffmpeg") -> bytes:
    """The same animation as gif(), as a silent H.264 MP4 (ffmpeg reads raw RGB frames on stdin).
    Raises OSError / subprocess.SubprocessError when ffmpeg is missing or fails."""
    import subprocess
    import tempfile

    h, w = MAP_H + STRIP_H, MAP_W
    with tempfile.TemporaryDirectory(prefix="rainmp4") as d:
        out = f"{d}/rain.mp4"
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-s", f"{w}x{h}", "-framerate", f"1000/{FRAME_MS}", "-i", "-", *MP4_ARGS, "-y", out]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            assert p.stdin is not None
            try:
                for a in _frames(base, observed, predicted, home, radius_km, hours, strip_title, now_label):
                    p.stdin.write(_RGB[a].tobytes())
            except BrokenPipeError:
                pass                                   # ffmpeg died early: its exit code and stderr say why
            _, err = p.communicate(timeout=MP4_TIMEOUT_S)
            if p.returncode != 0:
                raise subprocess.SubprocessError(f"ffmpeg exit {p.returncode}: {err.decode(errors='replace')[-300:]}")
        except BaseException:
            p.kill()
            p.wait()
            raise
        with open(out, "rb") as f:
            return f.read()
