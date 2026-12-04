"""One-off backfill of NEA radar frames and rain gauge readings from data.gov.sg, for the
nowcast backtest and the first calibration (run on the PC, not the Pi).

    .venv/bin/python tools/radar_backfill.py OUT_DIR [--start 2026-08-17] [--end YESTERDAY]

Writes OUT_DIR/radar70/YYYY-MM-DD.zip (HHMM.png, ZIP_STORED) and OUT_DIR/rain/YYYY-MM-DD.jsonl
(one API page per line). A day is done when its .done marker exists, so a rerun resumes.
Keyless: data.gov.sg allows 6 calls / 10 s per IP, shared with the bot on the same network, so
this paces itself to one API call every PACE_S. Image downloads (presigned S3) are not API calls.
Set DATAGOV_API_KEY to send a key (x-api-key) and pace faster.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

import httpx

API = "https://api-open.data.gov.sg/v2/real-time/api/"
KEY = os.environ.get("DATAGOV_API_KEY", "")
PACE_S = 1.2 if KEY else 3.0
_last = 0.0


def api(client: httpx.Client, path: str, params: dict) -> dict:
    global _last
    for attempt in range(8):
        wait = _last + PACE_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last = time.monotonic()
        try:
            r = client.get(API + path, params=params)
        except httpx.HTTPError as e:
            print(f"  {path} {params.get('date')} error {e!r}, retry", flush=True)
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code == 429:
            print("  429, backing off 30 s", flush=True)
            time.sleep(30)
            continue
        if r.status_code >= 500:
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError(f"gave up on {path} {params}")


def pages(client: httpx.Client, path: str, day: str):
    token = None
    while True:
        params = {"date": day} | ({"paginationToken": token} if token else {})
        d = api(client, path, params).get("data") or {}
        yield d
        token = d.get("paginationToken")
        if not token:
            return


def radar_day(client: httpx.Client, dl: httpx.Client, out: Path, day: str) -> int:
    done = out / f"{day}.done"
    if done.exists():
        return -1
    tmp = out / f"{day}.zip.part"
    n = 0
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:
        for d in pages(client, "weather-radar-images/70km", day):
            for rec in d.get("records") or []:
                hhmm = rec["timestamp"][11:16].replace(":", "")
                for attempt in range(4):
                    try:
                        r = dl.get(rec["image"]["url"])
                        r.raise_for_status()
                        z.writestr(f"{hhmm}.png", r.content)
                        n += 1
                        break
                    except httpx.HTTPError as e:
                        print(f"  {day} {hhmm} image {e!r}", flush=True)
                        time.sleep(3 * (attempt + 1))
    tmp.rename(out / f"{day}.zip")
    done.write_text(str(n))
    return n


def rain_day(client: httpx.Client, out: Path, day: str) -> int:
    done = out / f"{day}.done"
    if done.exists():
        return -1
    n = 0
    tmp = out / f"{day}.jsonl.part"
    with tmp.open("w") as f:
        for d in pages(client, "rainfall", day):
            f.write(json.dumps(d, separators=(",", ":")) + "\n")
            n += len(d.get("readings") or [])
    tmp.rename(out / f"{day}.jsonl")
    done.write_text(str(n))
    return n


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--start", default="2026-08-17")
    ap.add_argument("--end", default=str(date.today() - timedelta(days=1)))
    ap.add_argument("--only", choices=("radar", "rain"), default=None)
    a = ap.parse_args()
    (a.out / "radar70").mkdir(parents=True, exist_ok=True)
    (a.out / "rain").mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "iotbot-backfill (home use)"} | ({"x-api-key": KEY} if KEY else {})
    d0, d1 = date.fromisoformat(a.start), date.fromisoformat(a.end)
    days = [str(d1 - timedelta(days=i)) for i in range((d1 - d0).days + 1)]      # newest first
    with httpx.Client(timeout=30, headers=headers) as client, httpx.Client(timeout=30) as dl:
        for day in days:
            t0 = time.monotonic()
            r = radar_day(client, dl, a.out / "radar70", day) if a.only != "rain" else -1
            g = rain_day(client, a.out / "rain", day) if a.only != "radar" else -1
            print(f"{day} radar {r} rain {g} ({time.monotonic() - t0:.0f} s)", flush=True)


if __name__ == "__main__":
    sys.exit(main())
