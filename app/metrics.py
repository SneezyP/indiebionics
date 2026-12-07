"""Pure metric functions (no I/O): HRV, sleep detection, baselines, recovery.

Readings are tuples (ts_ms, hr, [rr_ms, ...]) as streamed by the band's standard
Bluetooth Heart Rate service, roughly one per second.
"""
import math
import statistics

RR_MIN, RR_MAX = 300, 2000          # plausible beat-to-beat interval range (ms)
ARTIFACT_TOLERANCE = 0.20           # drop beats >20% away from their local median

# Population priors used until we have enough of *your* nights (see baseline()).
PRIORS = {"hrv": (55.0, 15.0), "rhr": (60.0, 5.0), "sleep": (450.0, 45.0)}
SD_FLOOR = {"hrv": 4.0, "rhr": 1.5, "sleep": 20.0}
PRIOR_STRENGTH = 7                  # the prior counts as this many nights of data
BASELINE_WINDOW = 30                # nights

WEIGHTS = {"hrv": 0.5, "rhr": 0.3, "sleep": 0.2}
STAGE_CODES = {"awake": "W", "light": "L", "deep": "D", "rem": "R", "gap": "-"}


# ---------------------------------------------------------------- HRV ------
def _artifact_mask(rr):
    mask = []
    for i, x in enumerate(rr):
        if not (RR_MIN <= x <= RR_MAX):
            mask.append(False)
            continue
        window = [v for v in rr[max(0, i - 2): i + 3] if RR_MIN <= v <= RR_MAX]
        med = statistics.median(window)
        mask.append(abs(x - med) <= ARTIFACT_TOLERANCE * med)
    return mask


def clean_rr(rr):
    """RR intervals with implausible and artifact (missed/extra) beats removed."""
    return [x for x, keep in zip(rr, _artifact_mask(rr)) if keep]


def rmssd_runs(records, max_gap_s=1, min_pairs=10):
    """RMSSD from [(second, [rr...]), ...] where beat data can have holes.

    Beats are only paired within runs of records at most `max_gap_s` apart, so a
    stretch with no beat data never turns into one giant fake difference.
    """
    sq, run, last = [], [], None

    def close(run):
        if len(run) >= 3:
            mask = _artifact_mask(run)
            sq.extend((run[i + 1] - run[i]) ** 2 for i in range(len(run) - 1) if mask[i] and mask[i + 1])

    for sec, rr in records:
        if last is not None and sec - last > max_gap_s:
            close(run)
            run = []
        run.extend(rr)
        last = sec
    close(run)
    return math.sqrt(sum(sq) / len(sq)) if len(sq) >= min_pairs else None


def rmssd(rr, clean=True):
    """Root mean square of successive differences (ms), the standard short-term HRV metric.

    Differences are only taken between beats that were adjacent in the original
    stream and both survived cleaning, so a dropped beat never creates a fake jump.
    """
    if len(rr) < 3:
        return None
    mask = _artifact_mask(rr) if clean else [True] * len(rr)
    sq = [(rr[i + 1] - rr[i]) ** 2 for i in range(len(rr) - 1) if mask[i] and mask[i + 1]]
    if len(sq) < 2:
        return None
    return math.sqrt(sum(sq) / len(sq))


# ------------------------------------------------------- minute series -----
def minute_series(readings, start_ms=None, end_ms=None):
    """Bucket readings into minutes: mean HR, RMSSD (if >=20 beats), and raw RR."""
    if not readings:
        return []
    start_ms = readings[0][0] if start_ms is None else start_ms
    end_ms = readings[-1][0] if end_ms is None else end_ms
    start_ms -= start_ms % 60000
    n = int((end_ms - start_ms) // 60000) + 1
    hrs = [[] for _ in range(n)]
    rrs = [[] for _ in range(n)]
    for ts, hr, rr in readings:
        i = int((ts - start_ms) // 60000)
        if 0 <= i < n:
            if hr:
                hrs[i].append(hr)
            if rr:
                rrs[i].extend(rr)
    out = []
    for i in range(n):
        out.append({
            "t": start_ms + i * 60000,
            "hr": sum(hrs[i]) / len(hrs[i]) if hrs[i] else None,
            "rmssd": rmssd(rrs[i]) if len(rrs[i]) >= 20 else None,
            "rr": rrs[i],
        })
    return out


def _smooth(values, width=5):
    half = width // 2
    out = []
    for i in range(len(values)):
        win = [v for v in values[max(0, i - half): i + half + 1] if v is not None]
        out.append(statistics.median(win) if win else None)
    return out


def _pct(values, p):
    vals = sorted(values)
    if not vals:
        return None
    k = (len(vals) - 1) * p / 100.0
    lo, hi = math.floor(k), math.ceil(k)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


# ------------------------------------------------------ sleep detection ----
def detect_sleep(mins, awake_ref=None, sustain=20, min_wake_run=5):
    """Find sleep onset/wake and estimate stages from heart rate and HRV alone.

    Without an accelerometer we lean on the fact that heart rate falls well below
    your lying-awake level once you are asleep. Sleep onset = first `sustain`
    minutes in a row below the midpoint between the night's low (10th percentile)
    and your awake-in-bed level. REM can push HR most of the way back up, so wake
    bouts and the final wake-up use a stricter 75% threshold.
    Returns (onset_idx, wake_idx_exclusive, stages) or None.
    """
    sm = _smooth([m["hr"] for m in mins], 5)
    valid = [v for v in sm if v is not None]
    if len(valid) < 60:
        return None
    low = _pct(valid, 10)
    if awake_ref is None:
        first = [v for v in sm[:15] if v is not None]
        awake_ref = max(statistics.median(first) if len(first) >= 5 else 0, _pct(valid, 90))
    high = max(awake_ref, low + 4)
    onset_thr = low + 0.5 * (high - low)
    wake_thr = low + 0.75 * (high - low)

    def below(thr):
        # Below-threshold state per minute; gaps (no data) carry the previous state.
        out, prev = [], False
        for v in sm:
            cur = prev if v is None else v < thr
            out.append(cur)
            prev = cur
        return out

    asleep_strict, asleep = below(onset_thr), below(wake_thr)
    n = len(sm)
    onset = next((i for i in range(n - sustain + 1) if all(asleep_strict[i: i + sustain])), None)
    if onset is None:
        return None
    wake = next((j + 1 for j in range(n - 1, onset + sustain - 2, -1)
                 if all(asleep[j - sustain + 1: j + 1])), None)
    if wake is None or wake <= onset:
        return None

    # Awake bouts: >= min_wake_run consecutive minutes above the wake threshold.
    stages = ["sleep"] * (wake - onset)
    i = onset
    while i < wake:
        if not asleep[i]:
            j = i
            while j < wake and not asleep[j]:
                j += 1
            if j - i >= min_wake_run:
                for k in range(i, j):
                    stages[k - onset] = "awake"
            i = j
        else:
            i += 1

    # Stage the sleep minutes. Deep: lowest-quartile HR with above-median HRV.
    # REM: upper HR with below-median HRV, not in the first hour. Else light.
    sleep_idx = [k for k in range(onset, wake) if stages[k - onset] == "sleep" and sm[k] is not None]
    hr_vals = [sm[k] for k in sleep_idx]
    p25, p60 = _pct(hr_vals, 25), _pct(hr_vals, 60)
    hrv_vals = [mins[k]["rmssd"] for k in sleep_idx if mins[k]["rmssd"] is not None]
    hrv_med = statistics.median(hrv_vals) if hrv_vals else None
    for k in range(onset, wake):
        if stages[k - onset] != "sleep":
            continue
        if mins[k]["hr"] is None and sm[k] is None:
            stages[k - onset] = "gap"
            continue
        h, v = sm[k], mins[k]["rmssd"]
        high_hrv = hrv_med is None or v is None or v >= hrv_med
        if h <= p25 and high_hrv:
            stages[k - onset] = "deep"
        elif h >= p60 and not high_hrv and k - onset >= 60:
            stages[k - onset] = "rem"
        else:
            stages[k - onset] = "light"
    stages = _smooth_stages(stages)
    return onset, wake, stages


def _smooth_stages(stages, min_run=3):
    """Absorb 1-2 minute stage blips into the surrounding stage (not awake bouts)."""
    out = list(stages)
    i = 0
    while i < len(out):
        j = i
        while j < len(out) and out[j] == out[i]:
            j += 1
        if out[i] in ("deep", "rem", "light") and j - i < min_run and i > 0 and j < len(out):
            if out[i - 1] == out[j] and out[j] in ("deep", "rem", "light"):
                for k in range(i, j):
                    out[k] = out[j]
        i = j
    return out


def analyze_night(readings, awake_ref=None):
    """Full overnight analysis of a bedside session. Returns a dict or None."""
    if len(readings) < 600:          # under ~10 minutes of data
        return None
    mins = minute_series(readings)
    found = detect_sleep(mins, awake_ref)
    if not found:
        return None
    onset, wake, stages = found
    count = {s: stages.count(s) for s in ("awake", "light", "deep", "rem", "gap")}
    sleep_min = count["light"] + count["deep"] + count["rem"] + count["gap"]

    # Resting HR: lowest 5-minute average during sleep.
    sleep_hr = [mins[k]["hr"] if stages[k - onset] != "awake" else None for k in range(onset, wake)]
    rhr = None
    for i in range(len(sleep_hr) - 4):
        win = [v for v in sleep_hr[i: i + 5] if v is not None]
        if len(win) >= 3:
            m = sum(win) / len(win)
            rhr = m if rhr is None else min(rhr, m)

    # HRV: median of 5-minute RMSSD windows over the last 3 hours of sleep.
    windows = []
    for s in range(max(onset, wake - 180), wake, 5):
        rr, asleep = [], True
        for k in range(s, min(s + 5, wake)):
            if stages[k - onset] == "awake":
                asleep = False
            rr.extend(mins[k]["rr"])
        if asleep and len(rr) >= 100:
            v = rmssd(rr)
            if v:
                windows.append(v)
    hrv = statistics.median(windows) if windows else None

    stage_str = ""
    for k in range(len(mins)):
        if onset <= k < wake:
            stage_str += STAGE_CODES[stages[k - onset]]
        else:
            stage_str += "-" if mins[k]["hr"] is None else "W"
    timeline = {
        "start": mins[0]["t"],
        "hr": [round(m["hr"]) if m["hr"] else None for m in mins],
        "hrv": [round(m["rmssd"], 1) if m["rmssd"] else None for m in mins],
        "stage": stage_str,
    }
    return {
        "onset": mins[onset]["t"],
        "wake": mins[wake - 1]["t"] + 60000,
        "in_bed_min": len(mins),
        "sleep_min": sleep_min,
        "awake_min": count["awake"],
        "light_min": count["light"],
        "deep_min": count["deep"],
        "rem_min": count["rem"],
        "gap_min": count["gap"],
        "resting_hr": round(rhr, 1) if rhr else None,
        "hrv": round(hrv, 1) if hrv else None,
        "timeline": timeline,
    }


# ------------------------------------------------- baselines & recovery ----
def baseline(values, key):
    """Personal baseline with credibility weighting toward a population prior.

    With n of your own nights the estimate is n/(n+7) yours and 7/(n+7) prior,
    so it starts sensible on night one and becomes fully personal over a month.
    """
    vals = [v for v in values if v is not None][-BASELINE_WINDOW:]
    pm, ps = PRIORS[key]
    n = len(vals)
    if n == 0:
        return {"mean": pm, "sd": ps, "n": 0, "personal": 0.0}
    m = statistics.fmean(vals)
    s = statistics.pstdev(vals) if n > 1 else ps
    w = n / (n + PRIOR_STRENGTH)
    return {
        "mean": w * m + (1 - w) * pm,
        "sd": max(SD_FLOOR[key], w * s + (1 - w) * ps),
        "n": n,
        "personal": round(w, 2),
    }


def sleep_need(prior_sleep):
    """Baseline need (your typical sleep, clamped 7-9h) plus a share of recent debt."""
    b = baseline(prior_sleep, "sleep")
    base = min(540.0, max(420.0, b["mean"]))
    recent = [v for v in prior_sleep if v is not None][-3:]
    debt = sum(max(0.0, base - v) for v in recent)
    return round(base + min(90.0, debt / 3.0), 1), round(base, 1), round(debt, 1)


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def recovery(hrv, rhr, sleep_min, history):
    """Recovery 0-100 from today's numbers vs. your personal baselines.

    history: prior days, oldest first, each a dict with hrv / resting_hr / sleep_min.
    Score = logistic(weighted z-score blend); an average day lands near 58.
    """
    b_hrv = baseline([d.get("hrv") for d in history], "hrv")
    b_rhr = baseline([d.get("resting_hr") for d in history], "rhr")
    need, base_need, debt = sleep_need([d.get("sleep_min") for d in history])

    z_hrv = _clamp((hrv - b_hrv["mean"]) / b_hrv["sd"], -3, 3) if hrv else 0.0
    z_rhr = _clamp(-(rhr - b_rhr["mean"]) / b_rhr["sd"], -3, 3) if rhr else 0.0
    ratio = (sleep_min or 0) / need
    z_sleep = _clamp((ratio - 0.9) / 0.1, -3, 2)

    comp = WEIGHTS["hrv"] * z_hrv + WEIGHTS["rhr"] * z_rhr + WEIGHTS["sleep"] * z_sleep
    score = int(round(_clamp(100.0 / (1.0 + math.exp(-1.5 * (comp + 0.215))), 1, 99)))
    zone = "green" if score >= 67 else ("yellow" if score >= 34 else "red")
    return {
        "score": score,
        "zone": zone,
        "composite": round(comp, 3),
        "sleep_need_min": need,
        "factors": {
            "hrv": {"value": hrv, "z": round(z_hrv, 2), "weight": WEIGHTS["hrv"],
                    "contribution": round(WEIGHTS["hrv"] * z_hrv, 3), "baseline": _round_b(b_hrv)},
            "rhr": {"value": rhr, "z": round(z_rhr, 2), "weight": WEIGHTS["rhr"],
                    "contribution": round(WEIGHTS["rhr"] * z_rhr, 3), "baseline": _round_b(b_rhr)},
            "sleep": {"value": sleep_min, "z": round(z_sleep, 2), "weight": WEIGHTS["sleep"],
                      "contribution": round(WEIGHTS["sleep"] * z_sleep, 3),
                      "need": need, "base_need": base_need, "debt": debt,
                      "performance": round(min(1.0, ratio) * 100)},
        },
    }


def _round_b(b):
    return {"mean": round(b["mean"], 1), "sd": round(b["sd"], 1), "n": b["n"], "personal": b["personal"]}
