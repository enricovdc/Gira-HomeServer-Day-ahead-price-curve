# Gira HomeServer - Day ahead price curve (LBS 20501)

HSL3 logic module for the Gira HomeServer / FacilityServer that fetches the
EPEX day ahead electricity price curve (EnergyZero API or a compatible local
proxy), normalises it into control blocks and publishes raw figures only.

The module makes no decisions. All comparison and state logic (cheap hour
release, load shedding, run-in-the-N-cheapest-blocks) is built in the
graphical logic editor with standard blocks, so the customer can see and
change it.

## Files

| File | Purpose |
|------|---------|
| `hsl3_20501_price_curve.py` | LogicModule source (Python 3.9, HSL3 SDK) |
| `config.json` | HSL3 generator configuration |
| `log20501.html` + `style.css` | F1 help for Experte |
| `20501_price_curve.hsl` | Generated logic node |
| `test_price_curve.py` | Offline tests for parser and aggregation |
| `tools/generate_hsl.py` | Offline stand-in for the official generator |

## Build

With the official Gira HSL3 SDK (preferred, requires Python 3.9):

```
python generator3.cpython-39.pyc -s config.json -d
```

Without the SDK (offline stand-in, reproduces the documented .hsl layout):

```
python3 tools/generate_hsl.py -s config.json
```

Verify the record 5000 field count after generation - it must be 27
(4 + 9 inputs + 1 + 12 outputs + 1):

```
awk -F'|' 'NR==2{print NF}' 20501_price_curve.hsl
```

## Test

```
python3 test_price_curve.py
```

Covers hourly and quarter hour sources (the market publishes 96 quarter hour
prices per day since 1 October 2025), block aggregation and fallback rules,
daylight saving days, percentile interpolation, tolerant payload parsing and
the failure path that keeps the previous curve intact.

## Failure behaviour

When there is no valid data, or the data is older than 36 hours, every price
output goes to 0, Rank and BlocksKnown go to 0, and the Heartbeat output
stops toggling. Supervise Heartbeat with a watchdog in the logic editor: a
price of 0 would otherwise read as spot cheap to a comparator.
