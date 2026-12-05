"""Phase 11.0 benchmark: radar decode, nowcast and GIF timings plus peak memory, on the real Pi.

    docker run --rm ... -v DAY.zip:/bench/day.zip:ro --entrypoint python iotbot:bench \
        /bench/radar_bench.py /bench/day.zip HHMM

Never touches Telegram, IR or data/.
"""
from __future__ import annotations

import resource
import sys
import time
import zipfile
from datetime import datetime


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def child_mb() -> float:
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024


def main() -> None:
    path, at = sys.argv[1], sys.argv[2]
    t = time.perf_counter()
    from iotbot.outside import nowcast, radar, rainmap
    print(f"import numpy+PIL+modules  {time.perf_counter() - t:6.2f} s  rss {rss_mb():.0f} MB")
    z = zipfile.ZipFile(path)
    names = sorted(z.namelist())
    i = names.index(f"{at}.png")
    raw = [(n, z.read(n)) for n in names[i - 12:i + 1]]
    t = time.perf_counter()
    obs = [(datetime(2026, 12, 4, int(n[:2]), int(n[2:4])), radar.decode(b).levels) for n, b in raw]
    print(f"decode 13 frames          {time.perf_counter() - t:6.2f} s  rss {rss_mb():.0f} MB")
    home = radar.to_px(1.292, 103.844)                       # NEA's public "City" area centre
    t = time.perf_counter()
    m = nowcast.motion([lv for _, lv in obs[-7:]])
    print(f"motion (7 frames)         {time.perf_counter() - t:6.2f} s  {m}")
    t = time.perf_counter()
    nc = nowcast.nowcast([lv for _, lv in obs[-7:]], home, 5.0)
    print(f"nowcast incl. ensemble    {time.perf_counter() - t:6.2f} s  p30 {nc.p30:.2f} p60 {nc.p60:.2f}")
    base = rainmap.load_base()
    t = time.perf_counter()
    st = rainmap._static(base, home, 5.0)
    print(f"static layers             {time.perf_counter() - t:6.2f} s  rss {rss_mb():.0f} MB")
    t = time.perf_counter()
    rainmap.map_frame(st, obs[-1][1], "13:30")
    print(f"render one map frame      {time.perf_counter() - t:6.2f} s")
    hours = [rainmap.Hour(f"{h}", p, d) for h, p, d in
             [(14, 80, "rain"), (15, 70, "rain"), (16, 45, "fair"), (17, 30, "fair"), (18, 20, "good"), (19, 15, "night")]]
    t = time.perf_counter()
    m = rainmap.mp4(base, obs, nc.frames, home, 5.0, hours, "Next 6 h (rough)")
    print(f"full MP4 (13+12 frames)   {time.perf_counter() - t:6.2f} s  {len(m) // 1024} KB  rss {rss_mb():.0f} MB"
          f"  ffmpeg peak {child_mb():.0f} MB")
    t = time.perf_counter()
    g = rainmap.gif(base, obs, nc.frames, home, 5.0, hours, "Next 6 h (rough)", step=3)
    print(f"full GIF (fallback)       {time.perf_counter() - t:6.2f} s  {len(g) // 1024} KB  rss {rss_mb():.0f} MB")


if __name__ == "__main__":
    main()
