"""Application logic between the HTTP layer and the database."""
import json
import time
from datetime import datetime

from . import metrics

STALE_MS = 45 * 60 * 1000          # an open session with no data for 45 min is closed
LIVE_WINDOW_MS = 10 * 60 * 1000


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
        last = self.db.one("SELECT MAX(ts) AS ts FROM readings WHERE session_id = ?", (session_id,))
        ended = s["ended_at"] or (last and last["ts"]) or now_ms()
        self.db.execute("UPDATE sessions SET ended_at = ? WHERE id = ?", (ended, session_id))
        result = {"id": session_id, "kind": s["kind"], "sleep": None}
        if s["kind"] == "bedside":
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

    def store_night(self, r, session_id=None, is_sample=0):
        day = local_day(r["wake"])
        if session_id is not None:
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
