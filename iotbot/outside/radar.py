"""NEA rain radar (Phase 11): the data.gov.sg 70 km image, its geometry and its 33 colour levels.

Source: data.gov.sg "Weather Radar Images" (/v2/real-time/api/weather-radar-images/70km), Singapore
Open Data Licence v1.0. Never weather.gov.sg: its Terms of Use (6.2) forbid automated copying.

The image is 480x480 px, +-70 km around the Changi radar (Azimuthal Equidistant), 0.2917 km/px.
Inside this small box plain linear lat/lon between the published corners is under 1 px off.
Each opaque pixel is one of NEA's 33 legend colours: an ordinal rain level 1 (light) .. 33
(heavy). NEA publishes only category words for them, no mm/h, so levels stay ordinal.
"""

from __future__ import annotations

import functools
import io
import math
from dataclasses import dataclass

import numpy as np
from PIL import Image

SIZE = 480
KM_PER_PX = 140.0 / SIZE
# Published boundaryBox (EPSG:4326), upper-left and lower-right corners
LON0, LAT0 = 103.342685, 1.97854
LON1, LAT1 = 104.602315, 0.719515
# The island view (the familiar weather.gov.sg picture): columns 83..299, rows 193..312
ISLAND = (83, 193, 300, 313)            # PIL box: left, top, right (exclusive), bottom (exclusive)

# Official legend (data.gov.sg API spec "Rainfall intensity legend"), level 1..33
LEGEND: tuple[tuple[int, int, int], ...] = (
    (0, 255, 255), (0, 239, 239), (0, 209, 213), (0, 186, 191), (0, 151, 154), (0, 131, 125),
    (0, 128, 69), (0, 137, 56), (0, 162, 53), (0, 183, 41), (0, 202, 17), (0, 218, 13),
    (0, 245, 7), (0, 255, 0), (67, 255, 65), (72, 255, 70), (255, 255, 59), (255, 255, 0),
    (255, 240, 0), (255, 220, 0), (255, 198, 0), (255, 178, 0), (255, 165, 0), (255, 138, 0),
    (255, 114, 0), (255, 73, 0), (255, 31, 0), (229, 0, 0), (193, 0, 0), (182, 0, 106),
    (210, 0, 165), (212, 0, 170), (255, 0, 255),
)
# NEA's words: levels 1-11 Light, 12-16 Light to Moderate, 17-20 Moderate, 21-25 Moderate to Heavy, 26-33 Heavy
CATEGORIES = ((1, "light"), (12, "light to moderate"), (17, "moderate"), (21, "moderate to heavy"), (26, "heavy"))
# "Rain" (at home, in the forecast and its check) = level 8 or more. Checked against the 91 rain gauges
# (29 days, 2026-11): with any echo the gauge is wet only 23% of the time (drizzle under the gauge's
# 0.2 mm step, or rain that dries before it lands); from level 8 it is wet 51% of the time and those
# frames hold 71% of all wet gauge readings. Level 17+ ("moderate") is wet 90%, 7+ mm/h.
RAIN_LEVEL = 8
MODERATE = 17
MAX_UNKNOWN = 0.05       # more off-legend rain pixels than this: not a radar frame we understand
MIN_UNKNOWN = 50         # ...but a few stray pixels in a nearly dry frame are fine

_PACKED = np.array([r << 16 | g << 8 | b for r, g, b in LEGEND], dtype=np.int64)
_ORDER = np.argsort(_PACKED)
_SORTED = _PACKED[_ORDER]
_LUT = np.zeros((34, 4), dtype=np.uint8)            # level -> RGBA (0 = transparent)
for _i, (_r, _g, _b) in enumerate(LEGEND, 1):
    _LUT[_i] = (_r, _g, _b, 255)


class RadarError(Exception):
    """A frame that cannot be read as an NEA radar image."""


@dataclass(frozen=True, slots=True)
class Decoded:
    levels: np.ndarray       # uint8 (480, 480), 0 = no rain, 1..33 = NEA level
    unknown: int             # opaque pixels whose colour is not in the legend (snapped to nearest)


def decode(png: bytes) -> Decoded:
    """PNG bytes -> rain levels. Opaque = alpha > 0; the palette order and the transparent
    index's RGB differ per image, so only the RGBA values are trusted."""
    try:
        im = Image.open(io.BytesIO(png))
        if im.size != (SIZE, SIZE):                  # before load(): never decode a huge image
            raise RadarError(f"unexpected size {im.size}")
        im.load()
    except RadarError:
        raise
    except Exception as e:  # noqa: BLE001 -- Pillow raises many types for a bad file
        raise RadarError(f"not a PNG ({e.__class__.__name__})") from None
    a = np.asarray(im.convert("RGBA"), dtype=np.uint8)
    opaque = a[..., 3] > 0
    packed = (a[..., 0].astype(np.int64) << 16) | (a[..., 1].astype(np.int64) << 8) | a[..., 2]
    levels = np.zeros((SIZE, SIZE), dtype=np.uint8)
    if not opaque.any():
        return Decoded(levels, 0)
    vals = packed[opaque]
    pos = np.clip(np.searchsorted(_SORTED, vals), 0, len(_SORTED) - 1)
    exact = _SORTED[pos] == vals
    lv = (_ORDER[pos] + 1).astype(np.uint8)
    unknown = int((~exact).sum())
    if unknown > max(MIN_UNKNOWN, MAX_UNKNOWN * len(vals)):
        raise RadarError(f"{unknown} of {len(vals)} rain pixels are not legend colours")
    if unknown:
        # Snap each distinct colour once (a few dozen), never one row per pixel (memory on a Pi)
        u, inv = np.unique(vals[~exact], return_inverse=True)
        rgb = np.stack([(u >> 16) & 255, (u >> 8) & 255, u & 255], axis=1)
        legend = np.array(LEGEND, dtype=np.int64)
        d = ((rgb[:, None, :] - legend[None, :, :]) ** 2).sum(axis=2)
        lv[~exact] = (d.argmin(axis=1) + 1).astype(np.uint8)[inv]
    levels[opaque] = lv
    return Decoded(levels, unknown)


def colourise(levels: np.ndarray, alpha: int = 255) -> Image.Image:
    """Levels -> RGBA image in NEA's colours (transparent where dry)."""
    rgba = _LUT[levels].copy()
    if alpha != 255:
        rgba[..., 3] = np.where(levels > 0, alpha, 0).astype(np.uint8)
    return Image.fromarray(rgba)


def to_px(lat: float, lon: float) -> tuple[float, float]:
    """(lat, lon) -> (x, y) pixel position in the 480x480 frame (float, may be outside)."""
    return (lon - LON0) / (LON1 - LON0) * SIZE, (LAT0 - lat) / (LAT0 - LAT1) * SIZE


def category(level: int) -> str:
    word = "none"
    for start, name in CATEGORIES:
        if level >= start:
            word = name
    return word


@functools.lru_cache(maxsize=32)
def _disc(cx: float, cy: float, radius_km: float) -> np.ndarray:
    r = radius_km / KM_PER_PX
    yy, xx = np.mgrid[0:SIZE, 0:SIZE]
    m = (xx - cx) ** 2 + (yy - cy) ** 2 <= r * r
    m.setflags(write=False)
    return m


def disc(cx: float, cy: float, radius_km: float) -> np.ndarray:
    """Boolean mask of the pixels within radius_km of (cx, cy) (cached, read-only)."""
    return _disc(float(cx), float(cy), float(radius_km))


def bearing(dx: float, dy: float) -> float:
    """Image displacement -> compass bearing in degrees (0 = north, 90 = east)."""
    return math.degrees(math.atan2(dx, -dy)) % 360
