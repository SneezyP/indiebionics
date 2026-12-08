"""Band-memory download: frame decoding (against real captured frames) and night scoring."""
import os
import random
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import history, synth  # noqa: E402
from app.db import DB  # noqa: E402
from app.service import Service  # noqa: E402

# Real WHOOP 4.0 frames published with expected values in scandolo/openwhoop docs/protocol.md §8.
V24 = ("aa6400a12f1805cb6cc100f7715c67300b805454015700000000000000000000005161cda013a03dcdcc1cbbd723133ee146873f"
       "00028a46cdcc1cbbd723133ee146873f28026d029c03700257019004010c020c3000000000000001b9120000000000000a9c4cac")
V12 = ("aa5c00f02f0c053f940900da106966280080545401360195040000000000000000a34cff0050bf3b144efb3da4a4463f299c0dbf"
       "00004c42144efb3da4a4463f299c0dbff40155023b03530255016004010c020c2000000000000002e8c17c8d")
END = "aa1c00ab311002a9fc8367205337000000257e00000a0000000000007ac020f8"
ACK = "aa10005723001701257e00000a00000095660fa4"   # the correct ack for END (seq 0)
# Captured from our own band (2026-12-07): a v25 optical burst, no HR in it.
V25 = ("aa50000c2f1900ee770000832a166bc029010031880200d00ada12bc03cd0063fce40437011cfe7300bd0062fbb1ffa3f7c8f4"
       "91f5a2f70aefbfffee068cff80ff57fb02fd65ff144df43ea00700000003955f10")


class TestFrames(unittest.TestCase):
    def test_real_frames_decode(self):
        t, seq, _, d = history.parse_frame(bytes.fromhex(V24))
        self.assertEqual((t, seq), (47, 24))
        self.assertEqual(history.decode_record(seq, d), {"ts": 1734111735, "hr": 87, "rr": []})
        t, seq, _, d = history.parse_frame(bytes.fromhex(V12))
        self.assertEqual(history.decode_record(seq, d), {"ts": 1718161626, "hr": 54, "rr": [1173]})

    def test_history_end_and_ack(self):
        t, _, cmd, d = history.parse_frame(bytes.fromhex(END))
        self.assertEqual((t, cmd), (49, 2))
        self.assertEqual(int.from_bytes(d[10:14], "little"), 32293)       # trim page
        ack = history.build_frame(35, 0, 23, b"\x01" + d[10:18])
        self.assertEqual(ack.hex(), ACK)

    def test_crc_error_blocks_ack(self):
        bad = V24[:-2] + ("00" if V24[-2:] != "00" else "01")
        _, stats = history.decode_batch([V24, bad])
        self.assertEqual(stats["crc_errors"], 1)
        self.assertFalse(history.batch_looks_right(stats))

    def test_unknown_packets_block_the_ack(self):
        odd = history.build_frame(52, 1, 0, bytes(40)).hex()      # a type we don't decode
        _, stats = history.decode_batch([odd])
        self.assertEqual(stats["unknown"], 1)
        self.assertFalse(history.batch_looks_right(stats))
        console = history.build_frame(50, 1, 2, b"BLE: History burst success.").hex()
        _, with_logs = history.decode_batch([V24, console])                 # debug text is harmless
        self.assertTrue(history.batch_looks_right(with_logs))
        _, empty = history.decode_batch([])
        self.assertTrue(history.batch_looks_right(empty))

    def test_sensor_bursts_and_new_layouts_do_not_block(self):
        _, stats = history.decode_batch([V24, V25, V25])
        self.assertEqual((stats["sensor"], stats["undecoded"]), (2, 0))
        self.assertTrue(history.batch_looks_right(stats))
        ts = int(time.time()) - 60
        new = history.build_frame(47, 99, 5, bytes(4) + ts.to_bytes(4, "little") + bytes(40)).hex()
        _, stats = history.decode_batch([V24, new])
        self.assertEqual((stats["archived"], stats["new_versions"]), (1, [99]))
        self.assertTrue(history.batch_looks_right(stats))
        junk = history.build_frame(47, 99, 5, bytes(48)).hex()              # no sane timestamp
        _, stats = history.decode_batch([V24, junk])
        self.assertFalse(history.batch_looks_right(stats))

    def test_encoder_round_trip(self):
        f = history.encode_record(1765000000, 61, [980, 1002])
        t, seq, _, d = history.parse_frame(f)
        self.assertEqual(history.decode_record(seq, d), {"ts": 1765000000, "hr": 61, "rr": [980, 1002]})


class TestHistoryNights(unittest.TestCase):
    def test_downloaded_day_scores_the_night(self):
        tmp = tempfile.TemporaryDirectory()
        svc = Service(DB(url="", path=os.path.join(tmp.name, "t.db")))
        rng = random.Random(5)
        # Evening awake at ~72 bpm from 20:00, bed at 22:30, then the synthetic night.
        today = time.localtime()
        bed = time.mktime((today.tm_year, today.tm_mon, today.tm_mday - 1, 22, 30, 0, 0, 0, -1))
        evening = synth.live_stream(rng, int((bed - 2.5 * 3600) * 1000), int(2.5 * 3600), hr=74, hrv=35)
        night, truth = synth.night(rng, int(bed * 1000), sleep_min=430)
        # One record per second, as the band stores them.
        per_sec = {}
        for ts, hr, rr in evening + night:
            s = ts // 1000
            if s not in per_sec:
                per_sec[s] = (hr, [])
            per_sec[s][1].extend(rr)
        frames = [history.encode_record(s, hr, rr[:4], counter=i).hex()
                  for i, (s, (hr, rr)) in enumerate(sorted(per_sec.items()))]
        first = last = None
        for i in range(0, len(frames), 3000):        # the band sends batches
            st = svc.add_history_batch(frames[i:i + 3000])
            self.assertTrue(st["ok"], st)
            first = st["first_ts"] if first is None else min(first, st["first_ts"])
            last = max(last or 0, st["last_ts"])
        svc.add_history_batch(frames[:3000])           # re-sent batch is de-duplicated
        nights = svc.score_history(first, last)
        self.assertEqual(len(nights), 1, nights)
        self.assertLess(abs(nights[0]["sleep_min"] - truth["sleep_min"]), 45)
        self.assertIsNotNone(svc.today()["latest"])
        tmp.cleanup()


class TestSeries(unittest.TestCase):
    def test_series_merges_sources_without_double_counting(self):
        tmp = tempfile.TemporaryDirectory()
        svc = Service(DB(url="", path=os.path.join(tmp.name, "t.db")))
        now = int(time.time() * 1000)
        start = now - 10 * 60 * 1000
        live = synth.live_stream(random.Random(2), start, 600, hr=70, hrv=40)
        s = svc.start_session("live")
        svc.add_readings(s["id"], [{"ts": t, "hr": h, "rr": r} for t, h, r in live])
        # band memory covering the same 10 minutes (one record per second)
        per_sec = {}
        for t, h, r in live:
            per_sec.setdefault(t // 1000, (h, []))[1].extend(r)
        svc.add_history_batch([history.encode_record(sec, h, rr[:4]).hex() for sec, (h, rr) in per_sec.items()])

        hour = svc.series("60m", end=now)
        self.assertEqual(hour["bucket_ms"], 60000)
        self.assertLessEqual(hour["readings"], 601)                 # each second counted once
        filled = [p for p in hour["points"] if p["hr"] is not None]
        self.assertTrue(10 <= len(filled) <= 11, len(filled))
        self.assertIsNone(hour["points"][0]["hr"])                  # nothing recorded 50+ min ago -> gap
        hrvs = [p["hrv"] for p in filled if p["hrv"]]
        self.assertGreaterEqual(len(hrvs), 8)
        self.assertAlmostEqual(sorted(hrvs)[len(hrvs) // 2], 40, delta=12)

        day = svc.series("24h", end=now)
        self.assertEqual(day["bucket_ms"], 300000)
        self.assertTrue(288 <= len(day["points"]) <= 289)
        with self.assertRaises(ValueError):
            svc.series("7d")
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
