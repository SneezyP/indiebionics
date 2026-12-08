"""Prove the app works on your Postgres (Neon) before deploying.

Runs the same end-to-end API tests as tests/test_api.py, plus sample-history
seeding, against DATABASE_URL, inside a throwaway schema that is dropped
afterwards. Your real tables are never touched.

    .venv/bin/python scripts/check_pg.py         # reads DATABASE_URL from env or .env
"""
import os
import random
import sys
import time
import unittest
import uuid
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ["QUIET"] = "1"


def load_env_file():
    path = os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


load_env_file()
URL = os.environ.get("DATABASE_URL", "")
if not URL:
    sys.exit("DATABASE_URL is not set (put it in .env or the environment).")

from http.server import ThreadingHTTPServer  # noqa: E402
import threading  # noqa: E402

import psycopg  # noqa: E402

from app import history, metrics, server, synth  # noqa: E402
from app.db import DB  # noqa: E402
from app.service import Service  # noqa: E402
import test_api  # noqa: E402

SCHEMA = "pl_check_" + uuid.uuid4().hex[:8]
# Neon's pooler shares server connections between clients, so a session-level
# SET search_path would leak to the live app. Use the direct (unpooled) endpoint.
DIRECT = URL.replace("-pooler.", ".", 1)


class CheckDB(DB):
    """The real DB class, pinned to a throwaway schema (also after a reconnect)."""

    def _connect_pg(self):
        super()._connect_pg()
        self.conn.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
        self.conn.execute(f"SET search_path TO {SCHEMA}")


class PgAPI(test_api.TestAPI):
    @classmethod
    def setUpClass(cls):
        server.TOKEN = ""                      # the token gate is tested separately
        server.service = Service(CheckDB(url=DIRECT))
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def test_band_memory_batch(self):
        t0 = int(time.time()) - 3600
        frames = [history.encode_record(t0 + i, 58 + i % 4, [1010 - i % 9 * 5], counter=i).hex() for i in range(1200)]
        st = self.call("/api/history/batch", {"frames": frames})
        self.assertTrue(st["ok"], st)
        self.assertEqual(st["stored"], 1200)
        again = self.call("/api/history/batch", {"frames": frames[:100]})      # re-sent batch
        self.assertTrue(again["ok"])
        status = self.call("/api/history")
        self.assertEqual(status["readings"], 1200)
        self.assertEqual(self.call("/api/history/finish", {"first_ts": st["first_ts"], "last_ts": st["last_ts"]})["nights"], [])

    def test_seed_and_clear_samples(self):
        svc = server.service
        rng = random.Random(7)
        for back in range(3, 0, -1):
            bed = datetime.now().replace(hour=22, minute=45, second=0, microsecond=0) - timedelta(days=back)
            readings, _ = synth.night(rng, int(bed.timestamp() * 1000), sleep_min=440)
            svc.store_night(metrics.analyze_night(readings), session_id=None, is_sample=1)
        n = svc.db.one("SELECT COUNT(*) AS n FROM daily_metrics WHERE is_sample = 1")["n"]
        self.assertGreaterEqual(n, 2)
        svc.clear_samples()
        self.assertEqual(svc.db.one("SELECT COUNT(*) AS n FROM sleep_sessions WHERE is_sample = 1")["n"], 0)


def main():
    host = DIRECT.split("@")[-1].split("/")[0]
    print(f"Postgres host: {host}   throwaway schema: {SCHEMA}")
    t0 = time.time()
    try:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(PgAPI)
        ok = unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
    finally:
        with psycopg.connect(DIRECT, autocommit=True) as c:
            c.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        print(f"Dropped {SCHEMA}.  {time.time() - t0:.1f}s total")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
