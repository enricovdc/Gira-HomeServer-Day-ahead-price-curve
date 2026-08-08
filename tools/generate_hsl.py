#!/usr/bin/env python3
"""Offline stand-in for Gira's HSL3 generator (generator3.cpython-39.pyc).

The official generator is closed-source Python 3.9 bytecode and is not
available in this build environment. This script reproduces the documented
parts of the deployable .hsl layout so the packaging pipeline and the
record 5000 field-count invariant can be verified offline:

  line 1: 5001 header (module id, name, version)
  line 2: 5000 definition record - pipe delimited with quoted fields:
          5000|"category\\name"|remanent|n_in|"label1"|...|n_out|"labelN"|"version"
          field count must equal 4 + n_inputs + 1 + n_outputs + 1
  then:   5002 input init records, 5003 output init records,
          5004 store records, 5006 timer records,
          5012 records carrying the zlib+base64 encoded Python source.

Records other than 5000 follow the conventions documented in the gira-hsl
skill for the HSL2 release format; the exact HSL3 byte layout of those
records is not publicly documented. Before importing into a production
Experte project, regenerate with the official generator:

    python generator3.cpython-39.pyc -s config.json -d

The script refuses to emit any name, category or label containing the pipe
or double quote character, mirroring the constraint that corrupts record
5000 in Experte.

Usage: python3 tools/generate_hsl.py [-s config.json] [-t out.hsl]
"""

import argparse
import base64
import json
import os
import sys
import zlib

FORBIDDEN = ('|', '"')


def check_text(kind, text):
    for ch in FORBIDDEN:
        if ch in text:
            sys.exit("ERROR: %s %r contains forbidden character %r"
                     % (kind, text, ch))
    return text


def fmt_init(entry):
    value = entry.get("init_value", 0)
    if entry["type"] == "string":
        return '"%s"' % check_text("init value", str(value))
    return repr(value) if isinstance(value, float) else str(value)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-s", "--source", default="config.json")
    ap.add_argument("-t", "--target", default=None)
    ap.add_argument("-d", "--debug", action="store_true")
    args = ap.parse_args()

    base_dir = os.path.dirname(os.path.abspath(args.source))
    with open(args.source, encoding="utf-8") as fh:
        m = json.load(fh)["module"]

    inputs = m.get("inputs", [])
    outputs = m.get("outputs", [])
    store = m.get("store", m.get("stores", []))
    timers = m.get("timer", m.get("timers", []))
    name = check_text("name", m["name"])
    category = check_text("category", m["category"])
    version = check_text("version", m["version"])
    for io in inputs + outputs:
        check_text("label", io["label"])
    for entry in store:
        if "type" not in entry:
            sys.exit("ERROR: store entry %r has no type field"
                     % entry.get("identifier"))

    source_blobs = []
    for script in m.get("scripts", []):
        path = os.path.join(base_dir, script["filename"])
        with open(path, "rb") as fh:
            source_blobs.append(fh.read())
    payload = base64.b64encode(zlib.compress(b"\n".join(source_blobs))).decode()

    lines = ['5001|%s|"%s"|"%s"' % (m["id"], name, version)]

    rec = ["5000", '"%s\\%s"' % (category, name),
           "1" if store else "0", str(len(inputs))]
    rec += ['"%s"' % i["label"] for i in inputs]
    rec.append(str(len(outputs)))
    rec += ['"%s"' % o["label"] for o in outputs]
    rec.append('"%s"' % version)
    lines.append("|".join(rec))

    for idx, entry in enumerate(inputs, 1):
        lines.append("5002|%d|%s|1" % (idx, fmt_init(entry)))
    for idx, entry in enumerate(outputs, 1):
        lines.append("5003|%d|%s|0|1" % (idx, fmt_init(entry)))
    for idx, entry in enumerate(store, 1):
        lines.append("5004|%d|%s" % (idx, fmt_init(entry)))
    for idx, entry in enumerate(timers, 1):
        lines.append('5006|%d|"%s"' % (idx, check_text("timer",
                                                       entry["identifier"])))
    for pos in range(0, len(payload), 250):
        lines.append("5012|%s" % payload[pos:pos + 250])

    target = args.target or os.path.join(base_dir,
                                         m.get("hsl_filename",
                                               "%s_module.hsl" % m["id"]))
    with open(target, "w", encoding="iso-8859-15", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")

    expected = 4 + len(inputs) + 1 + len(outputs) + 1
    got = len(lines[1].split("|"))
    print("wrote %s" % target)
    print("record 5000 fields: %d (expected %d)" % (got, expected))
    if got != expected:
        sys.exit("ERROR: field count mismatch - a label is malformed")


if __name__ == "__main__":
    main()
