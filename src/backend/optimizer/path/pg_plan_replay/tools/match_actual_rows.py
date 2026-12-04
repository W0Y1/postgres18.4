#!/usr/bin/env python3
"""Match one native estimate and its immediate inputs to saved actual rows."""

import argparse
import json
import math
from pathlib import Path

from cardinality_to_count import (
    UnsupportedEstimate,
    build_count_sql,
    find_estimate,
    join_input,
    read_frame,
)
from jsonl_to_replay import ConversionError


def observed_values(index, cardinality_id):
    observations = index.get(cardinality_id, [])
    if not isinstance(observations, list):
        raise ConversionError(f"{cardinality_id}: expected a list of row observations")
    values = set()
    for observation in observations:
        if not isinstance(observation, dict):
            raise ConversionError(f"{cardinality_id}: invalid row observation")
        rows, loops, multiplier = (
            observation.get(field)
            for field in ("actual_rows", "actual_loops", "observation_multiplier")
        )
        if (any(type(value) not in (int, float) or not math.isfinite(value)
                for value in (rows, loops, multiplier))
                or rows < 0 or loops <= 0 or multiplier <= 0):
            raise ConversionError(f"{cardinality_id}: invalid row observation")
        actual = rows * multiplier
        if not math.isfinite(actual):
            raise ConversionError(f"{cardinality_id}: invalid normalized row count")
        values.add(actual)
    return sorted(values)


def estimate_record(row):
    return {field: row[field] for field in ("cardinality_id", "kind", "native_rows")}


def match_estimate(rows, row, index):
    record = estimate_record(row)
    record["estimated_rows"] = row["estimated_rows"]
    values = observed_values(index, row["cardinality_id"])
    record["actual_rows"] = values[0] if len(values) == 1 else None
    if len(values) > 1:
        record["conflicting_actual_rows"] = values
    if not values:
        try:
            record["count_sql"] = build_count_sql(rows, row)
        except UnsupportedEstimate as error:
            record["count_unavailable"] = str(error)
    return record


def match_actual_rows(capture, actual_rows_file, cardinality_id, *, frame=None):
    rows = read_frame(capture, frame, require_native=True)
    target = find_estimate(rows, cardinality_id)
    result = {"frame": 0 if frame is None else frame}

    try:
        index = json.loads(actual_rows_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ConversionError(f"{actual_rows_file}: invalid JSON: {error.msg}") from error
    if not isinstance(index, dict) or "format_version" in index:
        raise ConversionError(f"{actual_rows_file}: expected an index keyed by cardinality ID")
    result["target"] = match_estimate(rows, target, index)
    if target["kind"] in ("join", "parameterized_join"):
        result["target"]["join_type"] = target["join_type"]
        for side in ("outer", "inner"):
            try:
                child = join_input(rows, target, side)
            except UnsupportedEstimate as error:
                result[side] = {"input_unavailable": str(error)}
            else:
                result[side] = match_estimate(rows, child, index)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("actual_rows", type=Path)
    parser.add_argument("cardinality_id")
    parser.add_argument("--frame", type=int, help="zero-based planning frame")
    args = parser.parse_args()
    try:
        result = match_actual_rows(args.capture, args.actual_rows, args.cardinality_id,
                                   frame=args.frame)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    except (ConversionError, OSError) as error:
        parser.exit(1, f"error: {error}\n")


if __name__ == "__main__":
    main()
