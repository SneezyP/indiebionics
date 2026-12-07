"""Load 30 nights of clearly-labelled SAMPLE history so baselines and trends have
something to show before you've recorded a month of real nights.

Each sample night is generated beat by beat and run through the real analysis
pipeline (sleep detection, HRV, resting HR, recovery), so it also exercises the code.

    python3 scripts/seed.py              # add 30 sample nights (local SQLite or DATABASE_URL)
    python3 scripts/seed.py --nights 14
    python3 scripts/seed.py --clear      # remove all sample data (real nights are untouched)
"""
import argparse
import os
import random
import sys
import time
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if hasattr(time, "tzset"):
    time.tzset()

from app import metrics, synth  # noqa: E402
from app.db import DB  # noqa: E402
from app.service import Service  # noqa: E402

# A few kinds of night so the recovery score visibly moves between zones.
NIGHT_TYPES = [
    # name, weight, sleep minutes, HR shift, HRV multiplier
    ("normal", 0.55, (420, 480), 0.0, 1.0),
    ("great", 0.15, (480, 520), -2.0, 1.2),
    ("short", 0.15, (300, 360), 1.5, 0.9),
    ("rough", 0.15, (360, 430), 6.0, 0.65),   # late dinner / drinks / getting sick
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--nights", type=int, default=30)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--clear", action="store_true")
    args = ap.parse_args()

    svc = Service(DB())
    if args.clear:
        print(svc.clear_samples())
        return
    svc.clear_samples()

    rng = random.Random(args.seed)
    floor_hr, hrv_level = 53.0, 62.0
    today = date.today()
    for back in range(args.nights, 0, -1):
        wake_day = today - timedelta(days=back - 1)
        kind = rng.choices(NIGHT_TYPES, weights=[t[1] for t in NIGHT_TYPES])[0]
        name, _, (lo, hi), hr_shift, hrv_mult = kind
        sleep_min = rng.randint(lo, hi)
        latency = rng.randint(8, 30)
        bed = datetime.combine(wake_day - timedelta(days=1), datetime.min.time()) + timedelta(
            hours=22, minutes=rng.randint(30, 90) + (60 if name == "short" else 0))
        readings, truth = synth.night(
            rng, int(bed.timestamp() * 1000),
            floor_hr=floor_hr + hr_shift + rng.gauss(0, 0.8),
            hrv=hrv_level * hrv_mult * rng.uniform(0.92, 1.08),
            awake_hr=68 + hr_shift, latency_min=latency, sleep_min=sleep_min)
        result = metrics.analyze_night(readings)
        if not result:
            print(f"{wake_day}  ({name}) no sleep detected, skipped")
            continue
        svc.store_night(result, session_id=None, is_sample=1)
        d = svc.db.one("SELECT recovery, zone FROM daily_metrics WHERE day = ?", (wake_day.isoformat(),))
        print(f"{wake_day}  {name:6s}  asleep {result['sleep_min'] // 60}:{result['sleep_min'] % 60:02d} "
              f"(true {truth['sleep_min'] // 60}:{truth['sleep_min'] % 60:02d})  HRV {result['hrv']}  "
              f"RHR {result['resting_hr']}  recovery {d['recovery']} {d['zone']}")
    print(f"Done. Sample nights are marked 'sample data' in the app; remove with: python3 scripts/seed.py --clear")


if __name__ == "__main__":
    main()
