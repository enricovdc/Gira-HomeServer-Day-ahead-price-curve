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

```
python3 tools/generate_hsl.py -s config.json
```

The generator emits the HSL3 record layout verified against the open source
girahs-hsl3 toolset (github.com/martinwelgraven/girahs-hsl3, an independent
SDK, not affiliated with Gira) and its working example node: the 5000 expert
info record, the 5001 module definition with the HSL3.main context reference,
5002/5003/5004 init records, 5012 records that register the input, store,
timer and output identifiers, and a 5012 HSL3.load record carrying the
gzip plus base64 encoded Python source. The file is written iso-8859-15.

Gira's official generator3 (partner.gira.de, requires Python 3.9) accepts the
same config.json should you prefer to build with it:

```
python generator3.cpython-39.pyc -s config.json -d
```

Verify the record 5000 field count after generation - it must be 29
(4 + 9 inputs + 1 + 12 outputs + 1 + the 2 port forwarding slots):

```
awk -F'|' 'NR==1{print NF}' 20501_price_curve.hsl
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
