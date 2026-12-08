"""Application logic between the HTTP layer and the database."""
import json
import statistics
import time
from datetime import datetime, timedelta

from . import history, metrics

STALE_MS = 45 * 60 * 1000          # an open session with no data for 45 min is closed
LIVE_WINDOW_MS = 10 * 60 * 1000
OVERNIGHT_MIN_MS = 3 * 3600 * 1000  # a live session this long is also checked for sleep
RAW_KEEP_PER_BATCH = 50            # sample of raw history frames archived per batch
NIGHT_START_H, NIGHT_END_H = 20, 12  # band-memory nights are scored 8 pm -> noon
SERIES = {"60m": (3600 * 1000, 60 * 1000), "24h": (24 * 3600 * 1000, 5 * 60 * 1000)}   # span, bucket


def now_ms():
    return int(time.time() * 1000)


def local_day(ms):
    return datetime.fromtimestamp(ms / 1000).date().isoformat()


class Service:
    def __init__(self, db):
        self.db = db

    # ------------------------------------------------------------ sessions
    def start_session(self, kind, note=None):
        if kind not in ("live", "bedside"):
            raise ValueError("kind must be 'live' or 'bedside'")
        for s in self.db.all("SELECT id FROM sessions WHERE ended_at IS NULL"):
            self.end_session(s["id"])
        sid = self.db.insert("INSERT INTO sessions (kind, note, started_at) VALUES (?, ?, ?)",
                             (kind, note, now_ms()))
        return {"id": sid, "kind": kind}

    def add_readings(self, session_id, readings):
        s = self.db.one("SELECT id, ended_at FROM sessions WHERE id = ?", (session_id,))
        if not s:
            raise LookupError("unknown session")
        rows = []
        for r in readings:
            ts, hr, rr = int(r["ts"]), r.get("hr"), r.get("rr") or []
            if hr is not None and not (20 <= hr <= 250):
                hr = None
            rows.append((session_id, ts, hr, json.dumps([int(x) for x in rr][:20])))
        self.db.many("INSERT INTO readings (session_id, ts, hr, rr) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT DO NOTHING", rows)
        if s["ended_at"] is not None and rows:      # late upload after the session ended
            self.db.execute("UPDATE sessions SET processed = 0 WHERE id = ?", (session_id,))
        return {"stored": len(rows)}

    def end_session(self, session_id):
        s = self.db.one("SELECT * FROM sessions WHERE id = ?", (session_id,))
        if not s:
            raise LookupError("unknown session")
        last = self.db.one("SELECT MIN(ts) AS first, MAX(ts) AS ts FROM readings WHERE session_id = ?", (session_id,))
        ended = s["ended_at"] or (last and last["ts"]) or now_ms()
        self.db.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (ended, session_id))
        result = {"id": session_id, "kind": s["kind"], "sleep": None}
        # Bedside sessions are nights by definition; a long live session left running
        # overnight is scored too (analyze_night finds no sleep in a daytime one).
        if s["kind"] == "bedside" or (s["kind"] == "live" and last["first"] and last["ts"] - last["first"] >= OVERNIGHT_MIN_MS):
            result["sleep"] = self.process_night(session_id)
        self.db.execute("UPDATE sessions SET processed = 1 WHERE id = ?", (session_id,))
        return result

    def close_stale(self):
        cutoff = now_ms() - STALE_MS
        for s in self.db.all("SELECT id, started_at FROM sessions WHERE ended_at IS NULL"):
            last = self.db.one("SELECT MAX(ts) AS ts FROM readings WHERE session_id = ?", (s["id"],))
            if (last["ts"] or s["started_at"]) < cutoff:
                self.end_session(s["id"])
        for s in self.db.all("SELECT id FROM sessions WHERE ended_at IS NOT NULL AND processed = 0"):
            self.end_session(s["id"])

    def load_readings(self, session_id, since=None):
        sql, params = "SELECT ts, hr, rr FROM readings WHERE session_id = ?", [session_id]
        if since is not None:
            sql += " AND ts > ?"
            params.append(since)
        rows = self.db.all(sql + " ORDER BY ts", params)
        return [(r["ts"], r["hr"], json.loads(r["rr"] or "[]")) for r in rows]

    # --------------------------------------------------------------- nights
    def process_night(self, session_id):
        result = metrics.analyze_night(self.load_readings(session_id))
        if not result:
            return {"detected": False}
        self.store_night(result, session_id=session_id)
        return {"detected": True, "day": local_day(result["wake"]),
                "sleep_min": result["sleep_min"], "hrv": result["hrv"], "resting_hr": result["resting_hr"]}

    def store_night(self, r, session_id=None, is_sample=0, per_day=False):
        day = local_day(r["wake"])
        if session_id is not None and per_day:     # band-memory session: one row per night
            self.db.execute("DELETE FROM sleep_sessions WHERE session_id = ? AND day = ?", (session_id, day))
        elif session_id is not None:
            self.db.execute("DELETE FROM sleep_sessions WHERE session_id = ?", (session_id,))
        sid = self.db.insert(
            "INSERT INTO sleep_sessions (session_id, day, onset, wake, in_bed_min, sleep_min, awake_min, "
            "light_min, deep_min, rem_min, gap_min, resting_hr, hrv, timeline, is_sample) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (session_id, day, r["onset"], r["wake"], r["in_bed_min"], r["sleep_min"], r["awake_min"],
             r["light_min"], r["deep_min"], r["rem_min"], r["gap_min"], r["resting_hr"], r["hrv"],
             json.dumps(r["timeline"]), is_sample))
        self.recompute_from(day)
        return sid

    def recompute_from(self, day):
        days = [d["day"] for d in self.db.all(
            "SELECT DISTINCT day FROM sleep_sessions WHERE day >= ? ORDER BY day", (day,))]
        for d in days:
            self.recompute_day(d)

    def recompute_day(self, day):
        """Pick the day's main sleep (real data beats sample, then longest) and score it."""
        sleep = self.db.one(
            "SELECT * FROM sleep_sessions WHERE day = ? ORDER BY is_sample ASC, sleep_min DESC LIMIT 1", (day,))
        if not sleep:
            self.db.execute("DELETE FROM daily_metrics WHERE day = ?", (day,))
            return None
        history = list(reversed(self.db.all(
            "SELECT hrv, resting_hr, sleep_min FROM daily_metrics WHERE day < ? ORDER BY day DESC LIMIT ?",
            (day, metrics.BASELINE_WINDOW))))
        rec = metrics.recovery(sleep["hrv"], sleep["resting_hr"], sleep["sleep_min"], history)
        self.db.execute(
            "INSERT INTO daily_metrics (day, sleep_id, resting_hr, hrv, sleep_min, sleep_need_min, recovery, "
            "zone, detail, is_sample, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (day) DO UPDATE SET sleep_id = excluded.sleep_id, resting_hr = excluded.resting_hr, "
            "hrv = excluded.hrv, sleep_min = excluded.sleep_min, sleep_need_min = excluded.sleep_need_min, "
            "recovery = excluded.recovery, zone = excluded.zone, detail = excluded.detail, "
            "is_sample = excluded.is_sample, updated_at = excluded.updated_at",
            (day, sleep["id"], sleep["resting_hr"], sleep["hrv"], sleep["sleep_min"], rec["sleep_need_min"],
             rec["score"], rec["zone"], json.dumps(rec), sleep["is_sample"], now_ms()))
        return rec

    # --------------------------------------------------------- band memory
    def history_session(self):
        """All downloaded band memory lives in one session, so re-downloads de-duplicate."""
        s = self.db.one("SELECT id FROM sessions WHERE kind = 'history'")
        if s:
            return s["id"]
        t = now_ms()
        return self.db.insert("INSERT INTO sessions (kind, note, started_at, ended_at, processed) "
                              "VALUES ('history', 'band memory', ?, ?, 1)", (t, t))

    def add_history_batch(self, frames):
        """Decode and store one batch from the band. stats['ok'] tells the phone
        whether it is safe to let the band free this batch."""
        readings, stats = history.decode_batch(frames)
        stats["ok"] = history.batch_looks_right(stats) and not (stats["archived"] and len(frames) > 2000)
        sid = self.history_session()
        rows = [(sid, ts, hr, json.dumps(rr)) for ts, hr, rr in readings]
        self.db.many("INSERT INTO readings (session_id, ts, hr, rr) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT DO NOTHING", rows)
        keep = frames if not stats["ok"] or stats["archived"] or stats["types"].keys() - {"47", "48", "50"} else frames[:RAW_KEEP_PER_BATCH]
        t = now_ms()
        self.db.many("INSERT INTO history_raw (received_at, frame) VALUES (?, ?)",
                     [(t, f) for f in keep[:2000]])
        stats["stored"] = len(rows)
        return stats

    def score_history(self, first_ts, last_ts):
        """Score every night (8 pm -> noon, local) that downloaded history touches."""
        sid = self.history_session()
        start = datetime.fromtimestamp(first_ts / 1000) - timedelta(hours=NIGHT_END_H)
        day = start.date()
        nights = []
        while True:
            a = datetime.combine(day, datetime.min.time()) + timedelta(hours=NIGHT_START_H)
            b = datetime.combine(day + timedelta(days=1), datetime.min.time()) + timedelta(hours=NIGHT_END_H)
            a_ms, b_ms = int(a.timestamp() * 1000), int(b.timestamp() * 1000)
            if a_ms > last_ts:
                break
            day += timedelta(days=1)
            rows = self.db.all("SELECT ts, hr, rr FROM readings WHERE session_id = ? AND ts >= ? AND ts < ? "
                               "ORDER BY ts", (sid, a_ms, b_ms))
            if len(rows) < 2 * 3600:             # need 2+ hours of the night
                continue
            readings = [(r["ts"], r["hr"], json.loads(r["rr"] or "[]")) for r in rows]
            evening = [hr for ts, hr, _ in readings if hr and ts < a_ms + 3 * 3600 * 1000]
            awake_ref = statistics.median(evening) if len(evening) >= 600 else None
            r = metrics.analyze_night(readings, awake_ref=awake_ref)
            if not r:
                continue
            self.store_night(r, session_id=sid, per_day=True)
            nights.append({"day": local_day(r["wake"]), "sleep_min": r["sleep_min"],
                           "hrv": r["hrv"], "resting_hr": r["resting_hr"]})
        return nights

    def history_status(self):
        sid = self.history_session()
        r = self.db.one("SELECT COUNT(*) AS n, MIN(ts) AS first, MAX(ts) AS last FROM readings "
                        "WHERE session_id = ?", (sid,))
        return {"readings": r["n"], "first_ts": r["first"], "last_ts": r["last"]}

    def clear_samples(self):
        days = [d["day"] for d in self.db.all("SELECT DISTINCT day FROM sleep_sessions WHERE is_sample = 1")]
        self.db.execute("DELETE FROM sleep_sessions WHERE is_sample = 1")
        self.db.execute("DELETE FROM daily_metrics WHERE is_sample = 1")
        if days:
            self.recompute_from(min(days))
        return {"cleared_days": len(days)}

    # ---------------------------------------------------------------- reads
    def _open_session(self):
        return self.db.one("SELECT * FROM sessions WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1")

    def today(self):
        self.close_stale()
        d = self.db.one("SELECT * FROM daily_metrics ORDER BY day DESC LIMIT 1")
        out = {"today": local_day(now_ms()), "latest": None, "open_session": self._open_session(),
               "nights": self.db.one("SELECT COUNT(*) AS n FROM daily_metrics")["n"]}
        if d:
            d["detail"] = json.loads(d["detail"] or "{}")
            s = self.db.one("SELECT id, onset, wake, in_bed_min, sleep_min, awake_min, light_min, deep_min, "
                            "rem_min, gap_min FROM sleep_sessions WHERE id = ?", (d["sleep_id"],))
            d["sleep"] = s
            out["latest"] = d
        return out

    def live(self, since=None):
        s = self._open_session() or self.db.one(
            "SELECT * FROM sessions ORDER BY started_at DESC LIMIT 1")
        if not s:
            return {"session": None, "points": []}
        last = self.db.one("SELECT MAX(ts) AS ts FROM readings WHERE session_id = ?", (s["id"],))["ts"]
        if last is None:
            return {"session": s, "points": [], "last_ts": None}
        floor = max(last - LIVE_WINDOW_MS, int(since) if since else 0)
        rows = self.load_readings(s["id"], since=floor - 60000)
        points = []
        for i, (ts, hr, _) in enumerate(rows):
            if ts <= floor:
                continue
            rr = [x for t, _, r in rows[: i + 1] if t > ts - 60000 for x in r]
            v = metrics.rmssd(rr) if len(rr) >= 20 else None
            points.append({"ts": ts, "hr": hr, "rmssd": round(v, 1) if v else None})
        return {"session": s, "points": points, "last_ts": last, "server_now": now_ms()}

    def series(self, rng="60m", end=None):
        """HR and HRV over the last hour (1-min buckets) or day (5-min buckets), from every
        source: live, bedside and band memory. One reading per second, so overlapping
        sources aren't double-counted; buckets with no data are null (a gap, not a line)."""
        if rng not in SERIES:
            raise ValueError("range must be 60m or 24h")
        span, bucket = SERIES[rng]
        end = int(end or now_ms())
        start = end - span
        start -= start % bucket
        rows = self.db.all("SELECT ts, hr, rr FROM readings WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end))
        n = (end - start + bucket - 1) // bucket
        hrs = [[] for _ in range(n)]
        beats = [[] for _ in range(n)]
        seen = set()
        for r in rows:
            sec = r["ts"] // 1000
            if sec in seen:
                continue
            seen.add(sec)
            b = (r["ts"] - start) // bucket
            if r["hr"]:
                hrs[b].append(r["hr"])
            rr = json.loads(r["rr"] or "[]")
            if rr:
                beats[b].append((sec, rr))
        points = []
        for b in range(n):
            hrv = metrics.rmssd_runs(beats[b])
            points.append({"t": start + b * bucket,
                           "hr": round(sum(hrs[b]) / len(hrs[b]), 1) if hrs[b] else None,
                           "hrv": round(hrv, 1) if hrv else None})
        return {"range": rng, "start": start, "end": end, "bucket_ms": bucket,
                "readings": len(seen), "points": points}

    def sleep(self, day=None):
        days = [r["day"] for r in self.db.all(
            "SELECT day FROM daily_metrics ORDER BY day DESC LIMIT 60")]
        if not days:
            return {"days": [], "night": None}
        day = day or days[0]
        d = self.db.one("SELECT * FROM daily_metrics WHERE day = ?", (day,))
        if not d:
            return {"days": days, "night": None}
        s = self.db.one("SELECT * FROM sleep_sessions WHERE id = ?", (d["sleep_id"],))
        s["timeline"] = json.loads(s["timeline"] or "{}")
        d["detail"] = json.loads(d["detail"] or "{}")
        return {"days": days, "day": day, "night": s, "daily": d}

    def trends(self, n=30):
        rows = list(reversed(self.db.all(
            "SELECT day, resting_hr, hrv, sleep_min, sleep_need_min, recovery, zone, is_sample "
            "FROM daily_metrics ORDER BY day DESC LIMIT ?", (n + metrics.BASELINE_WINDOW,))))
        out = []
        for i, r in enumerate(rows):
            prior = rows[max(0, i - metrics.BASELINE_WINDOW): i]
            r["hrv_baseline"] = metrics._round_b(metrics.baseline([p["hrv"] for p in prior], "hrv"))
            r["rhr_baseline"] = metrics._round_b(metrics.baseline([p["resting_hr"] for p in prior], "rhr"))
            out.append(r)
        return {"days": out[-n:]}
