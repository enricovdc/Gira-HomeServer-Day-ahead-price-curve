"""Offline tests for LBS 20501 Day ahead price curve.

Exercises the pure parser / aggregation helpers and the module's error path
without a HomeServer. Run with:  python3 test_price_curve.py
"""

import json
import unittest

import hsl3_20501_price_curve as mod

# Midnight-aligned UTC epoch so hour and quarter hour blocks line up.
BASE = (1_700_000_000 // 86400) * 86400


def hourly_points(count=24, price=lambda i: 0.10 + 0.001 * i, start=BASE):
    return [(start + i * 3600, price(i)) for i in range(count)]


def quarter_points(count=96, price=lambda i: float(i), start=BASE):
    return [(start + i * 900, price(i)) for i in range(count)]


class FakeDebug:
    def set(self, *a): pass
    def inc(self, *a): pass
    def avg(self, *a): pass
    def timestamp(self, *a): pass
    def log(self, *a): pass
    def exception(self, *a): pass


class FakeFramework:
    def __init__(self):
        self.outputs = {}
        self.stores = {}
        self.timers = {}

    def set_output(self, key, value):
        assert isinstance(value, (int, float, bytes)), \
            "output %s got illegal type %s" % (key, type(value))
        self.outputs[key] = value

    def set_store(self, key, value):
        self.stores[key] = value

    def set_timer(self, key, seconds):
        self.timers[key] = seconds

    def run_in_context(self, callback, params):
        callback(*params)

    def create_debug_section(self):
        return FakeDebug()


class FakeSlot:
    def __init__(self, value, changed=False):
        self.value = value
        self.changed = changed


class FakeSlots:
    def __init__(self, mapping):
        self._m = mapping

    def __getitem__(self, key):
        return self._m[key]


def default_inputs(**overrides):
    values = {
        "Trigger": 0,
        "SourceUrl": b"https://api.energyzero.nl/v1/energyprices",
        "IntervalParam": 4,
        "BlockMinutes": 60,
        "Surcharge": 0.12,
        "Vat": 21,
        "LookAhead": 6,
        "PctCheap": 25,
        "PctExpensive": 75,
    }
    values.update(overrides)
    return FakeSlots({k: FakeSlot(v) for k, v in values.items()})


def make_module(points, last_fetch, now):
    m = mod.LogicModule(FakeFramework())
    m._now = lambda: now
    m._start_fetch = lambda: None
    m.debug = FakeDebug()
    m.points = list(points)
    m.last_fetch = last_fetch
    return m


class TestAggregation(unittest.TestCase):

    def test_1_hourly_source_60min_blocks(self):
        points = hourly_points()
        step = mod.detect_step([t for t, _ in points])
        self.assertEqual(step, 3600)          # StepMinutes 60
        blocks, block_s = mod.aggregate_blocks(points, step, 60)
        self.assertEqual(block_s, 3600)
        self.assertEqual(len(blocks), 24)
        for (bs, bp), (ts, tp) in zip(blocks, points):
            self.assertEqual(bs, ts)
            self.assertAlmostEqual(bp, tp)

    def test_2_quarter_hour_source_60min_blocks(self):
        points = quarter_points()
        step = mod.detect_step([t for t, _ in points])
        self.assertEqual(step, 900)           # StepMinutes 15
        blocks, block_s = mod.aggregate_blocks(points, step, 60)
        self.assertEqual(block_s, 3600)
        self.assertEqual(len(blocks), 24)
        for k, (start, price) in enumerate(blocks):
            self.assertEqual(start, BASE + k * 3600)
            self.assertAlmostEqual(price, 4 * k + 1.5)   # avg of 4 quarters

    def test_3_quarter_hour_source_15min_blocks(self):
        points = quarter_points()
        blocks, block_s = mod.aggregate_blocks(points, 900, 15)
        self.assertEqual(block_s, 900)
        self.assertEqual(len(blocks), 96)

    def test_4_block_shorter_than_step_falls_back(self):
        self.assertEqual(mod.block_length(900, 5), 900)
        blocks, block_s = mod.aggregate_blocks(quarter_points(), 900, 5)
        self.assertEqual(block_s, 900)
        self.assertEqual(len(blocks), 96)
        # And a non-multiple is rounded down to a whole multiple of the step.
        self.assertEqual(mod.block_length(900, 50), 2700)

    def test_5_dst_gap_median_step(self):
        # Spring: one 2 hour gap in an otherwise hourly day.
        ts = [BASE + i * 3600 for i in range(24)]
        ts = ts[:3] + [t + 3600 for t in ts[3:]]      # 2h gap after hour 2
        self.assertEqual(mod.detect_step(ts), 3600)
        # Fall: a duplicated hour (0 hour gap) is removed by parse dedup,
        # and detect_step ignores non-positive gaps either way.
        dup = sorted(ts + [ts[5]])
        self.assertEqual(mod.detect_step(dup), 3600)


class TestPercentile(unittest.TestCase):

    def test_6_percentile_1_2_24_samples(self):
        self.assertAlmostEqual(mod.percentile([5.0], 25), 5.0)
        self.assertAlmostEqual(mod.percentile([5.0], 99), 5.0)
        self.assertAlmostEqual(mod.percentile([1.0, 3.0], 50), 2.0)
        self.assertAlmostEqual(mod.percentile([1.0, 3.0], 25), 1.5)
        self.assertAlmostEqual(mod.percentile([3.0, 1.0], 0), 1.0)
        self.assertAlmostEqual(mod.percentile([3.0, 1.0], 100), 3.0)
        samples = [float(i) for i in range(1, 25)]     # 1..24
        self.assertAlmostEqual(mod.percentile(samples, 25), 6.75)
        self.assertAlmostEqual(mod.percentile(samples, 75), 18.25)
        with self.assertRaises(ValueError):
            mod.percentile([], 50)


class TestParser(unittest.TestCase):

    def payload(self, points):
        return {"Prices": [{"price": p, "readingDate": t} for t, p in points]}

    def test_energyzero_shape_and_variants(self):
        pts = hourly_points(4)
        expected = [(t, p) for t, p in pts]
        self.assertEqual(mod.parse_prices(self.payload(pts)), expected)
        # top level list, alternate keys
        rows = [{"value": p, "datetime": t} for t, p in pts]
        self.assertEqual(mod.parse_prices(rows), expected)
        rows = [{"Price": p, "start": t} for t, p in pts]
        self.assertEqual(mod.parse_prices({"data": rows}), expected)
        rows = [{"price": p, "time": t} for t, p in pts]
        self.assertEqual(mod.parse_prices({"items": rows}), expected)
        # ISO timestamps with Z suffix
        rows = [{"price": 0.2, "readingDate": "2025-10-01T12:00:00.000Z"}]
        self.assertEqual(mod.parse_prices({"prices": rows}),
                         [(1759320000, 0.2)])

    def test_7_missing_price_entries_are_skipped(self):
        rows = [
            {"price": 0.10, "readingDate": BASE},
            {"readingDate": BASE + 3600},                  # no price key
            {"price": None, "readingDate": BASE + 7200},   # null price
            {"price": "oops", "readingDate": BASE + 10800},
            {"price": 0.30, "readingDate": BASE + 14400},
        ]
        self.assertEqual(mod.parse_prices({"Prices": rows}),
                         [(BASE, 0.10), (BASE + 14400, 0.30)])

    def test_8_empty_or_malformed_raises(self):
        for bad in ({}, [], {"Prices": []}, {"nonsense": 1},
                    "not json at all", {"Prices": [{"price": 1}]}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                mod.parse_prices(bad)


class TestModuleBehaviour(unittest.TestCase):

    def test_on_init_computes_outputs_from_store(self):
        now = BASE + 12 * 3600 + 600
        points = hourly_points()
        m = mod.LogicModule(FakeFramework())
        m._now = lambda: now
        m._start_fetch = lambda: None
        store = FakeSlots({
            "Curve": FakeSlot(json.dumps({"points": points}).encode("iso-8859-15")),
            "LastFetch": FakeSlot(now - 3600),
        })
        m.on_init(default_inputs(), store)
        out = m.fw.outputs
        raw_now = 0.10 + 0.001 * 12
        self.assertAlmostEqual(out["PriceNow"],
                               (raw_now + 0.12) * 1.21, places=5)
        self.assertEqual(out["BlocksKnown"], 12)   # hours 12..23 known
        self.assertEqual(out["StepMinutes"], 60.0)
        self.assertEqual(out["Heartbeat"], 1)
        self.assertTrue(out["Status"].startswith(b"OK"))
        self.assertGreaterEqual(m.fw.timers["Block"], 5)
        # prices rise with the hour, so the current block is the cheapest left
        self.assertEqual(out["Rank"], 1)
        self.assertAlmostEqual(out["MaxAhead"],
                               (0.10 + 0.001 * 18 + 0.12) * 1.21, places=5)
        self.assertAlmostEqual(out["MinAhead"],
                               (0.10 + 0.001 * 13 + 0.12) * 1.21, places=5)

    def test_8b_fetch_failure_keeps_previous_curve(self):
        now = BASE + 6 * 3600 + 60
        points = hourly_points()
        m = make_module(points, last_fetch=now - 1800, now=now)
        m._recalc()
        heartbeat_before = m.fw.outputs["Heartbeat"]
        price_before = m.fw.outputs["PriceNow"]
        m._fetch_fail("connection timed out")
        self.assertEqual(m.points, points)             # curve intact
        self.assertEqual(m.fw.timers["Retry"], 900)
        self.assertAlmostEqual(m.fw.outputs["PriceNow"], price_before)
        self.assertTrue(m.fw.outputs["Status"].startswith(b"FETCH FAILED"))
        # data still valid, so the heartbeat keeps beating
        self.assertEqual(m.fw.outputs["Heartbeat"], 1 - heartbeat_before)

    def test_failure_mode_zeros_and_frozen_heartbeat(self):
        now = BASE + 40 * 3600          # data is 40 h old -> stale
        m = make_module(hourly_points(), last_fetch=BASE, now=now)
        m.heartbeat = 1
        m._recalc()
        out = m.fw.outputs
        for key in ("PriceNow", "ThrCheap", "ThrExpensive",
                    "MaxAhead", "MinAhead", "AvgPrice"):
            self.assertEqual(out[key], 0.0, key)
        self.assertEqual(out["Rank"], 0)
        self.assertEqual(out["BlocksKnown"], 0)
        self.assertNotIn("Heartbeat", out)             # NOT toggled, not sent
        self.assertEqual(m.heartbeat, 1)
        self.assertTrue(out["Status"].startswith(b"STALE"))
        self.assertAlmostEqual(out["DataAge"], 40.0, places=1)

    def test_string_outputs_are_bytes_numbers_are_numeric(self):
        now = BASE + 3600 + 30
        m = make_module(hourly_points(), last_fetch=now - 60, now=now)
        m._recalc()
        for key, value in m.fw.outputs.items():
            if key == "Status":
                self.assertIsInstance(value, bytes)
            else:
                self.assertIsInstance(value, (int, float))


if __name__ == "__main__":
    unittest.main(verbosity=2)
