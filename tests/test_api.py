"""End-to-end API test: a phone uploads a synthetic night over HTTP, the server scores it."""
import json
import os
import random
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["QUIET"] = "1"

from app import server, synth  # noqa: E402
from app.db import DB  # noqa: E402
from app.service import Service  # noqa: E402


class TestAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        server.service = Service(DB(url="", path=os.path.join(cls.tmp.name, "t.db")))
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    def call(self, path, body=None):
        req = urllib.request.Request(self.base + path, method="POST" if body is not None else "GET",
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read())

    def test_token_guards_writes_but_not_reads(self):
        import urllib.error
        old, old_private = server.TOKEN, server.PRIVATE_READS
        server.TOKEN, server.PRIVATE_READS = "secret", False
        try:
            self.assertIn("latest", self.call("/api/today"))           # viewing needs no token
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.call("/api/session/start", {"kind": "live"})       # writing does
            self.assertEqual(e.exception.code, 401)
            server.PRIVATE_READS = True
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.call("/api/today")
            self.assertEqual(e.exception.code, 401)
        finally:
            server.TOKEN, server.PRIVATE_READS = old, old_private

    def test_bedside_night_end_to_end(self):
        s = self.call("/api/session/start", {"kind": "bedside"})
        bed = int(time.time() * 1000) - 9 * 3600 * 1000
        readings, truth = synth.night(random.Random(3), bed, sleep_min=420)
        batch = [{"ts": t, "hr": h, "rr": rr} for t, h, rr in readings]
        for i in range(0, len(batch), 600):          # same batch size the phone uses
            self.call("/api/readings", {"session_id": s["id"], "readings": batch[i: i + 600]})
        self.call("/api/readings", {"session_id": s["id"], "readings": batch[:600]})   # retry is harmless
        res = self.call("/api/session/end", {"id": s["id"]})
        self.assertTrue(res["sleep"]["detected"])
        self.assertLess(abs(res["sleep"]["sleep_min"] - truth["sleep_min"]), 45)

        today = self.call("/api/today")
        self.assertIsNotNone(today["latest"])
        self.assertIn(today["latest"]["zone"], ("green", "yellow", "red"))
        night = self.call("/api/sleep")["night"]
        self.assertEqual(len(night["timeline"]["stage"]), len(night["timeline"]["hr"]))
        self.assertEqual(len(self.call("/api/trends")["days"]), 1)

    def test_overnight_live_session_is_scored(self):
        s = self.call("/api/session/start", {"kind": "live"})
        bed = int(time.time() * 1000) - 9 * 3600 * 1000
        readings, truth = synth.night(random.Random(5), bed, sleep_min=400)
        batch = [{"ts": t, "hr": h, "rr": rr} for t, h, rr in readings]
        for i in range(0, len(batch), 600):
            self.call("/api/readings", {"session_id": s["id"], "readings": batch[i: i + 600]})
        res = self.call("/api/session/end", {"id": s["id"]})
        self.assertTrue(res["sleep"]["detected"])
        self.assertLess(abs(res["sleep"]["sleep_min"] - truth["sleep_min"]), 45)

    def test_live_endpoint_returns_hrv(self):
        s = self.call("/api/session/start", {"kind": "live"})
        start = int(time.time() * 1000) - 120000
        rd = synth.live_stream(random.Random(1), start, 120, hrv=40)
        self.call("/api/readings", {"session_id": s["id"], "readings": [{"ts": t, "hr": h, "rr": r} for t, h, r in rd]})
        live = self.call("/api/live")
        self.assertEqual(live["session"]["id"], s["id"])
        self.assertGreater(len(live["points"]), 100)
        self.assertAlmostEqual(live["points"][-1]["rmssd"], 40, delta=12)
        since = live["points"][-5]["ts"]
        self.assertEqual(len(self.call(f"/api/live?since={since}")["points"]), 4)
        self.call("/api/session/end", {"id": s["id"]})

    def test_static_and_traversal(self):
        with urllib.request.urlopen(self.base + "/relay") as r:
            self.assertIn(b"Bluefy", r.read())
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(self.base + "/../app/db.py")


if __name__ == "__main__":
    unittest.main()
