"""LBS 20501 - Day ahead price curve (HSL3, Python 3.9).

Fetches the EPEX day ahead curve from an EnergyZero style API, normalises
it into control blocks and publishes raw figures only. The module makes no
decisions - all comparison and state logic belongs in the graphical logic
editor with standard blocks.

Parsing, step detection, block aggregation and the percentile maths live in
small pure module level functions so an offline test script can exercise
them without a HomeServer.
"""

import datetime
import json
import math
import statistics
import threading
import time

CHARSET = "iso-8859-15"

LIST_KEYS = ("Prices", "prices", "data", "items")
PRICE_KEYS = ("price", "Price", "value")
TS_KEYS = ("readingDate", "ReadingDate", "datetime", "start", "time")

MIN_STEP_S = 60
MAX_STEP_S = 3600
STALE_LIMIT_H = 36.0
REFRESH_AGE_H = 12.0
RETRY_S = 900
FETCH_TIMEOUT_S = 20
FETCH_HOUR = 13
NEVER_FETCHED_AGE_H = 9999.0

PRICE_OUTPUTS = ("PriceNow", "ThrCheap", "ThrExpensive",
                 "MaxAhead", "MinAhead", "AvgPrice")


# ---------------------------------------------------------------------------
# Pure helpers - no framework, no I/O, fully testable offline
# ---------------------------------------------------------------------------

def parse_timestamp(value):
    """Return epoch seconds from an epoch number, epoch string or ISO 8601
    string. Naive timestamps are treated as UTC (EnergyZero publishes UTC).
    Raises ValueError on anything unusable."""
    if isinstance(value, bool):
        raise ValueError("boolean is not a timestamp")
    if isinstance(value, (int, float)):
        v = float(value)
        if v > 1e12:            # epoch in milliseconds
            v /= 1000.0
        return int(v)
    if isinstance(value, bytes):
        value = value.decode(CHARSET, "replace")
    if isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError("empty timestamp")
        try:
            v = float(s)
            if v > 1e12:
                v /= 1000.0
            return int(v)
        except ValueError:
            pass
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    raise ValueError("unsupported timestamp %r" % (value,))


def parse_prices(payload):
    """Parse an EnergyZero style payload into a sorted list of
    (epoch_seconds, raw_price) tuples, deduplicated by timestamp.

    Accepted shapes: a dict holding the list under Prices, prices, data or
    items, or a top level list. Value keys: price, Price, value. Timestamp
    keys: readingDate, ReadingDate, datetime, start, time. Entries missing
    either key, or with unparsable values, are skipped. Raises ValueError
    when nothing usable remains."""
    if isinstance(payload, (bytes, str)):
        payload = json.loads(payload)
    rows = None
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in LIST_KEYS:
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
    if rows is None:
        raise ValueError("no price list found in payload")
    points = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        price = None
        for key in PRICE_KEYS:
            if key in row and row[key] is not None:
                price = row[key]
                break
        ts = None
        for key in TS_KEYS:
            if key in row and row[key] is not None:
                ts = row[key]
                break
        if price is None or ts is None:
            continue
        try:
            points[parse_timestamp(ts)] = float(price)
        except (ValueError, TypeError):
            continue
    if not points:
        raise ValueError("no usable price entries in payload")
    return sorted(points.items())


def detect_step(timestamps):
    """Detected raw publication step in seconds: the median gap between
    consecutive timestamps, clamped to 60..3600. The median makes a single
    daylight saving gap of 0 or 2 hours harmless."""
    if len(timestamps) < 2:
        return MAX_STEP_S
    gaps = [b - a for a, b in zip(timestamps, timestamps[1:]) if b > a]
    if not gaps:
        return MAX_STEP_S
    step = int(statistics.median(gaps))
    return max(MIN_STEP_S, min(MAX_STEP_S, step))


def block_length(step_s, block_minutes):
    """Effective block length in seconds: never shorter than the detected
    step, always a whole multiple of it."""
    block_s = int(max(1, min(1440, block_minutes))) * 60
    if block_s < step_s:
        return step_s
    return (block_s // step_s) * step_s


def aggregate_blocks(points, step_s, block_minutes):
    """Aggregate raw (epoch, price) points into control blocks by averaging.
    Blocks are aligned to the UTC epoch grid (a multiple of the block length),
    which coincides with natural hour and quarter hour boundaries.
    Returns (sorted list of (block_start_epoch, avg_price), block_seconds)."""
    block_s = block_length(step_s, block_minutes)
    sums = {}
    for ts, price in points:
        start = (int(ts) // block_s) * block_s
        total, count = sums.get(start, (0.0, 0))
        sums[start] = (total + price, count + 1)
    blocks = sorted((start, total / count)
                    for start, (total, count) in sums.items())
    return blocks, block_s


def percentile(values, pct):
    """Percentile with linear interpolation between ordered samples
    (numpy default). Raises ValueError on an empty list."""
    if not values:
        raise ValueError("percentile of empty list")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    p = max(0.0, min(100.0, float(pct)))
    pos = p / 100.0 * (len(ordered) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def all_in_price(raw, surcharge, vat_pct):
    """All in price = (raw + Surcharge) * (1 + Vat / 100)."""
    return (raw + surcharge) * (1.0 + vat_pct / 100.0)


def compute_stats(blocks, block_s, now, look_ahead_h, pct_cheap, pct_expensive):
    """Statistics over all-in price blocks at time now, or None when the
    current block is not covered by the curve.

    Thresholds, AvgPrice, Rank and BlocksKnown use the window from the
    current block to 24 hours ahead. MaxAhead and MinAhead cover blocks
    strictly after the current one, up to LookAhead hours; when no future
    block exists they fall back to PriceNow rather than 0, so a comparator
    never sees a phantom cheap hour."""
    current_start = (int(now) // block_s) * block_s
    price_now = None
    for start, price in blocks:
        if start == current_start:
            price_now = price
            break
    if price_now is None:
        return None
    window = [(s, p) for s, p in blocks
              if current_start <= s < current_start + 24 * 3600]
    window_prices = [p for _, p in window]
    ahead = [p for s, p in blocks
             if current_start < s <= current_start + look_ahead_h * 3600]
    pct_expensive = max(pct_cheap, pct_expensive)
    return {
        "PriceNow": price_now,
        "ThrCheap": percentile(window_prices, pct_cheap),
        "ThrExpensive": percentile(window_prices, pct_expensive),
        "MaxAhead": max(ahead) if ahead else price_now,
        "MinAhead": min(ahead) if ahead else price_now,
        "AvgPrice": sum(window_prices) / len(window_prices),
        "Rank": 1 + sum(1 for p in window_prices if p < price_now),
        "BlocksKnown": len(window),
    }


def build_query(interval, now):
    """Query parameters for the EnergyZero API: from local midnight today
    to local midnight in two days, expressed as UTC ISO timestamps."""
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                            0, 0, 0, 0, 0, -1))
    def fmt(t):
        return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))
    return {
        "fromDate": fmt(midnight),
        "tillDate": fmt(midnight + 2 * 86400),
        "interval": int(interval),
        "usageType": 1,
        "inclBtw": "false",
    }


# ---------------------------------------------------------------------------
# LogicModule
# ---------------------------------------------------------------------------

class LogicModule:

    def __init__(self, hsl3):
        self.fw = hsl3
        self.debug = None
        self.points = []            # sorted list of (epoch, raw price)
        self.last_fetch = 0.0
        self.heartbeat = 0
        self._fetching = False
        self._block_s = 3600
        self._source_url = "https://api.energyzero.nl/v1/energyprices"
        self._interval = 4
        self._block_minutes = 60
        self._surcharge = 0.12
        self._vat = 21.0
        self._look_ahead = 6.0
        self._pct_cheap = 25.0
        self._pct_expensive = 75.0

    def _now(self):
        return time.time()

    # -- framework hooks ----------------------------------------------------

    def on_init(self, inputs, store):
        self.debug = self.fw.create_debug_section()
        self.debug.set("Fetches", 0)
        self.debug.set("Errors", 0)
        self.debug.set("Points", 0)
        self._read_inputs(inputs)
        self._load_store(store)
        self.debug.set("Points", len(self.points))
        self._recalc()
        if self._needs_fetch(self._now()):
            self._start_fetch()

    def on_calc(self, inputs):
        trigger_changed = bool(inputs["Trigger"].changed)
        self._read_inputs(inputs)
        self._recalc()
        if trigger_changed:
            self._start_fetch()

    def on_timer(self, timer):
        if timer["Retry"].changed:
            self._start_fetch()
        if timer["Block"].changed:
            self._recalc()
            if self._daily_fetch_due(self._now()):
                self._start_fetch()

    # -- input and store handling -------------------------------------------

    def _read_inputs(self, inputs):
        url = inputs["SourceUrl"].value
        if isinstance(url, bytes):
            url = url.decode(CHARSET, "replace")
        url = (url or "").strip()
        if url:
            self._source_url = url
        self._interval = int(inputs["IntervalParam"].value)
        self._block_minutes = int(max(1, min(1440, inputs["BlockMinutes"].value)))
        self._surcharge = float(inputs["Surcharge"].value)
        self._vat = float(inputs["Vat"].value)
        self._look_ahead = float(max(1, min(24, inputs["LookAhead"].value)))
        self._pct_cheap = float(max(0, min(100, inputs["PctCheap"].value)))
        self._pct_expensive = float(max(self._pct_cheap,
                                        min(100, inputs["PctExpensive"].value)))

    def _load_store(self, store):
        raw = store["Curve"].value
        try:
            if isinstance(raw, bytes):
                raw = raw.decode(CHARSET, "replace")
            data = json.loads(raw) if raw else None
            pts = data.get("points") if isinstance(data, dict) else data
            self.points = sorted((int(t), float(p)) for t, p in pts)
        except Exception:
            self.points = []
        try:
            self.last_fetch = float(store["LastFetch"].value or 0.0)
        except (TypeError, ValueError):
            self.last_fetch = 0.0

    # -- fetch scheduling ---------------------------------------------------

    def _needs_fetch(self, now):
        if not self.points or self.last_fetch <= 0:
            return True
        if (now - self.last_fetch) > REFRESH_AGE_H * 3600:
            return True
        if self.points[-1][0] <= now:       # curve no longer covers the future
            return True
        return False

    def _daily_fetch_due(self, now):
        lt = time.localtime(now)
        if lt.tm_hour < FETCH_HOUR:
            return False
        today_publish = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                     FETCH_HOUR, 0, 0, 0, 0, -1))
        return self.last_fetch < today_publish

    # -- fetching (daemon thread, marshalled back with run_in_context) ------

    def _start_fetch(self):
        if self._fetching:
            return
        self._fetching = True
        url = self._source_url
        params = build_query(self._interval, self._now()) if "?" not in url else None
        worker = threading.Thread(target=self._fetch_worker,
                                  args=(url, params), daemon=True)
        worker.start()

    def _fetch_worker(self, url, params):
        try:
            import requests
            resp = requests.get(url, params=params, timeout=FETCH_TIMEOUT_S)
            resp.raise_for_status()
            points = parse_prices(resp.json())
            self.fw.run_in_context(self._fetch_ok, (points,))
        except Exception as exc:
            self.fw.run_in_context(self._fetch_fail, ("%s" % exc,))

    def _fetch_ok(self, points):
        self._fetching = False
        now = self._now()
        fresh = [(t, p) for t, p in points if t >= now - STALE_LIMIT_H * 3600]
        if not fresh:
            self._fetch_fail("payload contained no current data")
            return
        self.points = fresh
        self.last_fetch = now
        self.fw.set_store("Curve",
                          json.dumps({"points": self.points}).encode(CHARSET, "replace"))
        self.fw.set_store("LastFetch", float(now))
        self.fw.set_timer("Retry", 0)
        self.debug.inc("Fetches")
        self.debug.set("Points", len(self.points))
        self._recalc()

    def _fetch_fail(self, message):
        self._fetching = False
        self.debug.inc("Errors")
        self.debug.log("fetch failed: %s" % message)
        self.fw.set_timer("Retry", RETRY_S)
        short = message.replace("|", "/").replace('"', "'")[:120]
        self._recalc(status_override="FETCH FAILED - %s - retry in %d s"
                                     % (short, RETRY_S))

    # -- output computation -------------------------------------------------

    def _recalc(self, status_override=None):
        now = self._now()
        age_h = ((now - self.last_fetch) / 3600.0
                 if self.last_fetch > 0 else NEVER_FETCHED_AGE_H)
        step_s = detect_step([t for t, _ in self.points])
        stats = None
        if self.points and age_h <= STALE_LIMIT_H:
            blocks, block_s = aggregate_blocks(self.points, step_s,
                                               self._block_minutes)
            allin = [(s, all_in_price(p, self._surcharge, self._vat))
                     for s, p in blocks]
            stats = compute_stats(allin, block_s, now, self._look_ahead,
                                  self._pct_cheap, self._pct_expensive)
        else:
            block_s = block_length(step_s, self._block_minutes)
        self._block_s = block_s

        if stats is not None:
            for key in PRICE_OUTPUTS:
                self.fw.set_output(key, float(round(stats[key], 6)))
            self.fw.set_output("Rank", int(stats["Rank"]))
            self.fw.set_output("BlocksKnown", int(stats["BlocksKnown"]))
            self.heartbeat = 1 - self.heartbeat
            self.fw.set_output("Heartbeat", int(self.heartbeat))
            status = ("OK - %d blocks - step %d min - age %.1f h"
                      % (stats["BlocksKnown"], step_s // 60, age_h))
        else:
            # No valid data: publish hard zeros and deliberately do NOT
            # toggle the heartbeat - a stalled heartbeat is the watchdog
            # signal, because a price of 0 would read as spot cheap.
            for key in PRICE_OUTPUTS:
                self.fw.set_output(key, 0.0)
            self.fw.set_output("Rank", 0)
            self.fw.set_output("BlocksKnown", 0)
            if not self.points:
                status = "NO DATA"
            elif age_h > STALE_LIMIT_H:
                status = "STALE - data age %.1f h" % age_h
            else:
                status = "NO CURRENT BLOCK"

        self.fw.set_output("StepMinutes",
                           float(step_s) / 60.0 if self.points else 0.0)
        self.fw.set_output("DataAge",
                           float(round(min(age_h, NEVER_FETCHED_AGE_H), 2)))
        if status_override:
            status = status_override
        self.fw.set_output("Status", status.encode(CHARSET, "replace"))

        next_boundary = (int(now) // block_s + 1) * block_s
        self.fw.set_timer("Block", int(next_boundary - now) + 5)
