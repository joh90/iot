"""Phase 11 backtest: score the radar nowcast against what happened, and fit the first calibration.

    .venv/bin/python tools/radar_backtest.py ARCHIVE OUT --home "AREA" [--split 2026-12-01] [--workers 12]

ARCHIVE is tools/radar_backfill.py's folder (radar70/*.zip). For every 5-min moment with 7 frames
before and 12 after (no gaps), and for each of POINTS (NEA area centres; --home names the one that
matters most), it runs the bot's own nowcast and records whether rain covered >= COVER of the 5 km
disc in the next 30 min (+5..+30) and in the next 60 min (+5..+60).

Scores (Brier score, lower is better; skill vs climatology and vs persistence) and a reliability
table go to OUT/backtest.md; every row to OUT/backtest.csv.gz. A logistic calibration is fitted on
the days before --split and checked on the days after; the coefficients go to OUT/rain_calibration.json.

ELI5 for Brier: the average of (forecast - what happened)^2. Saying 70% when it rains costs 0.09,
saying 70% when it stays dry costs 0.49. A perfect forecaster scores 0.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
import zipfile
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from iotbot.outside import nowcast, radar  # noqa: E402
from iotbot.outside.calibrate import fit_logistic  # noqa: E402

# NEA forecast-area centres (public, from the 2-hour forecast metadata)
POINTS = {
    "Bedok": (1.321, 103.924), "Bishan": (1.350772, 103.839), "Bukit Panjang": (1.362, 103.77195),
    "City": (1.292, 103.844), "Clementi": (1.315, 103.76), "Jurong West": (1.34039, 103.705),
    "Marine Parade": (1.297, 103.891), "Pasir Ris": (1.37, 103.948), "Queenstown": (1.291, 103.78576),
    "Sengkang": (1.384, 103.891443), "Tampines": (1.345, 103.944), "Woodlands": (1.432, 103.786528),
    "Yishun": (1.418, 103.839),
}
RADIUS = 5.0
FEATURES = ("p", "persist", "cover", "near")


def day_rows(path: str) -> list[tuple]:
    z = zipfile.ZipFile(path)
    names = sorted(n for n in z.namelist() if n.endswith(".png"))
    times, frames = [], []
    for n in names:
        try:
            frames.append(radar.decode(z.read(n)).levels)
            times.append(int(n[:2]) * 60 + int(n[2:4]))
        except (radar.RadarError, ValueError):
            continue
    day = Path(path).stem
    homes = {k: radar.to_px(*v) for k, v in POINTS.items()}
    masks = {k: radar.disc(x, y, RADIUS) for k, (x, y) in homes.items()}
    covers = {k: [float((f >= radar.RAIN_LEVEL)[m].mean()) for f in frames] for k, m in masks.items()}
    out = []
    for i in range(6, len(frames) - 12):
        if times[i + 12] - times[i - 6] != 18 * 5:          # a gap somewhere in the 7 + 12 frames
            continue
        run = frames[i - 6:i + 1]
        m = nowcast.motion(run)
        for k, home in homes.items():
            nc = nowcast.nowcast(run, home, RADIUS, m=m, predict=False)
            c = covers[k]
            y30 = any(c[j] >= nowcast.COVER for j in range(i + 1, i + 7))
            y60 = any(c[j] >= nowcast.COVER for j in range(i + 1, i + 13))
            near = 60.0 if nc.nearest_km is None else min(nc.nearest_km, 60.0)
            out.append((day, times[i], k, round(nc.now_cover, 4), nc.now_level, round(nc.p30, 3), round(nc.p60, 3),
                        round(near, 1), round(m.kmh, 1), m.pairs, int(nc.persist), int(y30), int(y60)))
    return out


COLS = ("day", "minute", "point", "cover", "level", "p30", "p60", "near_km", "kmh", "pairs", "persist", "y30", "y60")


def brier(p: np.ndarray, y: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2)) if len(y) else float("nan")


def features(rows: np.ndarray, lead: str) -> np.ndarray:
    p = rows[f"p{lead}"].astype(float)
    return np.column_stack([np.ones(len(rows)), p, rows["persist"].astype(float),
                            np.sqrt(rows["cover"].astype(float)), np.minimum(rows["near_km"].astype(float), 30) / 30])


def predict(x: np.ndarray, w: np.ndarray) -> np.ndarray:
    return 1 / (1 + np.exp(-np.clip(x @ w, -30, 30)))


def reliability(p: np.ndarray, y: np.ndarray, bins: int = 10) -> list[tuple[str, int, float, float]]:
    out = []
    edges = np.linspace(0, 1, bins + 1)
    for a, b in zip(edges[:-1], edges[1:], strict=True):
        m = (p >= a) & ((p < b) if b < 1 else (p <= b))
        if m.sum():
            out.append((f"{a:.1f}-{b:.1f}", int(m.sum()), float(p[m].mean()), float(y[m].mean())))
    return out


def table(head: tuple[str, ...], rows: list[tuple]) -> list[str]:
    cells = [tuple(str(c) for c in head)] + [tuple(str(c) for c in r) for r in rows]
    w = [max(len(r[i]) for r in cells) for i in range(len(head))]
    fmt = lambda r: "| " + " | ".join(c.ljust(w[i]) for i, c in enumerate(r)) + " |"   # noqa: E731
    return [fmt(cells[0]), "|" + "|".join("-" * (x + 2) for x in w) + "|", *map(fmt, cells[1:])]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("archive", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--home", required=True, choices=sorted(POINTS))
    ap.add_argument("--split", default="2026-12-01")
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    zips = sorted(str(p) for p in (a.archive / "radar70").glob("????-??-??.zip"))
    print(f"{len(zips)} days", flush=True)
    rows: list[tuple] = []
    with ProcessPoolExecutor(a.workers) as ex:
        for i, r in enumerate(ex.map(day_rows, zips), 1):
            rows += r
            if i % 10 == 0:
                print(f"  {i}/{len(zips)} days, {len(rows)} rows", flush=True)
    with gzip.open(a.out / "backtest.csv.gz", "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        w.writerows(rows)
    dt = [("day", "U10"), ("minute", int), ("point", "U20"), ("cover", float), ("level", int), ("p30", float),
          ("p60", float), ("near_km", float), ("kmh", float), ("pairs", int), ("persist", int), ("y30", int),
          ("y60", int)]
    arr = np.array(rows, dtype=dt)
    train = arr[arr["day"] < a.split]
    test = arr[arr["day"] >= a.split]
    lines = [f"# Radar nowcast backtest ({datetime.now():%Y-%m-%d %H:%M})", "",
             f"Archive: {zips[0][-14:-4]} .. {zips[-1][-14:-4]}, {len(zips)} days, {len(arr)} rows "
             f"({len(POINTS)} points x 5-min moments with 7 frames before and 12 after). Rain = >= "
             f"{nowcast.COVER:.0%} of the {RADIUS:g} km disc has echo. Train: days before {a.split}; test: from it.", ""]
    calib = {"fitted": str(date.today()), "features": list(FEATURES), "split": a.split, "train_days": int(
        len(set(train["day"]))), "test_days": int(len(set(test["day"])))}
    for lead in ("30", "60"):
        y_all = arr[f"y{lead}"].astype(float)
        xtr, ytr = features(train, lead), train[f"y{lead}"].astype(float)
        w = fit_logistic(xtr, ytr)
        calib[f"p{lead}"] = [round(float(v), 5) for v in w]
        res = []
        for name, part in (("all, train", train), ("all, test", test),
                           (f"{a.home}, train", train[train["point"] == a.home]),
                           (f"{a.home}, test", test[test["point"] == a.home])):
            if not len(part):
                continue
            y = part[f"y{lead}"].astype(float)
            base = float(ytr.mean())
            raw = part[f"p{lead}"].astype(float)
            per = part["persist"].astype(float)
            cal = predict(features(part, lead), w)
            bc = brier(np.full(len(y), base), y)
            res.append((name, len(y), f"{y.mean():.3f}", f"{brier(raw, y):.4f}", f"{brier(per, y):.4f}", f"{bc:.4f}",
                        f"{brier(cal, y):.4f}", f"{1 - brier(cal, y) / bc:+.3f}",
                        f"{1 - brier(cal, y) / brier(per, y):+.3f}"))
        lines += [f"## Next {lead} min", "",
                  *table(("set", "n", "rain rate", "Brier raw", "Brier persistence", "Brier climatology",
                          "Brier calibrated", "skill vs clim", "skill vs persist"), res), ""]
        tp = test if len(test) else train
        lines += [f"Reliability, calibrated, test set ({len(tp)} rows):", "",
                  *table(("forecast", "n", "mean forecast", "observed"),
                         [(b, n, f"{pf:.2f}", f"{ob:.2f}") for b, n, pf, ob in
                          reliability(predict(features(tp, lead), w), tp[f"y{lead}"].astype(float))]), ""]
        lines += ["Reliability, raw, test set:", "",
                  *table(("forecast", "n", "mean forecast", "observed"),
                         [(b, n, f"{pf:.2f}", f"{ob:.2f}") for b, n, pf, ob in
                          reliability(tp[f"p{lead}"].astype(float), tp[f"y{lead}"].astype(float))]), ""]
        del y_all
    by_hour = []
    for hr in range(24):
        m = (train["minute"] // 60 == hr) if len(train) else np.array([], bool)
        if m.sum():
            by_hour.append((f"{hr:02d}", int(m.sum()), f"{train['y30'][m].mean():.3f}"))
    lines += ["## Base rate by hour (train, any point, next 30 min)", "", *table(("hour", "n", "rain rate"), by_hour), ""]
    (a.out / "backtest.md").write_text("\n".join(lines) + "\n")
    (a.out / "rain_calibration.json").write_text(json.dumps(calib, indent=1) + "\n")
    print("\n".join(lines))
    print(json.dumps(calib))


if __name__ == "__main__":
    main()
