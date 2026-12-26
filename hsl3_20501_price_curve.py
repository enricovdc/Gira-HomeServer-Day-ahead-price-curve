# -*- coding: iso-8859-15 -*-
"""
HSL3 logic module 20501 - Day ahead price curve

Provides the raw figures describing the day ahead price curve. The module
deliberately makes NO decisions. Threshold comparison, state selection,
offsets, guard rails and writing to hardware are built with standard blocks
in the graphical logic editor.

Resolution handling
-------------------
Since 1 October 2025 the European day ahead market publishes 96 quarter hour
prices per day instead of 24 hourly ones. The module assumes neither: it
detects the raw step from the timestamps it receives and reports it on the
output StepMinutes.

Control resolution is a separate setting. BlockMinutes groups the raw points
into control blocks by averaging, because a quarter hour is too short to
switch a heat pump on. Run one instance with BlockMinutes 60 for slow thermal
loads and a second with BlockMinutes 15 for a charger or a pump. Both expose
the same output names.

Every price output (PriceNow, ThrCheap, ThrExpensive, MaxAhead, MinAhead,
AvgPrice) is an all in price in euro per kWh, including surcharge and VAT.
The remaining outputs are diagnostics: Rank, BlocksKnown, StepMinutes,
DataAge, Heartbeat and Status. The heartbeat toggles on every successful
recalculation and is meant to drive block 9031 Watchdog in the GLE.

Fetch schedule
--------------
At startup and on every block boundary when prices are wanted, on any change
of the Trigger input, and 900 seconds after an attempt that failed or that
did not deliver what was wanted. Prices are wanted when the data is stale,
when the curve no longer covers the current time, and from 13:00 local time
for as long as the curve does not cover tomorrow. A source that publishes
later than 13:00 is therefore asked again every 15 minutes until it does.
Fetching runs in a daemon thread with a 20 second timeout; results are
marshalled back with run_in_context.

Parser tolerance
----------------
Besides the EnergyZero shape, the parser accepts a top level list, list
keys prices, data and items, value keys price, Price and value, and
timestamp keys readingDate, ReadingDate, datetime, start and time - as
epoch numbers or ISO 8601 with Z or a numeric UTC offset (naive stamps
count as UTC). Duplicate timestamps are deduplicated keeping the last
value; unusable entries are skipped; a payload with nothing usable raises
and leaves the previous curve untouched.

Fail behaviour: with missing or stale data - never fetched, older than 36
hours, or a curve that no longer covers the current time - every price
output is set to 0, Rank and BlocksKnown are set to 0, and the heartbeat
stops.
"""

import calendar
import datetime
import json
import threading
import time

MAX_DATA_AGE_S = 36 * 3600
RETRY_S = 900
PUBLISH_HOUR = 13
HTTP_TIMEOUT_S = 20

DEFAULT_STEP_S = 3600


class LogicModule:

    # ------------------------------------------------------------------
    # Life cycle
    # ------------------------------------------------------------------

    def __init__(self, hsl3):
        self.fw = hsl3
        self.logger = None
        self.debug = None

        # curve: list of [epoch_of_the_step, raw_price_eur_per_kwh]
        self.curve = []
        self.step_s = DEFAULT_STEP_S
        self.last_fetch = 0.0
        self.fetch_running = False
        self.retry_pending = False
        self.heartbeat = 0

        self.source_url = "https://api.energyzero.nl/v1/energyprices"
        self.interval_param = 4
        self.block_minutes = 60
        self.surcharge = 0.12
        self.vat = 21.0
        self.look_ahead = 6
        self.pct_cheap = 25.0
        self.pct_expensive = 75.0

    def on_init(self, inputs, store):
        self.logger = self.fw.get_logger()
        self.debug = self.fw.create_debug_section()

        self._read_parameters(inputs)
        self._restore_from_store(store)

        self.debug.set("Curve points", len(self.curve))
        self.debug.set("StepMinutes", self.step_s / 60)
        self.debug.timestamp("Init")

        self._calculate()
        self._schedule_next_block()

        if self._prices_wanted():
            self._start_fetch()

    def on_calc(self, inputs):
        self._read_parameters(inputs)

        if inputs.changed("Trigger"):
            self._start_fetch()
            return

        self._calculate()
        self._schedule_next_block()

    def on_timer(self, timer):
        if timer.changed("Retry"):
            self.retry_pending = False
            if self._prices_wanted():
                self._start_fetch()
            return

        if timer.changed("Block"):
            self._calculate()
            self._schedule_next_block()

            # While a retry is pending the retry timer sets the pace, so short
            # blocks do not add requests on top of it.
            if self._prices_wanted() and not self.retry_pending:
                self._start_fetch()

    # ------------------------------------------------------------------
    # Parameters and persistence
    # ------------------------------------------------------------------

    def _read_parameters(self, inputs):
        url = self._as_text(inputs.value("SourceUrl"))
        if url:
            self.source_url = url.strip()

        self.interval_param = int(
            self._as_number(inputs.value("IntervalParam"), self.interval_param))

        minutes = int(self._as_number(inputs.value("BlockMinutes"), self.block_minutes))
        self.block_minutes = max(1, min(1440, minutes))

        self.surcharge = self._as_number(inputs.value("Surcharge"), self.surcharge)
        self.vat = self._as_number(inputs.value("Vat"), self.vat)

        ahead = int(self._as_number(inputs.value("LookAhead"), self.look_ahead))
        self.look_ahead = max(1, min(24, ahead))

        cheap = self._as_number(inputs.value("PctCheap"), self.pct_cheap)
        expensive = self._as_number(inputs.value("PctExpensive"), self.pct_expensive)
        self.pct_cheap = max(0.0, min(100.0, cheap))
        self.pct_expensive = max(self.pct_cheap, min(100.0, expensive))

    def _restore_from_store(self, store):
        raw = self._as_text(store.value("Curve"))
        if raw:
            try:
                data = json.loads(raw)
                self.curve = [[float(p[0]), float(p[1])] for p in data]
                self.step_s = self._detect_step(self.curve)
            except Exception:
                self.curve = []
                self._log("Stored curve unreadable, ignored")

        self.last_fetch = self._as_number(store.value("LastFetch"), 0.0)

    def _save_to_store(self):
        try:
            text = json.dumps([[int(p[0]), round(p[1], 6)] for p in self.curve])
            self.fw.set_store("Curve", text.encode("iso-8859-15", "replace"))
            self.fw.set_store("LastFetch", float(self.last_fetch))
        except Exception:
            self._log_error("Saving curve failed")

    # ------------------------------------------------------------------
    # Fetching
    # ------------------------------------------------------------------

    def _start_fetch(self):
        if self.fetch_running:
            return
        self.fetch_running = True
        threading.Thread(target=self._fetch_thread, daemon=True).start()

    def _fetch_thread(self):
        try:
            points = self._fetch_prices(self.source_url)
            self.fw.run_in_context(self._handle_prices, (points,))
        except Exception as error:
            self.fw.run_in_context(self._handle_error, (str(error),))

    def _fetch_prices(self, base_url):
        """Separate method so it can be replaced in a test."""
        import requests

        response = requests.get(base_url, params=self._query(base_url),
                                timeout=HTTP_TIMEOUT_S)
        response.raise_for_status()
        return self._parse_prices(response.json())

    def _query(self, base_url):
        """Query for today and tomorrow in local time, expressed in UTC. A URL
        that already carries a query string is used unchanged."""
        if "?" in base_url:
            return None
        pattern = "%Y-%m-%dT%H:%M:%S"
        start = datetime.datetime.utcfromtimestamp(self._local_midnight(0))
        end = datetime.datetime.utcfromtimestamp(self._local_midnight(2) - 1)
        return {
            "fromDate": start.strftime(pattern) + ".000Z",
            "tillDate": end.strftime(pattern) + ".999Z",
            "interval": self.interval_param,
            "usageType": 1,
            "inclBtw": "false",
        }

    def _parse_prices(self, data):
        """Accepts the EnergyZero shape and common variants from a local proxy."""
        rows = None
        if isinstance(data, dict):
            for key in ("Prices", "prices", "data", "items"):
                if isinstance(data.get(key), list):
                    rows = data[key]
                    break
        elif isinstance(data, list):
            rows = data

        if not rows:
            raise ValueError("No price list found in the response")

        points = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            price = self._first_key(item, ("price", "Price", "value"))
            stamp = self._first_key(
                item, ("readingDate", "ReadingDate", "datetime", "start", "time"))
            if price is None or stamp is None:
                continue
            epoch = self._to_epoch(stamp)
            if epoch is None:
                continue
            points.append([epoch, float(price)])

        if not points:
            raise ValueError("Price list contains no usable points")

        # Deduplicate by timestamp (a duplicated daylight saving hour would
        # otherwise weigh double in its block average), keeping the last value.
        unique = {}
        for epoch, price in points:
            unique[epoch] = price
        return [[epoch, unique[epoch]] for epoch in sorted(unique)]

    def _handle_prices(self, points):
        self.fetch_running = False
        self.curve = points
        self.step_s = self._detect_step(points)
        self.last_fetch = time.time()
        self._save_to_store()

        self.debug.set("Curve points", len(points))
        self.debug.set("StepMinutes", self.step_s / 60)
        self.debug.timestamp("Last fetch")

        # A successful answer can still lack tomorrow, because the source has
        # not published it yet. Keep asking until it is there.
        self._arm_retry(self._prices_wanted())

        self._calculate()
        self._schedule_next_block()

    def _handle_error(self, message):
        self.fetch_running = False
        self.debug.log("Fetch failed: " + message)
        self._log_error("Fetch failed: " + message)
        self._arm_retry(True)
        self._calculate()

    def _arm_retry(self, wanted):
        self.retry_pending = wanted
        self.fw.set_timer("Retry", RETRY_S if wanted else 0)

    # ------------------------------------------------------------------
    # Resolution handling
    # ------------------------------------------------------------------

    def _detect_step(self, points):
        """Raw publication step in seconds, taken as the median gap between
        consecutive timestamps. Robust against a missing point or a daylight
        saving transition."""
        if len(points) < 2:
            return DEFAULT_STEP_S
        gaps = []
        for i in range(1, len(points)):
            gap = points[i][0] - points[i - 1][0]
            if 60 <= gap <= 3600:
                gaps.append(gap)
        if not gaps:
            return DEFAULT_STEP_S
        gaps.sort()
        return int(gaps[len(gaps) // 2])

    def _block_s(self):
        """Control block length, never shorter than the raw step and always a
        whole multiple of it."""
        wanted = self.block_minutes * 60
        step = max(60, int(self.step_s))
        if wanted <= step:
            return step
        return (wanted // step) * step

    def _blocks(self):
        """Raw points averaged into control blocks."""
        block = self._block_s()
        buckets = {}
        for epoch, price in self.curve:
            key = epoch - (epoch % block)
            buckets.setdefault(key, []).append(price)
        return sorted([[k, sum(v) / len(v)] for k, v in buckets.items()])

    # ------------------------------------------------------------------
    # Calculation - figures only, no judgement
    # ------------------------------------------------------------------

    def _calculate(self):
        now = time.time()
        age_hours = (now - self.last_fetch) / 3600.0 if self.last_fetch else 999.0

        block = self._block_s()
        start = now - (now % block)
        window = [b for b in self._blocks() if start <= b[0] < start + 24 * 3600]

        price_now = None
        for entry in window:
            if entry[0] == start:
                price_now = self._all_in(entry[1])
                break

        if not window or price_now is None or self._data_stale():
            self._write_empty(age_hours)
            return

        values = [self._all_in(b[1]) for b in window]

        thr_cheap = self._percentile(values, self.pct_cheap)
        thr_expensive = self._percentile(values, self.pct_expensive)
        average = sum(values) / len(values)

        # Look ahead covers blocks AFTER the current one only
        horizon = now + self.look_ahead * 3600
        ahead = [self._all_in(b[1]) for b in window
                 if start + block <= b[0] <= horizon]
        max_ahead = max(ahead) if ahead else price_now
        min_ahead = min(ahead) if ahead else price_now

        rank = sorted(values).index(price_now) + 1

        self.heartbeat = 1 - self.heartbeat

        self.fw.set_output("PriceNow", float(round(price_now, 5)))
        self.fw.set_output("ThrCheap", float(round(thr_cheap, 5)))
        self.fw.set_output("ThrExpensive", float(round(thr_expensive, 5)))
        self.fw.set_output("MaxAhead", float(round(max_ahead, 5)))
        self.fw.set_output("MinAhead", float(round(min_ahead, 5)))
        self.fw.set_output("AvgPrice", float(round(average, 5)))
        self.fw.set_output("Rank", int(rank))
        self.fw.set_output("BlocksKnown", int(len(values)))
        self.fw.set_output("StepMinutes", float(self.step_s / 60.0))
        self.fw.set_output("DataAge", float(round(age_hours, 2)))
        self.fw.set_output("Heartbeat", int(self.heartbeat))
        self.fw.set_output(
            "Status",
            "OK, {0} blocks of {1} min, source step {2} min".format(
                len(values), int(block / 60), int(self.step_s / 60)
            ).encode("iso-8859-15", "replace"))

        self.debug.set("PriceNow", round(price_now, 4))
        self.debug.set("ThrCheap", round(thr_cheap, 4))
        self.debug.set("ThrExpensive", round(thr_expensive, 4))
        self.debug.set("BlockMinutes", int(block / 60))
        self.debug.set("Rank", rank)

    def _write_empty(self, age_hours):
        """No valid data. Price outputs to 0 and NO heartbeat, so the
        watchdog in the GLE trips."""
        for key in ("PriceNow", "ThrCheap", "ThrExpensive",
                    "MaxAhead", "MinAhead", "AvgPrice"):
            self.fw.set_output(key, 0.0)
        self.fw.set_output("Rank", 0)
        self.fw.set_output("BlocksKnown", 0)
        self.fw.set_output("StepMinutes", float(self.step_s / 60.0))
        self.fw.set_output("DataAge", float(round(age_hours, 2)))
        self.fw.set_output(
            "Status", "No valid price data".encode("iso-8859-15", "replace"))
        self.debug.set("Status", "No valid price data")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _all_in(self, raw_price):
        return (raw_price + self.surcharge) * (1.0 + self.vat / 100.0)

    def _percentile(self, values, pct):
        if not values:
            return 0.0
        ordered = sorted(values)
        if len(ordered) == 1:
            return ordered[0]
        position = (len(ordered) - 1) * (pct / 100.0)
        low = int(position)
        high = min(low + 1, len(ordered) - 1)
        rest = position - low
        return ordered[low] + (ordered[high] - ordered[low]) * rest

    def _data_stale(self):
        if not self.last_fetch:
            return True
        return (time.time() - self.last_fetch) > MAX_DATA_AGE_S

    def _local_midnight(self, days_ahead):
        """Epoch of local midnight today plus a number of calendar days. Goes
        through the calendar, so days of 23 and 25 hours come out right."""
        day = datetime.datetime.fromtimestamp(time.time()).replace(
            hour=0, minute=0, second=0, microsecond=0)
        return int((day + datetime.timedelta(days=days_ahead)).timestamp())

    def _covers(self, epoch):
        """True when the curve holds a price for the given moment or later."""
        return bool(self.curve) and self.curve[-1][0] + self.step_s > epoch

    def _prices_wanted(self):
        now = time.time()
        if self._data_stale() or not self._covers(now):
            return True
        if datetime.datetime.fromtimestamp(now).hour < PUBLISH_HOUR:
            return False
        # One second before the end of tomorrow must be covered
        return not self._covers(self._local_midnight(2) - 1)

    def _schedule_next_block(self):
        block = self._block_s()
        now = time.time()
        wait = block - (now % block) + 5
        self.fw.set_timer("Block", int(wait))

    def _to_epoch(self, stamp):
        if isinstance(stamp, (int, float)):
            return float(int(stamp) - (int(stamp) % 60))
        text = self._as_text(stamp)
        if not text:
            return None
        text = text.strip().replace("Z", "").replace("z", "")
        text, offset_s = self._split_utc_offset(text)
        if "." in text:
            text = text.split(".")[0]
        for pattern in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
            try:
                parsed = datetime.datetime.strptime(text, pattern)
                epoch = calendar.timegm(parsed.timetuple()) - offset_s
                return float(epoch - (epoch % 60))
            except ValueError:
                continue
        return None

    def _split_utc_offset(self, text):
        """Splits a trailing +HH:MM, -HH:MM, +HHMM or -HHMM UTC offset off an
        ISO timestamp. The date part also contains dashes, so only the exact
        trailing forms are recognised."""
        if len(text) >= 6 and text[-6] in "+-" and text[-3] == ":" \
                and text[-5:-3].isdigit() and text[-2:].isdigit():
            sign = -1 if text[-6] == "-" else 1
            offset = int(text[-5:-3]) * 3600 + int(text[-2:]) * 60
            return text[:-6], sign * offset
        if len(text) >= 5 and text[-5] in "+-" and text[-4:].isdigit():
            sign = -1 if text[-5] == "-" else 1
            offset = int(text[-4:-2]) * 3600 + int(text[-2:]) * 60
            return text[:-5], sign * offset
        return text, 0

    def _first_key(self, item, keys):
        for key in keys:
            if key in item and item[key] is not None:
                return item[key]
        return None

    def _as_text(self, value):
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("iso-8859-15", "replace")
        return str(value)

    def _as_number(self, value, default):
        try:
            if value is None:
                return default
            if isinstance(value, bytes):
                value = value.decode("iso-8859-15", "replace")
            return float(value)
        except (TypeError, ValueError):
            return default

    def _log(self, message):
        if self.logger:
            self.logger.info(message)

    def _log_error(self, message):
        if self.logger:
            self.logger.error(message)
