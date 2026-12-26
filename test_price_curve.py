"""Offline tests for LBS 20501 Day ahead price curve.

22 tests, no HomeServer required: the payload parser (all accepted shapes,
UTC offset timestamps, deduplication, skipping of unusable entries, error
payloads that must raise), step detection across daylight saving gaps,
block aggregation and its fallback rules, percentile interpolation,
initialisation from the stores, store persistence after a successful
fetch, the failure path that keeps the previous curve and arms the retry
timer, the stale-data zeroing with frozen heartbeat, and the output type
contract (numbers numeric, Status bytes). Run with:

    python3 test_price_curve.py
"""

import json
import os
import time
import unittest

import hsl3_20501_price_curve as mod

# Midnight-aligned UTC epoch so hour and quarter hour blocks line up.
BASE = (1_700_000_000 // 86400) * 86400


def hourly_points(count=24, price=lambda i: 0.10 + 0.001 * i, start=BASE):
    return [[start + i * 3600, price(i)] for i in range(count)]


def quarter_points(count=96, price=lambda i: float(i), start=BASE):
    return [[start + i * 900, price(i)] for i in range(count)]


class FakeTime:
    """Stands in for the time module inside the module under test."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return float(self.now)


class FakeDebug:
    def set(self, *a): pass
    def inc(self, *a): pass
    def avg(self, *a): pass
    def timestamp(self, *a): pass
    def log(self, *a): pass
    def exception(self, *a): pass


class FakeLogger:
    def info(self, *a): pass
    def error(self, *a): pass
    def warning(self, *a): pass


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

    def get_logger(self, *a, **kw):
        return FakeLogger()


class FakeSlots:
    """Mimics Hsl3Slots method-style access: value(key) and changed(key)."""

    def __init__(self, values, changed=()):
        self._values = values
        self._changed = set(changed)

    def value(self, key):
        return self._values[key]

    def changed(self, key):
        return key in self._changed


def default_inputs(changed=(), **overrides):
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
    return FakeSlots(values, changed)


class ModuleTestCase(unittest.TestCase):
    """Base: freeze module time and restore it afterwards."""

    NOW = float(BASE + 12 * 3600 + 600)

    def setUp(self):
        self._real_time = mod.time
        mod.time = FakeTime(self.NOW)

    def tearDown(self):
        mod.time = self._real_time

    def make_module(self, curve=None, last_fetch=None, block_minutes=60):
        m = mod.LogicModule(FakeFramework())
        m.debug = FakeDebug()
        m.logger = FakeLogger()
        m._start_fetch = lambda: None
        m.block_minutes = block_minutes
        if curve is not None:
            m.curve = [list(p) for p in curve]
            m.step_s = m._detect_step(m.curve)
        m.last_fetch = self.NOW - 3600 if last_fetch is None else last_fetch
        return m


class TestAggregation(ModuleTestCase):

    def test_1_hourly_source_60min_blocks(self):
        m = self.make_module(hourly_points(), block_minutes=60)
        self.assertEqual(m.step_s, 3600)          # StepMinutes 60
        self.assertEqual(m._block_s(), 3600)
        blocks = m._blocks()
        self.assertEqual(len(blocks), 24)
        for (bs, bp), (ts, tp) in zip(blocks, hourly_points()):
            self.assertEqual(bs, ts)
            self.assertAlmostEqual(bp, tp)

    def test_2_quarter_hour_source_60min_blocks(self):
        m = self.make_module(quarter_points(), block_minutes=60)
        self.assertEqual(m.step_s, 900)           # StepMinutes 15
        self.assertEqual(m._block_s(), 3600)
        blocks = m._blocks()
        self.assertEqual(len(blocks), 24)
        for k, (start, price) in enumerate(blocks):
            self.assertEqual(start, BASE + k * 3600)
            self.assertAlmostEqual(price, 4 * k + 1.5)   # avg of 4 quarters

    def test_3_quarter_hour_source_15min_blocks(self):
        m = self.make_module(quarter_points(), block_minutes=15)
        self.assertEqual(m._block_s(), 900)
        self.assertEqual(len(m._blocks()), 96)

    def test_4_block_shorter_than_step_falls_back(self):
        m = self.make_module(quarter_points(), block_minutes=5)
        self.assertEqual(m._block_s(), 900)       # falls back to the step
        self.assertEqual(len(m._blocks()), 96)
        # A non-multiple is rounded down to a whole multiple of the step.
        m.block_minutes = 50
        self.assertEqual(m._block_s(), 2700)

    def test_5_dst_gap_median_step(self):
        m = self.make_module()
        # Spring: one 2 hour gap in an otherwise hourly day.
        ts = [BASE + i * 3600 for i in range(24)]
        spring = ts[:3] + [t + 3600 for t in ts[3:]]
        self.assertEqual(m._detect_step([[t, 0.1] for t in spring]), 3600)
        # Fall: a duplicated hour gives a 0 second gap, which the 60..3600
        # filter drops before the median is taken.
        fall = sorted(ts + [ts[5]])
        self.assertEqual(m._detect_step([[t, 0.1] for t in fall]), 3600)


class TestPercentile(ModuleTestCase):

    def test_6_percentile_1_2_24_samples(self):
        m = self.make_module()
        self.assertAlmostEqual(m._percentile([5.0], 25), 5.0)
        self.assertAlmostEqual(m._percentile([5.0], 99), 5.0)
        self.assertAlmostEqual(m._percentile([1.0, 3.0], 50), 2.0)
        self.assertAlmostEqual(m._percentile([1.0, 3.0], 25), 1.5)
        self.assertAlmostEqual(m._percentile([3.0, 1.0], 0), 1.0)
        self.assertAlmostEqual(m._percentile([3.0, 1.0], 100), 3.0)
        samples = [float(i) for i in range(1, 25)]     # 1..24
        self.assertAlmostEqual(m._percentile(samples, 25), 6.75)
        self.assertAlmostEqual(m._percentile(samples, 75), 18.25)
        self.assertEqual(m._percentile([], 50), 0.0)


class TestParser(ModuleTestCase):

    def test_energyzero_shape_and_variants(self):
        m = self.make_module()
        pts = hourly_points(4)
        expected = [[float(t), p] for t, p in pts]
        payload = {"Prices": [{"price": p, "readingDate": t} for t, p in pts]}
        self.assertEqual(m._parse_prices(payload), expected)
        # top level list, alternate keys
        rows = [{"value": p, "datetime": t} for t, p in pts]
        self.assertEqual(m._parse_prices(rows), expected)
        rows = [{"Price": p, "start": t} for t, p in pts]
        self.assertEqual(m._parse_prices({"data": rows}), expected)
        rows = [{"price": p, "time": t} for t, p in pts]
        self.assertEqual(m._parse_prices({"items": rows}), expected)
        # ISO timestamps, with and without Z and milliseconds
        rows = [{"price": 0.2, "readingDate": "2025-10-01T12:00:00.000Z"},
                {"price": 0.3, "readingDate": "2025-10-01 13:00:00"}]
        self.assertEqual(m._parse_prices({"prices": rows}),
                         [[1759320000.0, 0.2], [1759323600.0, 0.3]])

    def test_utc_offset_timestamps(self):
        m = self.make_module()
        # 14:00+02:00 and 12:00Z are the same instant: 12:00 UTC.
        rows = [{"price": 0.2, "readingDate": "2025-10-01T14:00:00+02:00"},
                {"price": 0.3, "readingDate": "2025-10-01T15:00:00.000+0200"},
                {"price": 0.4, "readingDate": "2025-10-01T11:00:00-01:00"}]
        self.assertEqual(m._parse_prices({"Prices": rows[:2]}),
                         [[1759320000.0, 0.2], [1759323600.0, 0.3]])
        # 11:00-01:00 is also 12:00 UTC, so it deduplicates onto the first
        # timestamp, keeping the last value
        self.assertEqual(m._parse_prices({"Prices": rows}),
                         [[1759320000.0, 0.4], [1759323600.0, 0.3]])

    def test_duplicate_timestamps_deduplicated(self):
        m = self.make_module()
        rows = [{"price": 0.10, "readingDate": BASE},
                {"price": 0.20, "readingDate": BASE},      # duplicated hour
                {"price": 0.30, "readingDate": BASE + 3600}]
        self.assertEqual(m._parse_prices({"Prices": rows}),
                         [[float(BASE), 0.20], [float(BASE + 3600), 0.30]])

    def test_7_missing_price_entries_are_skipped(self):
        m = self.make_module()
        rows = [
            {"price": 0.10, "readingDate": BASE},
            {"readingDate": BASE + 3600},                  # no price key
            {"price": None, "readingDate": BASE + 7200},   # null price
            {"price": 0.25, "readingDate": "not a date"},  # bad timestamp
            {"price": 0.30, "readingDate": BASE + 14400},
        ]
        self.assertEqual(m._parse_prices({"Prices": rows}),
                         [[float(BASE), 0.10], [float(BASE + 14400), 0.30]])

    def test_8_empty_or_malformed_raises(self):
        m = self.make_module()
        for bad in ({}, [], {"Prices": []}, {"nonsense": 1},
                    "not json at all", 42,
                    {"Prices": [{"price": 1}]},
                    {"Prices": [{"readingDate": "junk", "price": 1}]}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                m._parse_prices(bad)


class TestModuleBehaviour(ModuleTestCase):

    def test_on_init_computes_outputs_from_store(self):
        m = mod.LogicModule(FakeFramework())
        m._start_fetch = lambda: None
        store = FakeSlots({
            "Curve": json.dumps(hourly_points()).encode("iso-8859-15"),
            "LastFetch": self.NOW - 3600,
        })
        m.on_init(default_inputs(), store)
        out = m.fw.outputs
        raw_now = 0.10 + 0.001 * 12
        self.assertAlmostEqual(out["PriceNow"],
                               (raw_now + 0.12) * 1.21, places=4)
        self.assertEqual(out["BlocksKnown"], 12)   # hours 12..23 known
        self.assertEqual(out["StepMinutes"], 60.0)
        self.assertEqual(out["Heartbeat"], 1)
        self.assertTrue(out["Status"].startswith(b"OK"))
        self.assertGreaterEqual(m.fw.timers["Block"], 5)
        # prices rise with the hour, so the current block is the cheapest left
        self.assertEqual(out["Rank"], 1)
        self.assertAlmostEqual(out["MaxAhead"],
                               (0.10 + 0.001 * 18 + 0.12) * 1.21, places=4)
        self.assertAlmostEqual(out["MinAhead"],
                               (0.10 + 0.001 * 13 + 0.12) * 1.21, places=4)
        self.assertAlmostEqual(out["DataAge"], 1.0, places=2)

    def test_8b_fetch_failure_keeps_previous_curve(self):
        m = self.make_module(hourly_points(), last_fetch=self.NOW - 1800)
        m._calculate()
        heartbeat_before = m.fw.outputs["Heartbeat"]
        price_before = m.fw.outputs["PriceNow"]
        curve_before = [list(p) for p in m.curve]
        m.fetch_running = True
        m._handle_error("connection timed out")
        self.assertEqual(m.curve, curve_before)        # curve intact
        self.assertFalse(m.fetch_running)
        self.assertEqual(m.fw.timers["Retry"], 900)
        self.assertAlmostEqual(m.fw.outputs["PriceNow"], price_before)
        # data still valid, so the heartbeat keeps beating
        self.assertEqual(m.fw.outputs["Heartbeat"], 1 - heartbeat_before)

    def test_successful_fetch_stores_curve_and_stops_retry(self):
        m = self.make_module(curve=[], last_fetch=0.0)
        m.fetch_running = True
        m._handle_prices(hourly_points())
        self.assertEqual(m.fw.timers["Retry"], 0)
        self.assertIsInstance(m.fw.stores["Curve"], bytes)
        self.assertEqual(m.fw.stores["LastFetch"], self.NOW)
        restored = json.loads(m.fw.stores["Curve"].decode("iso-8859-15"))
        self.assertEqual(len(restored), 24)
        self.assertGreater(m.fw.outputs["PriceNow"], 0.0)

    def test_failure_mode_zeros_and_frozen_heartbeat(self):
        # Data is 40 hours old: stale beyond the 36 hour limit.
        m = self.make_module(hourly_points(start=BASE - 86400),
                             last_fetch=self.NOW - 40 * 3600)
        m.heartbeat = 1
        m._calculate()
        out = m.fw.outputs
        for key in ("PriceNow", "ThrCheap", "ThrExpensive",
                    "MaxAhead", "MinAhead", "AvgPrice"):
            self.assertEqual(out[key], 0.0, key)
        self.assertEqual(out["Rank"], 0)
        self.assertEqual(out["BlocksKnown"], 0)
        self.assertNotIn("Heartbeat", out)             # NOT toggled, not sent
        self.assertEqual(m.heartbeat, 1)
        self.assertEqual(out["Status"], b"No valid price data")
        self.assertAlmostEqual(out["DataAge"], 40.0, places=1)

    def test_string_outputs_are_bytes_numbers_are_numeric(self):
        m = self.make_module(hourly_points())
        m._calculate()
        for key, value in m.fw.outputs.items():
            if key == "Status":
                self.assertIsInstance(value, bytes)
            else:
                self.assertIsInstance(value, (int, float), key)


class LocalTimeCase(ModuleTestCase):
    """Runs in Dutch local time, whatever the machine is set to."""

    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Amsterdam"
        time.tzset()
        super().setUp()

    def tearDown(self):
        super().tearDown()
        if self._tz is None:
            os.environ.pop("TZ")
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def at(self, *local):
        mod.time.now = time.mktime(local + (0, 0, 0, -1))
        return mod.time.now


class TestPublication(LocalTimeCase):

    def simulate(self, publish_hour, block_minutes=60, days=3):
        """Runs the module minute by minute against a source that publishes
        tomorrow at publish_hour. Returns (attempts, minutes without price)."""
        start = self.at(2026, 1, 12, 9, 0)
        m = self.make_module(curve=[], last_fetch=0.0,
                             block_minutes=block_minutes)
        attempts, empty = [], []

        def source():
            attempts.append(mod.time.now)
            ahead = 2 if time.localtime(mod.time.now).tm_hour >= publish_hour else 1
            first, last = m._local_midnight(0), m._local_midnight(ahead)
            m._handle_prices([[float(t), 0.1 + (t // 3600 % 24) * 0.01]
                              for t in range(first, last, 3600)])

        m._start_fetch = source
        due = {}

        def set_timer(key, seconds):
            due[key] = mod.time.now + seconds if seconds else None

        m.fw.set_timer = set_timer
        source()
        for minute in range(days * 1440):
            mod.time.now = start + minute * 60
            for key in ("Block", "Retry"):
                if due.get(key) and due[key] <= mod.time.now:
                    due[key] = None
                    m.on_timer(FakeSlots({}, changed=(key,)))
            if m.fw.outputs["PriceNow"] == 0.0:
                empty.append(minute)
        return attempts, empty

    def test_late_publication_leaves_no_gap(self):
        for block in (15, 60, 240):
            attempts, empty = self.simulate(publish_hour=15, block_minutes=block)
            self.assertEqual(empty, [], block)
            # startup, then at most one per 15 minutes from 13:00 to 15:15
            self.assertLessEqual(len(attempts), 1 + 3 * 11, block)

    def test_publication_after_midnight_recovers(self):
        # Never published in time: today's prices are fetched at midnight
        attempts, empty = self.simulate(publish_hour=24)
        self.assertLessEqual(len(empty), 3 * 16)

    def test_complete_curve_is_not_fetched_again(self):
        m = self.make_module()
        self.at(2026, 1, 12, 14, 0)
        m._handle_prices([[float(t), 0.2] for t in range(
            m._local_midnight(0), m._local_midnight(2), 3600)])
        self.assertEqual(m.fw.timers["Retry"], 0)
        self.assertFalse(m._prices_wanted())


class TestQuery(LocalTimeCase):

    def test_window_starts_at_local_midnight(self):
        m = self.make_module()
        self.at(2026, 1, 12, 0, 30)
        q = m._query("https://example.org/prices")
        self.assertEqual(q["fromDate"], "2026-01-11T23:00:00.000Z")
        self.assertEqual(q["tillDate"], "2026-01-13T22:59:59.999Z")
        self.at(2026, 7, 12, 0, 30)
        self.assertEqual(m._query("https://example.org/prices")["fromDate"],
                         "2026-07-11T22:00:00.000Z")

    def test_window_on_daylight_saving_days(self):
        m = self.make_module()
        self.at(2026, 3, 29, 12, 0)      # 23 hours
        self.assertEqual(m._local_midnight(1) - m._local_midnight(0), 23 * 3600)
        self.at(2026, 10, 25, 12, 0)     # 25 hours
        self.assertEqual(m._local_midnight(1) - m._local_midnight(0), 25 * 3600)

    def test_url_with_query_string_is_used_unchanged(self):
        m = self.make_module()
        self.assertIsNone(m._query("http://proxy.local/prices?day=today"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
