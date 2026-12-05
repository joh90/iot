"""Phase 11 /rain: radar decode, nowcast, GIF, outlook, drying, recorder, card, /rain and chat routing.
Never the real data.gov.sg, Open-Meteo or Telegram."""
from __future__ import annotations

import asyncio
import io
import shutil
import subprocess
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pytest
from PIL import Image

from iotbot.outside import nowcast, outlook, radar, rainmap
from iotbot.outside.nea import NeaClient
from iotbot.outside.rain import RadarArchive, Rain, nea_window
from iotbot.outside.weather import Outside
from iotbot.store import JsonlLog
from tests.test_outside import FIX, Clock

SGT = ZoneInfo("Asia/Singapore")
AT = datetime(2026, 10, 15, 2, 20, tzinfo=SGT)


@pytest.fixture(autouse=True)
def no_throttle(monkeypatch):
    from iotbot.outside import nea as mod
    monkeypatch.setattr(mod, "MAX_CALLS", 1000)


def png(levels: np.ndarray, extra: dict[tuple[int, int], tuple[int, int, int, int]] | None = None) -> bytes:
    """A data.gov.sg-like frame: legend colours where it rains, transparent white elsewhere."""
    rgba = np.zeros((radar.SIZE, radar.SIZE, 4), dtype=np.uint8)
    rgba[..., :3] = 255                                   # the transparent index is white
    for lv in range(1, 34):
        m = levels == lv
        rgba[m] = (*radar.LEGEND[lv - 1], 255)
    for (y, x), c in (extra or {}).items():
        rgba[y, x] = c
    buf = io.BytesIO()
    Image.fromarray(rgba).save(buf, "PNG")
    return buf.getvalue()


def blob(cx: float, cy: float, r: float = 12, level: int = 18) -> np.ndarray:
    yy, xx = np.mgrid[0:radar.SIZE, 0:radar.SIZE]
    out = np.zeros((radar.SIZE, radar.SIZE), dtype=np.uint8)
    out[(xx - cx) ** 2 + (yy - cy) ** 2 <= r * r] = level
    return out


# ---- radar ------------------------------------------------------------------------------

def test_decode_reads_levels_from_rgba_and_snaps_unknown_colours():
    lv = np.zeros((radar.SIZE, radar.SIZE), dtype=np.uint8)
    lv[10, 10], lv[10, 11], lv[200, 300] = 1, 17, 33
    lv[300:310, 300:310] = 5
    d = radar.decode(png(lv, {(5, 5): (254, 254, 60, 255)}))           # almost level 17
    assert d.levels[10, 10] == 1 and d.levels[10, 11] == 17 and d.levels[200, 300] == 33
    assert d.levels[5, 5] == 17 and d.unknown == 1
    assert int((d.levels > 0).sum()) == 104                             # white transparent pixels stay dry
    sparse = np.zeros((radar.SIZE, radar.SIZE), dtype=np.uint8)
    sparse[50, 50] = 9
    d = radar.decode(png(sparse, {(60, 60): (1, 2, 3, 255)}))          # nearly dry, one stray pixel: kept
    assert d.unknown == 1 and d.levels[50, 50] == 9


def test_a_frame_of_unknown_colours_is_refused_without_a_memory_spike():
    rgba = np.zeros((radar.SIZE, radar.SIZE, 4), dtype=np.uint8)
    rgba[...] = (1, 2, 3, 255)                                           # opaque, not a legend colour
    rgba[:5, :5] = (*radar.LEGEND[0], 255)
    buf = io.BytesIO()
    Image.fromarray(rgba).save(buf, "PNG")
    with pytest.raises(radar.RadarError, match="not legend colours"):
        radar.decode(buf.getvalue())
    big = io.BytesIO()
    Image.new("RGBA", (4000, 4000)).save(big, "PNG")
    with pytest.raises(radar.RadarError, match="unexpected size"):
        radar.decode(big.getvalue())


def test_decode_refuses_what_is_not_a_radar_frame():
    with pytest.raises(radar.RadarError):
        radar.decode(b"not a png")
    buf = io.BytesIO()
    Image.new("RGBA", (217, 120)).save(buf, "PNG")
    with pytest.raises(radar.RadarError):
        radar.decode(buf.getvalue())


def test_geometry_matches_the_published_box_and_the_island_crop():
    assert radar.to_px(radar.LAT0, radar.LON0) == (0, 0)
    x, y = radar.to_px(radar.LAT1, radar.LON1)
    assert round(x) == round(y) == radar.SIZE
    x, y = radar.to_px(1.4723, 103.5605)                                 # the island view's corner
    assert abs(x - radar.ISLAND[0]) < 1 and abs(y - radar.ISLAND[1]) < 1
    assert radar.category(0) == "none" and radar.category(12) == "light to moderate" and radar.category(33) == "heavy"
    assert round(radar.bearing(1, 0)) == 90 and round(radar.bearing(0, -1)) == 0


# ---- nowcast ----------------------------------------------------------------------------

def test_motion_follows_a_moving_blob_and_a_still_field_does_not_move():
    frames = [blob(200 + 3 * i, 240 + i, r=20) for i in range(7)]
    m = nowcast.motion(frames)
    assert abs(m.dx - 3) < 0.5 and abs(m.dy - 1) < 0.5 and m.pairs > 0
    assert round(m.towards) == 108                                        # 3 east, 1 south: ESE
    still = nowcast.motion([blob(200, 240, r=20)] * 7)
    assert (still.dx, still.dy) == (0, 0)
    assert nowcast.motion([blob(200, 240, r=3)] * 7) is nowcast.STILL     # too little rain to tell


def test_rain_coming_from_the_west_gives_an_eta_and_a_chance():
    home = (240.0, 240.0)
    frames = [blob(150 + 3 * i, 240, r=15) for i in range(7)]           # 3 px per 5 min, eastward
    nc = nowcast.nowcast(frames, home, 5.0)
    assert nc.now_cover == 0 and not nc.persist
    assert nc.nearest_km is not None and round(nc.nearest_from) in range(260, 281)   # to the west
    assert len(nc.frames) == nowcast.PRED_STEPS == 12
    for x0 in (100, 150, 200, 230):                                       # "next 60" includes the first 30
        far = nowcast.nowcast([blob(x0 + 3 * i, 240, r=15) for i in range(7)], home, 5.0)
        assert far.p60 >= far.p30
    edge = nowcast.nowcast([blob(240 + 15, 240, r=2)] * 7, home, 5.0)        # a speck inside the ring
    assert 0 < edge.now_cover < nowcast.COVER
    raining = nowcast.nowcast([blob(240, 240, r=40)] * 7, home, 5.0)
    assert raining.persist and raining.now_cover == 1.0 and raining.p30 == 1.0 and raining.eta_min == 0
    dry = nowcast.nowcast([np.zeros((radar.SIZE, radar.SIZE), np.uint8)] * 7, home, 5.0)
    assert dry.p30 == dry.p60 == 0 and dry.nearest_km is None and dry.eta_min is None


def test_an_approaching_blob_gets_the_right_eta_and_a_receding_one_none():
    home = (240.0, 240.0)
    # 3 px per 5 min eastward; newest edge at x=203, the 5 km ring (~17 px) at x=223: ~7 steps, 2% cover by ~8
    coming = nowcast.nowcast([blob(170 + 3 * i, 240, r=15) for i in range(7)], home, 5.0)
    assert coming.motion.dx == pytest.approx(3) and coming.motion.dy == pytest.approx(0)
    assert coming.eta_min == 40                                        # minutes, not steps
    assert 0 < coming.p30 <= coming.p60 <= 1
    going = nowcast.nowcast([blob(170 - 3 * i, 240, r=15) for i in range(7)], home, 5.0)
    assert going.motion.dx == pytest.approx(-3)
    assert going.eta_min is None and going.p30 == going.p60 == 0      # moving away: no rain at home


def test_unrelated_speckle_gives_no_motion():
    rng = np.random.default_rng(3)
    frames = []
    for _ in range(7):
        lv = np.zeros((radar.SIZE, radar.SIZE), dtype=np.uint8)
        idx = rng.integers(0, radar.SIZE, size=(400, 2))
        lv[idx[:, 0], idx[:, 1]] = rng.integers(1, 6, size=400)
        frames.append(lv)
    assert nowcast.motion(frames) is nowcast.STILL
    assert nowcast.motion([blob(150, 240, r=15), blob(153, 240, r=15), blob(156, 240, r=15)]) is nowcast.STILL


def test_shifted_moves_and_fills_with_dry():
    a = np.zeros((radar.SIZE, radar.SIZE), np.uint8)
    a[100, 100] = 5
    b = nowcast.shifted(a, 3.4, -2.6)
    assert b[97, 103] == 5 and int(b.sum()) == 5
    assert int(nowcast.shifted(a, 1000, 0).sum()) == 0


def test_cover_at_matches_moving_the_whole_disc():
    rain = blob(250, 250, r=30) > 0
    mask = radar.disc(240, 240, 5.0)
    for dx, dy in ((0, 0), (10, -5), (-30, 40), (-300, 0)):
        moved = nowcast.shifted(mask.astype(np.uint8), dx, dy).astype(bool)
        brute = 0.0 if moved.sum() < mask.sum() // 2 else float(rain[moved].mean())
        assert nowcast._cover_at(rain, mask, dx, dy) == pytest.approx(brute)


# ---- GIF --------------------------------------------------------------------------------

def test_gif_has_every_frame_holds_and_a_fixed_palette():
    obs = [(AT - timedelta(minutes=5 * (12 - i)), blob(200 + i, 250, r=20)) for i in range(13)]
    pred = [blob(215 + i, 250, r=20) for i in range(6)]
    hours = [rainmap.Hour(f"{h:02d}", p, d) for h, p, d in
             ((2, 80, "rain"), (3, 40, "night"), (4, 10, "night"), (5, 5, "night"), (6, 5, "night"), (7, 20, "fair"))]
    g = rainmap.gif(rainmap.load_base(), obs, pred, (240, 250), 5.0, hours, "Next 6 h")
    im = Image.open(io.BytesIO(g))
    assert im.format == "GIF" and im.size == (rainmap.MAP_W, rainmap.MAP_H + rainmap.STRIP_H)
    assert im.n_frames == 13 + (rainmap.HOLD - 1) + 6 + (rainmap.HOLD - 1)
    assert len(g) < 3_000_000
    pal = {tuple(c) for c in rainmap.PALETTE}
    for k in range(im.n_frames):
        im.seek(k)
        assert im.info["duration"] == rainmap.FRAME_MS
        assert {c for _, c in im.convert("RGB").getcolors(4096)} <= pal
    im.seek(12)                                                   # the newest frame: the blob centre in NEA colours
    x = round((212 - radar.ISLAND[0]) * rainmap.SCALE + rainmap.SCALE / 2)
    y = round((250 - radar.ISLAND[1]) * rainmap.SCALE + rainmap.SCALE / 2)
    assert im.convert("RGB").getpixel((x, y)) == radar.LEGEND[18 - 1]                # blob() is level 18
    still = rainmap.gif(rainmap.load_base(), obs[-1:], [], (240, 250), 5.0, [], "Next 6 h")
    assert Image.open(io.BytesIO(still)).n_frames == rainmap.HOLD


# ---- outlook and drying -----------------------------------------------------------------

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
async def test_the_card_is_an_mp4_telegram_keeps_sharp(tmp_path):
    clock = Clock(AT.timestamp())
    r, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), clock)
    r.ffmpeg = shutil.which("ffmpeg")
    await r.warm()
    card = await r.card()
    assert card.filename == "rain.mp4" and card.gif[4:8] == b"ftyp"            # an MP4, not Telegram's GIF path
    info = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height,nb_frames,"
                           "pix_fmt", "-of", "csv=p=0", "-"], input=card.gif, capture_output=True, check=True)
    codec, w, h, pix, n = info.stdout.decode().strip().split(",")
    assert codec == "h264" and pix == "yuv420p" and int(w) % 2 == 0 and int(h) % 2 == 0
    assert int(w) >= rainmap.MAP_W and int(n) == 13 + (rainmap.HOLD - 1) + nowcast.PRED_STEPS + (rainmap.HOLD - 1)
    for broken in ("/nonexistent/ffmpeg", shutil.which("false")):               # missing, or dies mid-stream
        r.ffmpeg = broken
        r._last = r._gif_cache = None
        card = await r.card()
        assert card.filename == "rain.gif" and Image.open(io.BytesIO(card.gif)).size[0] == -(-rainmap.MAP_W // 3)


def test_rain_is_enlarged_as_smooth_contours_not_blocks():
    lv = blob(200, 250, r=12)
    smooth = rainmap.smooth_levels(lv)
    crop = lv[radar.ISLAND[1]:radar.ISLAND[3], radar.ISLAND[0]:radar.ISLAND[2]]
    blocks = np.repeat(np.repeat(crop, rainmap.SCALE, axis=0), rainmap.SCALE, axis=1)
    assert smooth.shape == blocks.shape == (rainmap.MAP_H, rainmap.MAP_W)
    assert abs(int((smooth > 0).sum()) - int((blocks > 0).sum())) < 0.1 * int((blocks > 0).sum())   # same area
    assert (smooth != blocks).any()                               # but not the staircase
    assert set(np.unique(smooth)) <= {0, *map(int, np.unique(crop))}   # only the levels that were there
    assert not rainmap.smooth_levels(np.zeros_like(lv)).any()


def om_hours(start: datetime, probs: list[int], rh: float = 65, wind: float = 12, ghi: float = 600):
    times = [(start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(len(probs))]
    n = len(probs)
    return {"time": times, "precipitation_probability": probs, "precipitation": [0] * n,
            "temperature_2m": [31] * n, "relative_humidity_2m": [rh] * n, "wind_speed_10m": [wind] * n,
            "shortwave_radiation": [ghi] * n}


def test_nea_text_maps_to_a_rough_chance():
    assert outlook.nea_pct("Thundery Showers") == 65 and outlook.nea_pct("Heavy Thundery Showers with Gusty Winds") == 75
    assert outlook.nea_pct("Partly Cloudy (Day)") == 5 and outlook.nea_pct("Light Showers") == 45
    assert outlook.nea_pct("Cloudy") == 15 and outlook.nea_pct("") is None and outlook.nea_pct(None) is None
    assert nea_window(65, 120) == pytest.approx(0.65) and 0.22 < nea_window(65, 30) < 0.25 and nea_window(None, 30) == 0


def test_drying_score_follows_the_weather():
    sunny = outlook.drying_score(31, 60, 12, 700)
    humid = outlook.drying_score(26, 95, 4, 0)
    assert sunny > 70 and humid < 10
    assert outlook.drying_label(sunny, 10, 13, 700) == "good"
    assert outlook.drying_label(sunny, 60, 13, 700) == "rain"                # rain vetoes
    assert outlook.drying_label(humid, 10, 23, 0) == "night"
    assert outlook.drying_label(40, 10, 13, 300) == "fair" and outlook.drying_label(10, 10, 13, 300) == "slow"


def test_blend_takes_the_most_worried_source_per_hour():
    now = datetime(2026, 12, 5, 10, 40, tzinfo=SGT)
    om = om_hours(datetime(2026, 12, 5, 9, 0), [10, 10, 10, 10, 30, 70, 20, 10, 10])
    nea24 = [(datetime(2026, 12, 5, 6, tzinfo=SGT), datetime(2026, 12, 5, 12, tzinfo=SGT), "Partly Cloudy (Day)"),
             (datetime(2026, 12, 5, 12, tzinfo=SGT), datetime(2026, 12, 5, 18, tzinfo=SGT), "Thundery Showers")]
    hours = outlook.blend(now, om, "Cloudy", nea24, 0.05)
    assert [h.start.hour for h in hours] == [10, 11, 12, 13, 14, 15]
    assert hours[0].rain_pct == 15                                         # NEA 2 h "Cloudy" beats 10% and radar 5%
    # Open-Meteo's row stamped 14:00 is the hour 13-14 (preceding hour): it counts for blocks 12, 13 and 14
    assert hours[2].rain_pct == 70 and hours[3].rain_pct == 70 and hours[4].rain_pct == 70
    assert hours[5].rain_pct == 65                                         # 15:00 block: "Thundery Showers" again
    assert hours[0].drying == "good" and hours[2].drying == "rain"
    assert outlook.blend(now, None, None, [], None)[0].drying == "-"       # nothing known: no drying claim


def test_laundry_line_gives_a_window_and_a_bring_in_time():
    now = datetime(2026, 12, 5, 9, 0, tzinfo=SGT)
    h = [outlook.HourOut(now + timedelta(hours=i), p, d, 70) for i, (p, d) in
         enumerate([(10, "good"), (15, "good"), (20, "fair"), (60, "rain"), (40, "fair"), (20, "night")])]
    line = outlook.laundry_line(h, False, None)
    assert line == "Laundry: good from now to 12:00, bring in by 11:45 (rain 60% from 12:00)."
    assert outlook.laundry_line(h, True, None) == "Laundry: raining at home now, keep it in."
    assert "in ~15 min" in outlook.laundry_line(h, False, 15)
    nights = [outlook.HourOut(now + timedelta(hours=i), 5, "night", 2) for i in range(6)]
    assert outlook.laundry_line(nights, False, None) == "Laundry: night, almost no drying until the morning."
    dawn = nights[:4] + [outlook.HourOut(now + timedelta(hours=4), 5, "slow", 20),
                         outlook.HourOut(now + timedelta(hours=5), 5, "fair", 40)]
    assert outlook.laundry_line(dawn, False, None) == "Laundry: night now; fair drying from 14:00."
    assert outlook.laundry_line(dawn[:5], False, None) == "Laundry: night now; slow drying from 13:00 (humid)."
    wet = [outlook.HourOut(now + timedelta(hours=i), 70, "rain", 50) for i in range(6)]
    assert "not a hanging time" in outlook.laundry_line(wet, False, None)
    assert outlook.laundry_line([], False, None) == "Laundry: no outlook right now."


def test_laundry_line_edge_cases():
    t = datetime(2026, 12, 5, 9, 0, tzinfo=SGT)

    def hrs(*spec, start=t):
        return [outlook.HourOut(start + timedelta(hours=i), p, d, 50) for i, (p, d) in enumerate(spec)]

    # Night, then rain before any drying hour: say rain, never "slow drying"
    assert outlook.laundry_line(hrs((5, "night"), (5, "night"), (70, "rain"), (20, "good")), False, None) == \
        "Laundry: night now; rain likely from 11:00 (70%)."
    # Rain before the window and again after it: the bring-in time is for the second spell
    assert outlook.laundry_line(hrs((60, "rain"), (10, "good"), (10, "good"), (65, "rain")), False, None) == \
        "Laundry: good from 10:00 to 12:00, bring in by 11:45 (rain 65% from 12:00)."
    # 20 min left in this hour: start from the next one
    h = hrs((10, "good"), (10, "good"), (60, "rain"), start=datetime(2026, 12, 5, 11, 0, tzinfo=SGT))
    assert outlook.laundry_line(h, False, None, datetime(2026, 12, 5, 11, 40, tzinfo=SGT)) == \
        "Laundry: good from 12:00 to 13:00, bring in by 12:45 (rain 60% from 13:00)."
    # No model data at all, or slow hours then night: no "slow for 6 h" claim
    assert outlook.laundry_line(hrs((None, "-"), (None, "-")), False, None) == \
        "Laundry: no drying outlook right now (models not available)."
    late = datetime(2026, 12, 5, 17, 0, tzinfo=SGT)
    assert outlook.laundry_line(hrs((10, "slow"), (10, "slow"), (5, "night"), start=late), False, None) == \
        "Laundry: slow drying until 19:00 (humid), then night."
    assert outlook.blend(t, None, None, [], None)[0].rain_pct is None                  # nothing known: no 0%


async def test_open_meteo_caches_and_serves_stale_when_down():
    calls = []
    state = {"down": False}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["latitude"])
        if state["down"]:
            return httpx.Response(503)
        return httpx.Response(200, json={"hourly": om_hours(datetime(2026, 12, 5, 9), [10] * 12)})

    clock = Clock(1000.0)
    m = outlook.OpenMeteo(httpx.AsyncClient(transport=httpx.MockTransport(handler)), clock=clock)
    h, at = await m.hourly()
    assert h is not None and at == 1000.0 and calls == ["1.35"]               # the fixed Singapore centre only
    await m.hourly()
    assert len(calls) == 1
    clock.t += outlook.FRESH_S + 1
    state["down"] = True
    h2, at2 = await m.hourly()
    assert h2 is h and at2 == 1000.0 and len(calls) == 2                       # stale
    clock.t += outlook.STALE_MAX_S
    assert await m.hourly() == (None, 0.0)


# ---- archive, recorder and card ---------------------------------------------------------

def test_archive_saves_reads_packs_and_prunes(tmp_path):
    a = RadarArchive(tmp_path, SGT, keep_days=2)
    day1 = datetime(2026, 12, 1, 23, 55, tzinfo=SGT)
    a.save(day1, b"one")
    a.save(day1 + timedelta(minutes=10), b"two")                              # 00:05 next day
    assert [b for _, b in a.recent(day1 + timedelta(minutes=10), 5)] == [b"one", b"two"]
    a.tidy(datetime(2026, 12, 2).date())
    assert (tmp_path / "2026-12-01.zip").exists() and not (tmp_path / "2026-12-01").exists()
    assert (tmp_path / "2026-12-02").is_dir()
    assert [b for _, b in a.recent(day1 + timedelta(minutes=10), 5)] == [b"one", b"two"]
    a.save(day1 - timedelta(minutes=5), b"late")                              # 23:50, after the day was packed
    assert [b for _, b in a.recent(day1 + timedelta(minutes=10), 5)] == [b"late", b"one", b"two"]
    a.tidy(datetime(2026, 12, 3).date())                                      # repacked: nothing lost
    assert [b for _, b in a.recent(day1 + timedelta(minutes=10), 5)] == [b"late", b"one", b"two"]
    assert not (tmp_path / "2026-12-01").exists()
    (tmp_path / "2026-12-02.zip").write_bytes(b"not a zip")                    # a corrupt zip...
    a.save(datetime(2026, 12, 2, 1, 0, tzinfo=SGT), b"three")
    assert [b for _, b in a.recent(datetime(2026, 12, 2, 1, 0, tzinfo=SGT), 5)][-1] == b"three"   # ...hides no frames
    a.tidy(datetime(2026, 12, 4).date())
    assert not (tmp_path / "2026-12-01.zip").exists()                          # older than 2 days


class Radar:
    """data.gov.sg radar listing + the presigned image URLs, plus the recorded NEA feeds."""

    def __init__(self, frames: dict[datetime, bytes]):
        self.frames = frames
        self.calls: list[str] = []
        self.keys: list[str | None] = []
        self.image_down = False
        self.gauge_at = "2026-10-15T02:15:00+08:00"              # a fresh 5-min reading for the card

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/img/"):
            self.calls.append("image")
            if self.image_down:
                return httpx.Response(403)
            at = datetime.strptime(path[5:17], "%Y%m%d%H%M").replace(tzinfo=SGT)
            return httpx.Response(200, content=self.frames[at])
        feed = path.rsplit("/", 1)[-1]
        self.calls.append(feed)
        self.keys.append(request.headers.get("x-api-key"))
        if feed == "70km":
            recs = [{"timestamp": t.isoformat(), "image": {"url": f"https://dgs.s3.ap-southeast-1.amazonaws.com/img/{t:%Y%m%d%H%M}.png"}}
                    for t in sorted(self.frames, reverse=True)]
            if "date" not in request.url.params:
                recs = recs[:1]
            return httpx.Response(200, json={"code": 0, "data": {"records": recs}})
        body = (FIX / f"{feed}.json").read_bytes()
        if feed == "rainfall" and self.gauge_at:
            body = body.replace(b"2026-10-15T02:00:00+08:00", self.gauge_at.encode())
        return httpx.Response(200, content=body)


def make_rain(tmp_path, frames: dict[datetime, bytes], clock: Clock, om=None, key=""):
    srv = Radar(frames)
    nea = NeaClient(httpx.AsyncClient(transport=httpx.MockTransport(srv)), clock=clock, api_key=key)
    out = Outside(nea, "Asia/Singapore", home="Bedok", home_regions=("east",))

    def om_handler(request):
        return httpx.Response(200, json={"hourly": om or om_hours(datetime(2026, 10, 15, 0), [20] * 12)})

    meteo = outlook.OpenMeteo(httpx.AsyncClient(transport=httpx.MockTransport(om_handler)), clock=clock)
    r = Rain(nea, out, RadarArchive(tmp_path / "radar", SGT), JsonlLog(tmp_path / "logs", "radar"),
             "Asia/Singapore", meteo=meteo, clock=clock)
    r.ffmpeg = None                                     # GIF in tests: fast and needs no ffmpeg (see the MP4 test)
    return r, srv


def series(end: datetime, n: int, x0: float = 150, step: float = 3) -> dict[datetime, bytes]:
    return {end - timedelta(minutes=5 * (n - 1 - i)): png(blob(x0 + step * i, 300, r=15)) for i in range(n)}


async def test_recorder_warms_up_ticks_saves_and_logs(tmp_path):
    clock = Clock(AT.timestamp())
    frames = series(datetime(2026, 10, 15, 2, 15, tzinfo=SGT), 13)
    r, srv = make_rain(tmp_path, frames, clock)
    await r.warm()
    assert len(r.frames) == 13 and r.nc is not None
    assert len(list((tmp_path / "radar" / "2026-10-15").glob("*.png"))) == 13
    nxt = datetime(2026, 10, 15, 2, 20, tzinfo=SGT)
    srv.frames[nxt] = png(blob(189, 300, r=15))
    clock.t = (nxt + timedelta(seconds=90)).timestamp()
    assert await r.tick() is True and r.frames[-1][0] == nxt
    assert await r.tick() is True and srv.calls.count("image") == 14             # nothing new: no download
    assert r.status().startswith("Radar: last frame 02:20 (1 min ago), 13 in memory")
    logs = [json.loads(x) for x in (tmp_path / "logs").glob("radar-*.jsonl").__next__().read_text().splitlines()]
    full = [x for x in logs if x["kind"] == "frame" and not x.get("filled")]
    filled = [x for x in logs if x.get("filled")]                               # the warm-start frames: truth only
    assert len(full) == 1 and len(filled) == 13 and [x["kind"] for x in logs].count("outlook") == 1
    assert full[0]["p30"] >= 0 and "dx" in full[0] and full[0]["frames"] == 7
    assert all("p30" not in x and "cover" in x for x in filled)
    assert srv.keys and all(k is None for k in srv.keys)                         # keyless by default


async def test_a_missing_image_is_skipped_and_retried_next_poll(tmp_path):
    clock = Clock(AT.timestamp())
    r, srv = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 1), clock)
    srv.image_down = True
    assert await r.tick() is False and not r.frames
    srv.image_down = False
    assert await r.tick() is True and len(r.frames) == 1


async def test_card_caption_has_every_line_and_a_gif(tmp_path):
    clock = Clock(AT.timestamp())
    r, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), clock)
    await r.warm()
    card = await r.card()
    lines = card.caption.splitlines()
    assert lines[0] == "Rain map 02:20 (last hour + 60 min forecast, rough)"
    assert lines[2].startswith("Home (5 km): dry, nearest rain") and "moving E" in lines[2]
    assert lines[3].startswith("Next 30 min: ") and lines[3].endswith("(rough)")
    assert any(x.startswith("NEA 2 h, Bedok: ") for x in lines)
    assert any(x.startswith("Gauges within 5 km: ") for x in lines)
    assert any(x.startswith("Laundry: ") for x in lines)
    assert lines[-1].startswith("Data: data.gov.sg") and "OpenStreetMap" in lines[-1]
    assert card.summary in card.caption and "Data:" not in card.summary
    assert Image.open(io.BytesIO(card.gif)).format == "GIF"
    assert await r.card() is card                                               # reused within a minute


async def test_a_card_waits_for_the_new_frames_nowcast(tmp_path):
    clock = Clock(AT.timestamp())
    r, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), clock)
    await r.warm()
    await r._render_task
    ready = r._ready[1]
    at, r.nc_at = r.nc_at, None                                  # a new frame is in, its nowcast still running
    await r._work.acquire()
    assert await r.card() is ready                               # busy: the last finished card, at once
    r._ready = None                                              # nothing finished yet (just started)
    task = asyncio.create_task(r.card())
    await asyncio.sleep(0)
    assert not task.done()                                       # waits instead of building without a forecast
    r.nc_at = at
    r._work.release()
    assert "Next 30 min: " in (await task).caption
    r._last, r.nc_at = None, None                                # the nowcast failed: say so plainly
    assert "radar forecast updating" in (await r.card()).caption


async def test_the_gif_is_built_in_the_background_and_reused(tmp_path):
    clock = Clock(AT.timestamp())
    r, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), clock)
    await r.warm()
    assert r._render_task is not None
    await r._render_task
    built = r._gif_cache[1]
    assert (await r.card()).gif is built                         # /rain waits only for the caption
    assert (await r.summary()).startswith("Rain map 02:20")


async def test_a_full_disk_does_not_lose_frames(tmp_path):
    clock = Clock(AT.timestamp())
    r, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), clock)

    def full(*a):
        raise OSError(28, "No space left on device")
    r.archive.save = full
    await r.warm()
    assert len(r.frames) == 13 and r.nc is not None


async def test_stale_gauges_and_old_frames_are_left_out(tmp_path):
    clock = Clock(AT.timestamp())
    r, srv = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), clock)
    srv.gauge_at = "2026-10-15T01:40:00+08:00"                   # NEA down: an old cached reading
    await r.warm()
    card = await r.card()
    assert "Gauges" not in card.caption
    # a frame from 3 hours earlier is in memory: the GIF keeps only the last hour
    r.frames[0] = (AT - timedelta(hours=3), r.frames[0][1])
    r._last = None
    assert Image.open(io.BytesIO((await r.card()).gif)).n_frames == 12 + rainmap.HOLD - 1 + nowcast.PRED_STEPS + rainmap.HOLD - 1


async def test_a_late_frame_keeps_polling_and_a_gap_is_filled(tmp_path):
    clock = Clock(datetime(2026, 10, 15, 2, 4, 0, tzinfo=SGT).timestamp())
    frames = series(datetime(2026, 10, 15, 2, 0, tzinfo=SGT), 4)
    r, srv = make_rain(tmp_path, {t: b for t, b in frames.items() if t < datetime(2026, 10, 15, 1, 55, tzinfo=SGT)},
                       clock)
    await r.warm()
    assert r.frames[-1][0] == datetime(2026, 10, 15, 1, 50, tzinfo=SGT)
    srv.frames = dict(frames)                                    # 01:55 and 02:00 arrive late, 02:05 not yet
    clock.t = datetime(2026, 10, 15, 2, 6, 30, tzinfo=SGT).timestamp()
    assert await r.tick() is False                               # the 02:00 frame is older than the 02:05 slot
    assert [f[0].strftime("%H%M") for f in r.frames][-2:] == ["0155", "0200"]   # 01:55 filled from the listing
    assert len(r.consecutive()) == 4


async def test_card_without_radar_still_answers_and_says_so(tmp_path):
    clock = Clock(AT.timestamp())
    r, _ = make_rain(tmp_path, {}, clock)
    card = await r.card()
    assert card.gif is None and card.caption.startswith("Rain 02:20 (no radar right now)")
    assert "Home (5 km): radar not available right now" in card.caption
    old, _ = make_rain(tmp_path / "old", series(datetime(2026, 10, 15, 1, 50, tzinfo=SGT), 3), clock)
    await old.warm()
    c = await old.card()
    assert c.caption.startswith("Rain map 01:50 (radar 30 min old, NEA late)") and "Next 30 min" not in c.caption


async def test_api_key_is_sent_when_set(tmp_path):
    clock = Clock(AT.timestamp())
    r, srv = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 1), clock, key="k-123")
    await r.tick()
    assert srv.keys and set(srv.keys) == {"k-123"}
    assert r.nea.max_calls == 10


# ---- config ------------------------------------------------------------------------------

def test_rain_settings_are_checked_and_private(tmp_path):
    from iotbot.config import ConfigError, load_settings
    base = {"BOT_TOKEN": "1:x"}
    s = load_settings(environ=base, base_dir=tmp_path)
    assert s.rain and s.home_latlon is None and s.rain_radius_km == 5 and s.datagov_api_key == ""
    s = load_settings(environ=base | {"HOME_LATLON": "1.30, 103.90", "DATAGOV_API_KEY": "abc-123",
                                      "RAIN": "off", "RAIN_RADIUS_KM": "3"}, base_dir=tmp_path)
    assert s.home_latlon == (1.30, 103.90) and not s.rain and s.rain_radius_km == 3
    assert "abc-123" not in repr(s) and "103.9" not in repr(s)
    for bad in ({"HOME_LATLON": "1.3"}, {"HOME_LATLON": "40.7,-74.0"}, {"RAIN": "maybe"},
                {"RAIN_RADIUS_KM": "50"}, {"DATAGOV_API_KEY": "a b"}):
        with pytest.raises(ConfigError):
            load_settings(environ=base | bad, base_dir=tmp_path)


# ---- /rain and chat ----------------------------------------------------------------------

def test_rain_rule_replaces_the_weather_rule_only_when_on(tmp_path):
    from iotbot.llm import assistant as asst
    from tests.test_ac_service import make_ctx
    assert asst.OUTSIDE_RULE in asst.RULES and asst.RAIN_RULE not in asst.RULES
    a = make_ctx(tmp_path).assistant
    a.rain_card = True
    assert asst.RAIN_RULE in a.system_prompt() and asst.OUTSIDE_RULE not in a.system_prompt()
    a.rain_card = False
    assert asst.OUTSIDE_RULE in a.system_prompt() and asst.RAIN_RULE not in a.system_prompt()


def test_the_promise_net_needs_delivery_words():
    from iotbot.bot.chat import RAIN_PROMISE_RE
    for said in ("The rain card will come right after my reply.", "Here's the rain map.", "Sending the rain card now."):
        assert RAIN_PROMISE_RE.search(said), said
    for said in ("The rain map shows the east is wet.", "Ask /rain for the rain map anytime", "The aircon is on."):
        assert not RAIN_PROMISE_RE.search(said), said


async def test_rain_command_sends_the_gif_and_reuses_the_file_id(tmp_path):
    from iotbot.bot import handlers as hd
    from tests.test_ac_service import make_ctx
    from tests.test_bot import make_update
    from tests.test_chat import tg_context

    ctx = make_ctx(tmp_path)
    clock = Clock(AT.timestamp())
    ctx.rain, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), clock)
    await ctx.rain.warm()
    u = make_update(111)
    sent = SimpleNamespace(animation=SimpleNamespace(file_id="F1"))
    u.effective_message.reply_animation = AsyncMock(return_value=sent)
    u.effective_message.get_bot = lambda: SimpleNamespace(send_chat_action=AsyncMock())
    u.effective_message.chat_id = 111
    await hd.cmd_rain(u, tg_context(ctx))
    first = u.effective_message.reply_animation.call_args
    assert first[1]["caption"].startswith("Rain map 02:20") and first[0][0].__class__.__name__ == "InputFile"
    await hd.cmd_rain(u, tg_context(ctx))
    assert u.effective_message.reply_animation.call_args[0][0] == "F1"
    ctx.rain = None
    u2 = make_update(111)
    await hd.cmd_rain(u2, tg_context(ctx))
    assert "switched off" in u2.effective_message.reply_text.call_args[0][0]


async def test_a_weather_question_gets_the_card_and_drops_the_models_numbers(tmp_path):
    from iotbot.bot import handlers as hd
    from iotbot.llm.world import RainTools
    from tests.test_ac_service import make_ctx
    from tests.test_chat import say, tg_context
    from tests.test_llm import FakeServer, call, completion

    ctx = make_ctx(tmp_path)
    clock = Clock(AT.timestamp())
    ctx.rain, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), clock)
    await ctx.rain.warm()
    ctx.assistant.providers = [p for p in ctx.assistant.providers if getattr(p, "__self__", None).__class__.__name__
                               != "RainTools"]
    ctx.assistant.add_tools(RainTools(ctx.rain).tools)
    ctx.assistant.llm = FakeServer([completion(calls=[call("rain", {})]),
                                    completion("It is 90% likely to rain.")]).client()
    u = say("how's the weather?")
    u.effective_message.reply_animation = AsyncMock(return_value=SimpleNamespace(animation=None))
    u.effective_message.get_bot = lambda: SimpleNamespace(send_chat_action=AsyncMock())
    u.effective_message.chat_id = 111
    await hd.on_text(u, tg_context(ctx))
    assert u.effective_message.reply_animation.await_count == 1
    assert not u.effective_message.reply_text.await_count                        # the model's "90%" never goes out
    seen = ctx.assistant.chats[111].exchanges[-1][-1]["content"]
    assert seen.startswith("(sent the rain card") and "90%" not in seen          # history = what was shown


async def rain_chat(tmp_path, replies, text):
    from iotbot.bot import handlers as hd
    from iotbot.llm.world import RainTools
    from tests.test_ac_service import make_ctx
    from tests.test_chat import say, tg_context
    from tests.test_llm import FakeServer

    ctx = make_ctx(tmp_path)
    ctx.rain, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), Clock(AT.timestamp()))
    await ctx.rain.warm()
    ctx.assistant.providers = [p for p in ctx.assistant.providers if getattr(p, "__self__", None).__class__.__name__
                               != "RainTools"]
    ctx.assistant.add_tools(RainTools(ctx.rain).tools)
    ctx.assistant.llm = FakeServer(replies).client()
    u = say(text)
    u.effective_message.reply_animation = AsyncMock(return_value=SimpleNamespace(animation=None))
    u.effective_message.get_bot = lambda: SimpleNamespace(send_chat_action=AsyncMock())
    u.effective_message.chat_id = 111
    await hd.on_text(u, tg_context(ctx))
    return u


async def test_a_short_reply_about_the_card_is_not_a_fake_claim(tmp_path):
    from tests.test_llm import call, completion
    u = await rain_chat(tmp_path, [completion(calls=[call("rain", {})]), completion("Here's the rain card below.")],
                        "is it raining?")
    assert u.effective_message.reply_animation.await_count == 1
    assert not any("Nothing was changed" in str(c) for c in u.effective_message.reply_text.call_args_list)


def test_only_the_rain_card_clauses_are_forgiven():
    from iotbot.llm import loop
    for fake in ("I've turned off the aircon. Here's the rain map.", "Office aircon turned off. Rain card below.",
                 "Bedroom aircon: set to 23.", "Office aircon - turned off.",
                 "I have turned on the bedroom aircon; the rain map is on its way."):
        assert loop.claims(loop.without_rain_card(fake)), fake
    for fine in ("Here's the rain card below.", "The rain card is below, and it looks dry."):
        assert not loop.claims(loop.without_rain_card(fine)), fine


async def test_a_fake_action_next_to_the_rain_card_is_still_caught(tmp_path):
    from tests.test_llm import call, completion
    u = await rain_chat(tmp_path, [completion(calls=[call("rain", {})]),
                                   completion("I have turned on the office aircon; the rain map is on its way.")],
                        "turn on the aircon, is it raining?")
    said = " ".join(str(c) for c in u.effective_message.reply_text.call_args_list)
    assert "Nothing was changed" in said and "turned on" not in said


async def test_a_change_and_a_rain_question_get_both_cards(tmp_path):
    from tests.test_llm import call, completion
    u = await rain_chat(tmp_path, [completion(calls=[call("rain", {}), call("set_device", {"device": "office_ac",
                                                                                         "power": True})]),
                                   completion("Ready to turn it on.")], "turn on the office aircon, will it rain?")
    assert u.effective_message.reply_animation.await_count == 1
    assert any("office_ac" in str(c).lower() for c in u.effective_message.reply_text.call_args_list)  # the action card


async def test_a_failed_upload_still_sends_the_numbers(tmp_path):
    from telegram.error import BadRequest
    from tests.test_llm import call, completion
    from iotbot.bot import raincard
    r, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), Clock(AT.timestamp()))
    await r.warm()
    msg = SimpleNamespace(chat_id=1, get_bot=lambda: SimpleNamespace(send_chat_action=AsyncMock()),
                          reply_animation=AsyncMock(side_effect=BadRequest("too big")), reply_text=AsyncMock())
    assert await raincard.send(msg, r) is True
    assert msg.reply_text.call_args[0][0].startswith("Rain map 02:20")
    del call, completion


# ---- calibration --------------------------------------------------------------------------

def test_calibration_row_apply_and_fit():
    from iotbot.outside import calibrate
    assert calibrate.row(0.5, True, 0.25, None) == [1.0, 0.5, 1.0, 0.5, 1.0]
    assert calibrate.row(0.0, False, 0.0, 12.0) == [1.0, 0.0, 0.0, 0.0, 0.4]
    assert calibrate.apply(None, [1.0]) is None and calibrate.apply([1.0], [1.0, 2.0]) is None
    assert calibrate.apply([0.0, 0, 0, 0, 0], [1, 0.5, 1, 0.5, 1]) == 0.5
    rng = np.random.default_rng(1)
    x = np.column_stack([np.ones(4000), rng.random(4000)])
    y = (rng.random(4000) < x[:, 1]).astype(float)                       # true chance = the feature
    w = calibrate.fit_logistic(x, y)
    assert calibrate.apply(list(w), [1.0, 0.9]) == pytest.approx(0.88, abs=0.05)


def frame_rows(n: int, start: datetime, rain_every: int = 40) -> list[dict]:
    out = []
    for i in range(n):
        wet = (i // 6) % (rain_every // 6) == 0
        out.append({"kind": "frame", "at": (start + timedelta(minutes=5 * i)).isoformat(), "p30": 0.8 if wet else 0.1,
                    "p60": 0.5 if wet else 0.1, "persist": wet, "cover": 0.3 if wet else 0.0,
                    "near_km": 0.0 if wet else 20.0})
    return out


def test_refit_needs_enough_data_and_skips_gaps():
    from iotbot.outside import calibrate
    rows = frame_rows(3000, AT)
    fit = calibrate.refit(rows, nowcast.COVER)
    assert fit is not None and fit["rows"] > 2000 and len(fit["p30"]) == 5 and fit["source"] == "pi"
    assert calibrate.refit(rows[:500], nowcast.COVER) is None                    # a few days: keep the old fit
    gappy = [r for i, r in enumerate(rows) if i % 10]                             # a frame missing every 50 min
    assert calibrate.refit(gappy, nowcast.COVER) is None


def test_calibration_load_prefers_the_pis_own_fit(tmp_path):
    from iotbot.outside import calibrate
    packaged = calibrate.load(tmp_path)
    (tmp_path / "rain_calibration.json").write_text(json.dumps({"p30": [0, 1, 0, 0, 0], "p60": [0, 1, 0, 0, 0]}))
    assert calibrate.load(tmp_path)["p30"] == [0, 1, 0, 0, 0]
    (tmp_path / "rain_calibration.json").write_text("{broken")
    assert calibrate.load(tmp_path) == packaged                                   # back to the packaged fit
    (tmp_path / "rain_calibration.json").write_text('{"p30": [0, "x", 0, 0, 0], "p60": [0, 1, 0, 0, 0]}')
    assert calibrate.load(tmp_path) == packaged                                   # not numbers: not used
    (tmp_path / "rain_calibration.json").write_text('{"p30": [0, NaN, 0, 0, 0], "p60": [0, 1, 0, 0, 0]}')
    assert calibrate.load(tmp_path) == packaged
    for junk in ("null", "[]", '"x"'):
        (tmp_path / "rain_calibration.json").write_text(junk)
        assert calibrate.load(tmp_path) == packaged                               # never a crash at startup


def test_packaged_calibration_ships_and_makes_sense(tmp_path):
    from iotbot.outside import calibrate
    c = calibrate.load(tmp_path)                                                  # no Pi fit: the packaged one
    assert c is not None and c["features"] == list(calibrate.FEATURES)
    for lead in ("p30", "p60"):
        dry = calibrate.apply(c[lead], calibrate.row(0.0, False, 0.0, None))      # no rain anywhere near
        close = calibrate.apply(c[lead], calibrate.row(0.3, False, 0.01, 4.0))    # rain 4 km out
        wet = calibrate.apply(c[lead], calibrate.row(0.95, True, 0.6, 0.0))       # raining at home
        assert dry < 0.1 and dry < close < wet and wet > 0.6


def test_refit_keeps_one_row_per_frame_and_60_never_below_30(tmp_path):
    from iotbot.outside import calibrate
    rows = frame_rows(3000, AT)
    dup = [dict(r, filled=True) for r in rows[::7]]
    for r in dup:
        r.pop("p30"), r.pop("p60")
    fit = calibrate.refit(sorted(rows + dup, key=lambda r: r["at"]), nowcast.COVER)
    assert fit is not None and fit["rows"] == calibrate.refit(rows, nowcast.COVER)["rows"]
    r, _ = make_rain(tmp_path, {}, Clock(AT.timestamp()))
    r.calibration = {"p30": [0, 5, 0, 0, 0], "p60": [-3, 0, 0, 0, 0]}          # a fit that would say 60 < 30
    nc = nowcast.Nowcast(0.0, 0, nowcast.STILL, 0.9, 0.9, False, 3.0, 90.0, 10)
    c30, c60 = r.chances(nc)
    assert c60 >= c30 > 0.9


async def test_rain_refits_from_its_own_log(tmp_path):
    clock = Clock(datetime(2026, 12, 1, 4, 0, tzinfo=SGT).timestamp())
    r, _ = make_rain(tmp_path, {}, clock)
    for row in frame_rows(3000, datetime(2026, 11, 20, tzinfo=SGT)):
        r.log.append(row, datetime.fromisoformat(row["at"]))
    assert await r.refit() is True
    saved = json.loads((tmp_path / "rain_calibration.json").read_text())
    assert saved == r.calibration and saved["source"] == "pi"
    nc = nowcast.Nowcast(0.3, 18, nowcast.STILL, 0.8, 0.5, True, 0.0, None, 0)
    c30, c60 = r.chances(nc)
    assert 0.5 < c30 <= 1 and 0 <= c60 <= 1


def test_home_line_words(tmp_path):
    r, _ = make_rain(tmp_path, {}, Clock(AT.timestamp()))
    nc = nowcast.Nowcast(0.0, 0, nowcast.STILL, 0, 0, False, None, None, None)
    assert r._home_line(nc, True) == "Home (5 km): dry, no rain on the radar"
    assert r._home_line(nc, False) == "Home (5 km): radar not available right now"
    nc = nowcast.Nowcast(0.0, 4, nowcast.Motion(2.0, 0.0, 3), 0, 0, False, 8.2, 270.0, None)
    assert r._home_line(nc, True) == ("Home (5 km): drizzle at most (light echo), nearest rain 8 km to the W, "
                                      "moving E at 7 km/h")
    nc = nowcast.Nowcast(0.01, 12, nowcast.STILL, 0, 0, False, 2.0, 90.0, None)
    assert r._home_line(nc, True) == "Home (5 km): mostly dry, light to moderate rain over 1% of the area"
    nc = nowcast.Nowcast(0.4, 26, nowcast.STILL, 1, 1, True, 0.0, 0.0, 0)
    assert r._home_line(nc, True) == "Home (5 km): heavy rain, 40% of the area"


async def test_a_promised_card_is_sent_even_without_the_tool_call(tmp_path):
    from iotbot.bot import handlers as hd
    from tests.test_ac_service import make_ctx
    from tests.test_chat import say, tg_context
    from tests.test_llm import FakeServer, completion

    ctx = make_ctx(tmp_path)
    ctx.rain, _ = make_rain(tmp_path, series(datetime(2026, 10, 15, 2, 20, tzinfo=SGT), 13), Clock(AT.timestamp()))
    await ctx.rain.warm()
    ctx.assistant.llm = FakeServer([completion("The rain card will come right after my reply.")]).client()
    u = say("will it rain later?")
    u.effective_message.reply_animation = AsyncMock(return_value=SimpleNamespace(animation=None))
    u.effective_message.get_bot = lambda: SimpleNamespace(send_chat_action=AsyncMock())
    u.effective_message.chat_id = 111
    await hd.on_text(u, tg_context(ctx))
    assert u.effective_message.reply_animation.await_count == 1
    assert not u.effective_message.reply_text.await_count
