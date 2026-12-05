"""Calibrating the nowcast % (Phase 11): a small logistic regression, numpy only.

ELI5: the raw guess is like a new thermometer that reads a bit off. We compare its guesses with
what really happened over weeks of radar and learn a small correction, so "60%" ends up meaning it
rained about 6 times in 10.

Inputs per forecast: the raw ensemble chance, rain at home now (yes/no), how much of the disc has
rain now (square root), and the distance to the nearest rain (capped at 30 km). The first fit comes
from the PC backtest (tools/radar_backtest.py, packaged as assets/rain_calibration.json); the Pi
refits monthly from its own logs/radar-*.jsonl and saves state/rain_calibration.json.
"""

from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

FEATURES = ("p", "persist", "cover", "near")
MIN_ROWS = 2000                 # about a week of 5-min rows
MIN_EVENTS = 50                 # forecast times followed by rain


def row(p: float, persist: bool, cover: float, near_km: float | None) -> list[float]:
    near = 30.0 if near_km is None else min(near_km, 30.0)
    return [1.0, p, float(persist), math.sqrt(max(cover, 0.0)), near / 30]


def apply(w: list[float] | None, x: list[float]) -> float | None:
    if not w or len(w) != len(x):
        return None
    z = max(-30.0, min(30.0, sum(a * b for a, b in zip(w, x, strict=True))))
    return 1 / (1 + math.exp(-z))


def fit_logistic(x: np.ndarray, y: np.ndarray, l2: float = 1e-3, steps: int = 50) -> np.ndarray:
    """IRLS (Newton) logistic regression with a small ridge."""
    w = np.zeros(x.shape[1])
    for _ in range(steps):
        z = np.clip(x @ w, -30, 30)
        p = 1 / (1 + np.exp(-z))
        g = x.T @ (p - y) + l2 * w
        h = (x * (p * (1 - p))[:, None]).T @ x + l2 * np.eye(x.shape[1])
        step = np.linalg.solve(h, g)
        w -= step
        if np.abs(step).max() < 1e-8:
            break
    return w


def load(state_dir: Path) -> dict[str, Any] | None:
    """The Pi's own refit if there is one, else the packaged first fit, else None (raw %)."""
    for src in (state_dir / "rain_calibration.json", None):
        try:
            if src is None:
                text = (resources.files("iotbot.outside") / "assets" / "rain_calibration.json").read_text()
            elif src.exists():
                text = src.read_text()
            else:
                continue
            c = json.loads(text)
            if isinstance(c, dict) and all(isinstance(c.get(k), list) and len(c[k]) == len(FEATURES) + 1
                   and all(isinstance(v, (int, float)) and math.isfinite(v) for v in c[k]) for k in ("p30", "p60")):
                return c
        except (OSError, ValueError, FileNotFoundError):
            continue
    return None


def refit(rows: list[dict[str, Any]], radius_cover: float, today: date | None = None) -> dict[str, Any] | None:
    """Fit from the recorder's frame rows (oldest first). Truth for a row: rain (cover >=
    radius_cover) in any of the next 6 rows (30 min) / the next 12 (60 min), counted only when those
    rows are the consecutive 5-min frames. None when there is too little data."""
    # One row per frame time: a full row (with the forecast) wins over a filled one (truth only)
    by_at: dict[str, dict[str, Any]] = {}
    for r in rows:
        at = r.get("at") if isinstance(r, dict) else None
        if isinstance(at, str) and ("p30" in r or at not in by_at):
            by_at[at] = r
    rows = [by_at[k] for k in sorted(by_at)]
    times = []
    for r in rows:
        try:
            times.append(datetime.fromisoformat(r["at"]))
        except (KeyError, TypeError, ValueError):
            times.append(None)
    x30, x60, y30, y60 = [], [], [], []
    for i in range(len(rows) - 12):
        t = times[i]
        if t is None or any(times[i + k] != t + timedelta(minutes=5 * k) for k in range(1, 13)):
            continue
        r = rows[i]
        try:
            later = [float(rows[i + k]["cover"]) >= radius_cover for k in range(1, 13)]
            x30.append(row(float(r["p30"]), bool(r["persist"]), float(r["cover"]), r.get("near_km")))
            x60.append(row(float(r["p60"]), bool(r["persist"]), float(r["cover"]), r.get("near_km")))
        except (KeyError, TypeError, ValueError):
            continue
        y30.append(float(any(later[:6])))
        y60.append(float(any(later)))
    if len(y30) < MIN_ROWS or sum(y30) < MIN_EVENTS or sum(y60) < MIN_EVENTS:
        return None
    w30, w60 = fit_logistic(np.array(x30), np.array(y30)), fit_logistic(np.array(x60), np.array(y60))
    if not (np.isfinite(w30).all() and np.isfinite(w60).all()):
        return None
    return {"fitted": str(today or date.today()), "features": list(FEATURES), "rows": len(y30),
            "p30": [round(float(v), 5) for v in w30], "p60": [round(float(v), 5) for v in w60], "source": "pi"}
