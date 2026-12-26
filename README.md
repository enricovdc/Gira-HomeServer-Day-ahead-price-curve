# Gira HomeServer - Day ahead price curve (LBS 20501)

HSL3 logic module for the Gira HomeServer / FacilityServer (firmware 4.13 or
newer) that fetches the EPEX day ahead electricity price curve, normalises it
into control blocks and publishes raw all in figures only.

The module makes no decisions. Threshold comparison, state selection, offsets
and guard rails are built in the graphical logic editor with standard blocks,
so the behaviour stays visible and editable for anyone who does not read
Python. The module only does what no standard block can: fetch over HTTPS,
parse JSON, hold a day of values and sort them for percentile and rank.

Current version: **3.1** (see the changelog at the bottom).

How this module fits with the others, with worksheets for the logic editor:
[Energy management on the Gira HomeServer](https://github.com/enricovdc/Gira-Homeserver-Energy-Management).

## Files

| File | Purpose |
|------|---------|
| `hsl3_20501_price_curve.py` | LogicModule source (Python 3.9, HSL3 SDK) |
| `config.json` | Generator configuration (inputs, outputs, stores, timers) |
| `log20501.html` + `style.css` | F1 help for Experte |
| `20501_price_curve.hsl` | The logic node, built with Gira's official generator3 |
| `test_price_curve.py` | Offline test suite, 22 tests, no HomeServer needed |
| `tools/generate_hsl.py` | Fallback generator, byte identical to generator3 output |

## How it works

**Fetching.** The curve is fetched from the EnergyZero API (or a compatible
local proxy) in a daemon thread with a 20 second timeout, so the logic engine
never blocks. A fetch is started:

- at startup and on every block boundary, when prices are wanted,
- on any change of the Trigger input,
- 900 seconds after an attempt that failed, or that succeeded without
  delivering what was wanted (Retry timer).

Prices are wanted when the data is older than 36 hours, when the curve no
longer covers the current time, and from 13:00 local time for as long as the
curve does not cover all of tomorrow. Some sources publish hours after the
auction; the module keeps asking until tomorrow is there.

When the module builds the request itself (SourceUrl contains no query
string) it sends: `fromDate` and `tillDate` spanning today 00:00 until
tomorrow 23:59:59 local time, converted to UTC ISO timestamps, `interval` = the IntervalParam input,
`usageType=1` and `inclBtw=false`. A SourceUrl that already carries a query
string is used unchanged - useful for a local proxy.

**Parsing.** The parser accepts the EnergyZero shape (a `Prices` array of
objects with `price` and `readingDate`) and common variants from a local
proxy: a top level list, list keys `prices`, `data` or `items`, value keys
`price`, `Price` or `value`, and timestamp keys `readingDate`, `ReadingDate`,
`datetime`, `start` or `time`. Timestamps may be epoch numbers or ISO 8601
with `Z`, `+HH:MM` or `+HHMM` offsets; naive timestamps count as UTC.
Duplicate timestamps (a duplicated daylight saving hour) are deduplicated,
keeping the last value. Entries missing a usable price or timestamp are
skipped; a payload with nothing usable raises and leaves the previous curve
untouched.

**Resolution.** The raw publication step is detected as the median gap
between consecutive timestamps, clamped to 60..3600 seconds - the European
day ahead market publishes 96 quarter hour prices per day since
1 October 2025, and the module handles hourly and quarter hour sources
without configuration. StepMinutes reports what was detected.

**Check StepMinutes before relying on quarter hour blocks.** The interval
values of the default source are not officially documented; third party
documentation describes 4 as hourly. With an hourly source BlockMinutes 15
falls back to 60 minute blocks.

**Blocks.** Raw points are averaged into control blocks of BlockMinutes
(clamped to 1..1440). The block length is never shorter than the detected
step and is always rounded down to a whole multiple of it. All prices are
converted to an all in price: `(raw + Surcharge) * (1 + Vat / 100)`.
Thresholds are percentiles (linear interpolation) over the window from the
current block to 24 hours ahead; MaxAhead and MinAhead cover blocks strictly
after the current one up to LookAhead hours. Outputs recalculate on every
block boundary.

**Persistence.** The curve and the fetch timestamp live in two retentive
stores (`Curve`, `LastFetch`), so a restart or a failed fetch keeps working
on the last known data.

## Failure behaviour

When there is no valid data - never fetched, the stored curve has run out
(no block covers the current time), or the data is older than 36 hours - every
price output goes to 0, Rank and BlocksKnown go to 0, and the Heartbeat
output stops toggling. Supervise Heartbeat with a watchdog (block 9031) in
the logic editor: a price of 0 would otherwise read as spot cheap to a
comparator. DataAge and StepMinutes stay informative, and Status explains
the state in text.

## Installation in Experte

1. Copy `20501_price_curve.hsl` into the `logic` subdirectory of your
   HS Expert installation (or import it via the logic node import dialog).
2. Copy `log20501.html` and `style.css` next to Experte's other help files
   so F1 on the node opens the documentation. The file name is bound to the
   LBS number - do not rename it.
3. Restart Experte, place the node from *Custom modules / Energy* and wire
   it up (see below).

The node needs internet access from the HomeServer to the price API. The
module uses the `requests` library from the HomeServer's Python 3.9 bundle.
If fetching fails with a TLS error, the HomeServer's certificate store is
probably outdated - run a small local proxy and point SourceUrl at it; the
parser is deliberately tolerant about the payload shape (see above).

## Suggested wiring - building a price level with standard blocks

The intended follow-on logic, using standard blocks only (also documented in
the F1 help). The result is one number from 0 to 3 that every consumer
compares against its own threshold:

| Step | Block | Setting |
|------|-------|---------|
| Cheap now | 9023 Less or equal | PriceNow against ThrCheap |
| Expensive now | 9021 Greater or equal | PriceNow against ThrExpensive |
| Expensive ahead | 9021 Greater or equal | MaxAhead against ThrExpensive |
| Force evaluation order | 9018 Telegram delay | 0.3 s in front of the AND |
| Preload | 9002 AND, 2 in | cheap now and expensive ahead |
| Price level | 17714 State machine | preload=3, cheap=2, expensive=0, else 1 |
| Data alive | 9031 Watchdog | on Heartbeat, more than two block lengths: 9000 s for 60 minute blocks |

## Build

With the official Gira HSL3 SDK generator (Python 3.9):

```
python generator3.cpython-39.pyc -s config.json -d
```

Without the SDK:

```
python3 tools/generate_hsl.py -s config.json
```

Both produce the same file: the checked in `20501_price_curve.hsl` matches
generator3 v0.1.251111 output byte for byte, and `tools/generate_hsl.py` has
been verified against it with `cmp` for this config. Note that generator3
requires the config keys `stores` and `timers` (plural).

Verify the record 5000 field count after generation - it must be 29
(4 + 9 inputs + 1 + 12 outputs + 1 + the 2 port forwarding slots):

```
awk -F'|' 'NR==1{print NF}' 20501_price_curve.hsl
```

## Test

```
python3 test_price_curve.py
```

22 tests, no HomeServer required: hourly and quarter hour sources, block
aggregation and the fallback rules (block never shorter than the step,
rounded down to a whole multiple), step detection across daylight saving
gaps, percentile interpolation with 1, 2 and 24 samples, all accepted
payload shapes, UTC offset timestamps, timestamp deduplication, skipping of
unusable entries, error payloads that must raise, the failure path that
keeps the previous curve and the retry timer, asking again until tomorrow
is published, the query window in winter and summer time, a SourceUrl with
its own query string, initialisation from the
stores, store persistence after a successful fetch, the stale-data zeroing
with frozen heartbeat, and the output type contract (numbers numeric,
Status bytes).

## Changelog

- **3.1** - Keeps asking every 15 minutes until tomorrow's prices are there.
  Version 3.0 asked once after 13:00 and accepted an answer without tomorrow,
  which left the module without prices from midnight until 13:00. The query
  window now starts at local midnight instead of 00:00 UTC. A SourceUrl with
  a query string is now really used unchanged. Watchdog advice corrected to
  more than two block lengths. Inputs, outputs and stores are unchanged.
- **3.0** - Day ahead price curve as delivered here: automatic step
  detection (hourly and quarter hour sources), BlockMinutes control blocks,
  percentile thresholds, rank, look ahead extremes, heartbeat watchdog
  contract, retentive curve. Hardening: UTC offset timestamps parse
  correctly, duplicated DST hours deduplicate, and the 13:00 fetch triggers
  on the first block boundary after 13:00 whose publication is missing.
  The `.hsl` is built with Gira's official generator3; the bundled fallback
  generator produces byte identical output.
