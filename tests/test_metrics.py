import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import metrics, synth  # noqa: E402

BED = 1_765_000_000_000 - (1_765_000_000_000 % 60000)


class TestHRV(unittest.TestCase):
    def test_rmssd_known_series(self):
        # diffs 10, -20, 15 -> sqrt((100 + 400 + 225) / 3) = 15.545
        self.assertAlmostEqual(metrics.rmssd([800, 810, 790, 805], clean=False), 15.546, places=2)

    def test_clean_removes_missed_beat(self):
        rr = [800, 810, 1610, 805, 795, 800]
        self.assertEqual(metrics.clean_rr(rr), [800, 810, 805, 795, 800])

    def test_artifact_does_not_inflate_rmssd(self):
        rr = [800, 810, 790, 805, 1600, 800, 810, 795]
        self.assertLess(metrics.rmssd(rr), 20)
        self.assertGreater(metrics.rmssd(rr, clean=False), 300)

    def test_rmssd_matches_generated_level(self):
        rng = random.Random(1)
        rd = synth.live_stream(rng, BED, 300, hr=60, hrv=50)
        rr = [x for _, _, r in rd for x in r]
        self.assertAlmostEqual(metrics.rmssd(rr), 50, delta=8)


class TestSleep(unittest.TestCase):
    def test_detects_onset_and_wake(self):
        for seed in range(5):
            rng = random.Random(seed)
            readings, truth = synth.night(rng, BED, latency_min=20, sleep_min=420)
            res = metrics.analyze_night(readings)
            self.assertIsNotNone(res, f"seed {seed}")
            self.assertLess(abs(res["onset"] - truth["onset"]) / 60000, 25, f"onset seed {seed}")
            self.assertLess(abs(res["wake"] - truth["wake"]) / 60000, 25, f"wake seed {seed}")
            self.assertLess(abs(res["sleep_min"] - truth["sleep_min"]), 45, f"duration seed {seed}")
            self.assertAlmostEqual(res["resting_hr"], 55, delta=4)
            self.assertAlmostEqual(res["hrv"], 60, delta=20)
            self.assertGreater(res["deep_min"], 30)

    def test_too_little_data(self):
        rng = random.Random(0)
        self.assertIsNone(metrics.analyze_night(synth.live_stream(rng, BED, 300)))

    def test_no_sleep_when_awake_all_night(self):
        rng = random.Random(0)
        self.assertIsNone(metrics.analyze_night(synth.live_stream(rng, BED, 3 * 3600, hrv=10)))


class TestRecovery(unittest.TestCase):
    def history(self, n=30):
        return [{"hrv": 60 + (i % 5) - 2, "resting_hr": 55 + (i % 3) - 1, "sleep_min": 450} for i in range(n)]

    def test_baseline_shrinks_toward_prior(self):
        b0 = metrics.baseline([], "hrv")
        self.assertEqual((b0["mean"], b0["personal"]), (55.0, 0.0))
        b7 = metrics.baseline([80] * 7, "hrv")
        self.assertAlmostEqual(b7["mean"], 67.5)
        self.assertEqual(b7["personal"], 0.5)
        b30 = metrics.baseline([80] * 30, "hrv")
        self.assertGreater(b30["mean"], 75)

    def test_good_night_green_bad_night_red(self):
        h = self.history()
        good = metrics.recovery(hrv=72, rhr=52, sleep_min=480, history=h)
        avg = metrics.recovery(hrv=60, rhr=55, sleep_min=440, history=h)
        bad = metrics.recovery(hrv=42, rhr=62, sleep_min=300, history=h)
        self.assertEqual(good["zone"], "green")
        self.assertEqual(bad["zone"], "red")
        self.assertTrue(40 <= avg["score"] <= 75, avg["score"])
        self.assertGreater(good["score"], avg["score"])

    def test_sleep_debt_raises_need(self):
        need_rested, _, _ = metrics.sleep_need([480] * 10)
        need_tired, _, debt = metrics.sleep_need([480] * 7 + [300, 300, 300])
        self.assertGreater(need_tired, need_rested)
        self.assertGreater(debt, 0)


if __name__ == "__main__":
    unittest.main()
