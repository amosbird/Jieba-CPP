#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Download the cppjieba `hmm_model.utf8` from a pinned commit, verify its
SHA-256 checksum, and produce:
 - `jieba_hmm_model.dat`: a C++ fragment with
   - start_prob as single-line double[4]
   - trans_prob as single-line double[4][4]
   where the entries use the original numeric literals from the file;
 - `hmm_emit_le.dat.zst` and `hmm_emit_be.dat.zst`: the emission table, a
   double[4][65536] indexed by state and code point, in little- and big-endian
   byte order, compressed with zstd. Entries not present in the source are
   -3.14e+100 (the `Z` of the C++ code).

The emission table takes 2 MiB, and most of its entries are `Z`, so it is
embedded compressed (about 0.12 MiB) and decompressed on first use.

The source URL points to a specific commit (not a branch ref), and the
response is verified against a hard-coded SHA-256 before use, so regeneration
is fully reproducible and resistant to upstream tampering even though the
cppjieba repository is archived.
"""
import hashlib
import os
import struct
import sys
import urllib.request

import zstandard

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# Output directory: the embedded data lives in ../data relative to this script
# (tools/ -> data/). Fall back to the script dir if data/ does not exist.
DATA_DIR = os.path.normpath(os.path.join(SCRIPT_DIR, "..", "data"))
if not os.path.isdir(DATA_DIR):
    DATA_DIR = SCRIPT_DIR

# Pin to a specific cppjieba commit so regeneration is reproducible and the
# downloaded bytes are auditable. The cppjieba repository is archived, so this
# commit will not change underneath us; the checksum below is the additional
# defense against the upstream repository being tampered with.
CPPJIEBA_COMMIT = "eed6bfe483105d1db4bfbebaf796f60c173d6e84"
HMM_URL = f"https://raw.githubusercontent.com/yanyiwu/cppjieba/{CPPJIEBA_COMMIT}/dict/hmm_model.utf8"
HMM_SHA256 = "f17790586ac86dd048c8adffed052c4bd2b28ed0682972c1275e59040c0589a7"

STATE_ORDER = ["B", "E", "M", "S"]
STATE_COUNT = 4
MAX_RUNE = 65536
Z_VALUE = "-3.14e+100"  # the value of missing entries, `Z` in the C++ code


def fetch_verified_lines(url, expected_sha256):
    with urllib.request.urlopen(url) as f:
        data = f.read()
    actual_sha256 = hashlib.sha256(data).hexdigest()
    if actual_sha256 != expected_sha256:
        raise RuntimeError(
            f"SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual_sha256}"
        )
    # preserve original lines without altering spacing
    return data.decode("utf-8").splitlines()


def parse_model(lines):
    # parse start_prob (keep string tokens)
    start_prob = None
    for i, ln in enumerate(lines):
        if ln.strip().startswith("#prob_start"):
            # the next non-empty line is the start probs
            for j in range(i + 1, len(lines)):
                s = lines[j].strip()
                if s:
                    start_prob = s.split()
                    break
            break
    if start_prob is None:
        raise RuntimeError("start_prob not found")

    # parse trans_prob 4x4 (keep strings)
    trans_prob = []
    for i, ln in enumerate(lines):
        if ln.strip().startswith("#prob_trans"):
            # read next 4 non-empty lines
            k = i + 1
            while len(trans_prob) < STATE_COUNT and k < len(lines):
                s = lines[k].strip()
                if s:
                    trans_prob.append(s.split())
                k += 1
            break
    if len(trans_prob) != STATE_COUNT:
        raise RuntimeError("trans_prob not found or incomplete")

    # parse emit blocks for states B/E/M/S
    # mapping: state -> list of non-comment lines (each line may contain many items)
    emit_lines_for_state = {st: [] for st in STATE_ORDER}
    cur_state = None
    for ln in lines:
        s = ln.rstrip("\n")
        stripped = s.strip()
        # state header lines are like "#B" or "#E" etc.
        if (
            stripped.startswith("#")
            and stripped[1:] in STATE_ORDER
            and (
                stripped == f"#{stripped[1:]}"
                or stripped.startswith(f"#{stripped[1:]}:") == False
            )
        ):
            # set current state
            cur_state = stripped[1:]
            continue
        # skip other comment headers like #prob_emit etc.
        if stripped.startswith("#"):
            # If it's a line like "#B:" or "#E:..." (not seen in sample), ignore here
            continue
        if cur_state:
            # Only non-empty non-# lines that belong to current state
            if stripped:
                emit_lines_for_state[cur_state].append(stripped)

    # Build per-state emit dicts: codepoint -> prob_string
    # We'll keep the prob as the original string token (no float conversion)
    emit_maps = []
    for st in STATE_ORDER:
        mp = {}
        for ln in emit_lines_for_state.get(st, []):
            # items separated by commas, each item like "蘄:-11.015514"
            parts = ln.split(",")
            for item in parts:
                if not item:
                    continue
                # split on first colon only
                if ":" not in item:
                    continue
                rune, prob = item.split(":", 1)
                rune = rune.strip()
                prob = prob.strip()
                if rune == "":
                    continue
                # map rune character to codepoint; treat rune as one Unicode codepoint
                # If rune contains more than one UTF-16 code unit (surrogate pair) ord still works
                codepoint = ord(rune)
                mp[codepoint] = prob
        emit_maps.append(mp)

    # sanity check: emit_maps should have 4 entries
    if len(emit_maps) != STATE_COUNT:
        raise RuntimeError("emit maps incomplete")

    return start_prob, trans_prob, emit_maps


def format_cpp(start_prob, trans_prob, out_path):
    # Write single-line C++ definitions
    with open(out_path, "w", encoding="utf-8") as f:
        # start_prob single line
        f.write("static constexpr double start_prob[4] = {")
        f.write(",".join(start_prob))
        f.write("};\n")

        # trans_prob single line
        f.write("static constexpr double trans_prob[4][4] = {")
        rows = []
        for row in trans_prob:
            rows.append("{" + ",".join(row) + "}")
        f.write(",".join(rows))
        f.write("};\n")


def emit_table(emit_maps):
    """The emission table as a flat list of 4 * 65536 floats, state by state.

    The probabilities are converted with `float`, which rounds a decimal literal
    to the nearest double exactly like a C++ compiler does, so the table is the
    same as the one that was compiled from the literals.
    """
    z = float(Z_VALUE)
    table = []
    for mp in emit_maps:
        table.extend(float(mp[cp]) if cp in mp else z for cp in range(MAX_RUNE))
    return table


def write_emit_tables(emit_maps, data_dir):
    table = emit_table(emit_maps)
    count = STATE_COUNT * MAX_RUNE
    assert len(table) == count

    payload_le = struct.pack(f"<{count}d", *table)
    payload_be = struct.pack(f">{count}d", *table)

    # Symmetry self-check, as for the dictionary: the big-endian payload must be
    # the little-endian one with every double byte-swapped.
    assert len(payload_le) == len(payload_be) == 8 * count
    assert struct.unpack(f"<{count}d", payload_le) == struct.unpack(f">{count}d", payload_be)

    # The highest zstd level, as for the dictionary.
    compressor = zstandard.ZstdCompressor(level=22)
    for name, payload in (("hmm_emit_le.dat.zst", payload_le), ("hmm_emit_be.dat.zst", payload_be)):
        out_path = os.path.join(data_dir, name)
        with open(out_path, "wb") as f:
            f.write(compressor.compress(payload))
        print(f"Wrote {out_path}")


def main():
    try:
        lines = fetch_verified_lines(HMM_URL, HMM_SHA256)
        start_prob, trans_prob, emit_maps = parse_model(lines)
        out_path = os.path.join(DATA_DIR, "jieba_hmm_model.dat")
        format_cpp(start_prob, trans_prob, out_path)
        print(f"Wrote {out_path}")
        write_emit_tables(emit_maps, DATA_DIR)
    except Exception as e:
        print("Error:", e, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
