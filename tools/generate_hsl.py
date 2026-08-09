#!/usr/bin/env python3
"""HSL3 .hsl generator for LBS 20501 - byte identical to Gira's generator3.

Fallback for environments without the official Gira HSL3 SDK generator
(generator3.cpython-39.pyc, Python 3.9). The output has been verified byte
for byte against generator3 v0.1.251111 from the official SDK for this
module's config. Record layout:

  5000  expert info: "category\\name" | remanent | n_in | input labels |
        n_out | output labels | "version" | destination_port slot | base_path slot
  4999  optional translations (one line per language)
  5001  module definition: n_in | n_out | n_timers | n_stores |
        calc-at-init (fixed 1) | coded-formula flag (fixed 0) |
        "HSL3.main.<context>" (non-alphanumeric context characters
        become underscores)
  5002  one per input:  index | init value | is_string
  5003  one per store:  index | init value | 1
  5004  one per output: index | init value | round-to-binary (fixed 0) |
        send mode (fixed 1) | is_string
  5012  formula records: HSL3.set_input_name / set_store_name /
        set_timer_name / set_output_name for identifier access, then
        HSL3.load('<module>', '<base64 of gzip source, OS byte 0xff>')

Like generator3, this script requires the plural config keys "stores" and
"timers". The .hsl wrapper is written iso-8859-15, as the HomeServer
expects; the embedded Python source is read and gzipped as UTF-8. Labels,
names, identifiers and categories must not contain the pipe or double quote
character - Experte does no escaping - and this script refuses to emit them.
The -d flag is accepted for command line compatibility with generator3 but
has no effect here.

Verification: the 5000 record is the FIRST line and its field count must be
4 + n_inputs + 1 + n_outputs + 1 + 2 (the two trailing port-forwarding slots):

    awk -F'|' 'NR==1{print NF}' 20501_price_curve.hsl

Usage: python3 tools/generate_hsl.py [-s config.json] [-t out.hsl]
"""

import argparse
import base64
import gzip
import json
import os
import sys

FORBIDDEN = ('|', '"')


def check_text(kind, text):
    for ch in FORBIDDEN:
        if ch in str(text):
            sys.exit("ERROR: %s %r contains forbidden character %r"
                     % (kind, text, ch))
    return str(text)


def fmt_init(entry):
    value = entry.get("init_value", 0)
    if entry["type"] == "string":
        return '"%s"' % check_text("init value", value)
    return repr(value) if isinstance(value, float) else str(value)


def encode_script(path):
    """Gzip with fixed mtime and OS byte 0xff, base64 encoded - byte for
    byte the transformation the girahs-hsl3 toolset applies for HSL3.load."""
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()
    data = gzip.compress(src.encode(), mtime=0)
    data = data[:9] + b"\xff" + data[10:]
    return base64.b64encode(data).decode()


def formula_record(action):
    return '5012|0|""|"%s"|""|0|0|0|0' % action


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
    stores = m.get("stores", [])
    timers = m.get("timers", [])
    name = check_text("name", m["name"])
    category = check_text("category", m["category"])
    version = check_text("version", m["version"])
    context = check_text("context", m["context"])
    for io in inputs + outputs:
        check_text("label", io["label"])
        check_text("identifier", io.get("identifier", ""))
    for entry in stores + timers:
        check_text("identifier", entry.get("identifier", ""))
    for entry in stores:
        if "type" not in entry:
            sys.exit("ERROR: store entry %r has no type field"
                     % entry.get("identifier"))

    lines = []

    rec = ["5000", '"%s\\%s"' % (category, name),
           "1" if stores else "0", str(len(inputs))]
    rec += ['"%s"' % i["label"] for i in inputs]
    rec.append(str(len(outputs)))
    rec += ['"%s"' % o["label"] for o in outputs]
    rec.append('"%s"' % version)
    rec += ["0", "0"]        # destination_port and base_path input slots
    lines.append("|".join(rec))

    for tr in m.get("translations", []):
        rec = ["4999", '"%s"' % check_text("language", tr["language"]),
               '"%s\\%s"' % (check_text("category", tr["category"]),
                             check_text("name", tr["name"]))]
        rec += ['"%s"' % check_text("label", t["label"])
                for t in tr.get("translation_inputs", [])]
        rec += ['"%s"' % check_text("label", t["label"])
                for t in tr.get("translation_outputs", [])]
        lines.append("|".join(rec))

    safe_context = "".join(c if c.isalnum() or c == "_" else "_"
                           for c in context)
    lines.append('5001|%d|%d|%d|%d|1|0|"HSL3.main.%s"'
                 % (len(inputs), len(outputs), len(timers), len(stores),
                    safe_context))

    for idx, entry in enumerate(inputs, 1):
        lines.append("5002|%d|%s|%d"
                     % (idx, fmt_init(entry),
                        1 if entry["type"] == "string" else 0))
    for idx, entry in enumerate(stores, 1):
        lines.append("5003|%d|%s|1" % (idx, fmt_init(entry)))
    for idx, entry in enumerate(outputs, 1):
        lines.append("5004|%d|%s|0|1|%d"
                     % (idx, fmt_init(entry),
                        1 if entry["type"] == "string" else 0))

    for idx, entry in enumerate(inputs, 1):
        lines.append(formula_record("HSL3.set_input_name(%d, '%s')"
                                    % (idx, entry["identifier"])))
    for idx, entry in enumerate(stores, 1):
        lines.append(formula_record("HSL3.set_store_name(%d, '%s')"
                                    % (idx, entry["identifier"])))
    for idx, entry in enumerate(timers, 1):
        lines.append(formula_record("HSL3.set_timer_name(%d, '%s')"
                                    % (idx, entry["identifier"])))
    for idx, entry in enumerate(outputs, 1):
        lines.append(formula_record("HSL3.set_output_name(%d, '%s')"
                                    % (idx, entry["identifier"])))

    for script in m.get("scripts", []):
        path = os.path.join(base_dir, script["filename"])
        module_name = os.path.splitext(os.path.basename(path))[0]
        lines.append(formula_record("HSL3.load('%s', '%s')"
                                    % (module_name, encode_script(path))))

    target = args.target or os.path.join(base_dir,
                                         m.get("hsl_filename",
                                               "%s_module.hsl" % m["id"]))
    with open(target, "w", encoding="iso-8859-15", newline="\n") as fh:
        fh.write("\n".join(lines))     # official generator3 output has no
                                       # trailing newline - stay byte identical

    expected = 4 + len(inputs) + 1 + len(outputs) + 1 + 2
    got = len(lines[0].split("|"))
    print("wrote %s" % target)
    print("record 5000 fields: %d (expected %d)" % (got, expected))
    if got != expected:
        sys.exit("ERROR: field count mismatch - a label is malformed")


if __name__ == "__main__":
    main()
