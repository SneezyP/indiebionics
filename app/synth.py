"""Synthetic overnight heart-rate data for tests and the sample-history seed.

Produces the same shape the phone uploads: one reading per second with the beat
-to-beat RR intervals that occurred in that second.
"""
import math
import random

STAGE_HR = {"W": None, "L": 5.0, "D": 1.0, "R": 9.0}       # bpm above sleeping floor
STAGE_HRV = {"W": 0.6, "L": 0.95, "D": 1.2, "R": 0.7}       # x the night's HRV level


def hypnogram(rng, latency_min, sleep_min):
    """Minute-by-minute stages: awake latency, ~90 min cycles, brief wakes, 10 min awake after."""
    stages = ["W"] * latency_min
    slept, cycle = 0, 0
    while slept < sleep_min:
        deep = max(0, 45 - 15 * cycle + rng.randint(-5, 5))
        rem = min(40, 10 + 8 * cycle + rng.randint(-3, 3))
        light = max(15, 90 - deep - rem)
        for stage, length in (("L", light // 2), ("D", deep), ("L", light - light // 2), ("R", rem)):
            take = min(length, sleep_min - slept)
            stages += [stage] * take
            slept += take
        cycle += 1
        if slept < sleep_min and rng.random() < 0.35:
            stages += ["W"] * rng.randint(5, 8)
    stages += ["W"] * 10
    return stages


def night(rng, bed_ms, floor_hr=54.0, hrv=60.0, awake_hr=68.0, latency_min=15,
          sleep_min=450, artifact_rate=0.003):
    """Return (readings, truth). readings: [(ts_ms, hr, [rr_ms...]), ...] ~1/s."""
    stages = hypnogram(rng, latency_min, sleep_min)
    readings = []
    hr_now = awake_hr
    beat_t = bed_ms + rng.random() * 1000
    end_ms = bed_ms + len(stages) * 60000
    drift_phase = rng.random() * 6.28
    sec = 0
    while bed_ms + sec * 1000 < end_ms:
        t0 = bed_ms + sec * 1000
        stage = stages[min(len(stages) - 1, sec // 60)]
        target = awake_hr if stage == "W" else floor_hr + STAGE_HR[stage]
        target += 1.5 * math.sin(drift_phase + sec / 1800.0)
        hr_now += (target - hr_now) / 60.0            # ~1 minute transition
        level = hrv * STAGE_HRV[stage]
        rrs = []
        while beat_t < t0 + 1000:
            rr = 60000.0 / hr_now + rng.gauss(0, level / math.sqrt(2))
            rr = min(1800.0, max(350.0, rr))
            if rng.random() < artifact_rate:            # missed beat artifact
                rr *= 2
            rrs.append(int(round(rr)))
            beat_t += rr
        if rrs:
            hr_rep = int(round(60000.0 / (sum(rrs) / len(rrs))))
            readings.append((int(t0), hr_rep, rrs))
        sec += 1
    first_sleep = next(i for i, s in enumerate(stages) if s != "W")
    last_sleep = len(stages) - 1 - next(i for i, s in enumerate(reversed(stages)) if s != "W")
    truth = {
        "onset": bed_ms + first_sleep * 60000,
        "wake": bed_ms + (last_sleep + 1) * 60000,
        "sleep_min": sum(1 for s in stages[first_sleep:last_sleep + 1] if s != "W"),
        "stages": "".join(stages),
    }
    return readings, truth


def live_stream(rng, start_ms, seconds, hr=72.0, hrv=40.0):
    """Daytime resting stream (for tests of the live endpoint)."""
    out, beat_t = [], start_ms
    for sec in range(seconds):
        t0 = start_ms + sec * 1000
        h = hr + 3 * math.sin(sec / 20.0)
        rrs = []
        while beat_t < t0 + 1000:
            rr = 60000.0 / h + rng.gauss(0, hrv / math.sqrt(2))
            rrs.append(int(round(rr)))
            beat_t += rr
        if rrs:
            out.append((t0, int(round(60000.0 / (sum(rrs) / len(rrs)))), rrs))
    return out
