#!/usr/bin/env python3
"""Generate a COUNT(*) query from a trusted pg_plan_replay capture."""

import argparse
from itertools import takewhile
from pathlib import Path

if __package__:
    from .jsonl_to_replay import ConversionError, PATH_ID_PATTERN, read_compact_capture
else:
    from jsonl_to_replay import ConversionError, PATH_ID_PATTERN, read_compact_capture


class UnsupportedEstimate(ConversionError):
    pass


def read_frame(path, requested_frame, *, require_native=False):
    frame_index = -1
    selected = 0 if requested_frame is None else requested_frame
    header = None
    rows = []
    for row in read_compact_capture(path, "cardinality"):
        if row.get("record") == "header":
            frame_index += 1
            if frame_index == selected:
                header = row
        elif row.get("record") != "end" and frame_index == selected:
            rows.append(row)

    if requested_frame is None and frame_index > 0:
        raise ConversionError("capture contains multiple frames; select one with --frame")
    if header is None:
        raise ConversionError(f"frame {selected} was not found")
    if require_native and header["replay_enabled"]:
        raise ConversionError("select a planning frame captured without cardinality replay")
    return rows


def quote_identifier(name):
    if not name or "\0" in name:
        raise ConversionError("invalid SQL identifier in capture")
    return '"' + name.replace('"', '""') + '"'


def join_input(rows, row, side):
    parent_id = row["cardinality_id"]
    input_id = row[f"{side}_cardinality_id"]
    preceding = takewhile(lambda candidate: candidate is not row, rows)
    try:
        child = find_estimate(preceding, input_id)
    except ConversionError as error:
        raise UnsupportedEstimate(f"{parent_id}: {side} input {input_id}: {error}") from error
    if child["kind"] in ("base", "parameterized_base"):
        aliases = child["aliases"]
    elif child["kind"] in ("join", "parameterized_join"):
        aliases = child["outer_aliases"] + child["inner_aliases"]
    else:
        raise UnsupportedEstimate(f"{parent_id}: unsupported {side} input kind {child['kind']!r}")
    if sorted(aliases) != sorted(row[f"{side}_aliases"]):
        raise UnsupportedEstimate(f"{parent_id}: {side} input aliases disagree")
    return child


def collect_count_inputs(rows, row, tables, clauses, *, whole_table=False):
    cardinality_id = row["cardinality_id"]
    kind = row["kind"]
    if kind == "base":
        relation = row["count_relation"]
        aliases = row["aliases"]
        if relation is None or len(aliases) != 1:
            raise UnsupportedEstimate(f"{cardinality_id}: unsupported base relation")
        alias, = aliases
        if alias in tables:
            raise UnsupportedEstimate(f"{cardinality_id}: duplicate table alias {alias!r}")
        table = quote_identifier(relation["schema"]) + "." + quote_identifier(relation["table"])
        only = "" if relation["inherit"] else "ONLY "
        tables[alias] = f"{only}{table} AS {quote_identifier(alias)}"
        if whole_table:
            return
    elif kind == "join" and row["join_type"] == "inner":
        for side in ("outer", "inner"):
            collect_count_inputs(rows, join_input(rows, row, side), tables, clauses)
    else:
        label = row["join_type"] if kind == "join" else kind
        raise UnsupportedEstimate(f"{cardinality_id}: unsupported estimate kind {label!r}")

    if row["count_clauses"] is None:
        raise UnsupportedEstimate(f"{cardinality_id}: conditions cannot be reconstructed")
    clauses.extend(row["count_clauses"])


def find_estimate(rows, cardinality_id):
    if not isinstance(cardinality_id, str) or not PATH_ID_PATTERN.fullmatch(cardinality_id):
        raise ConversionError("cardinality ID must be 32 lowercase hex digits")
    matches = [row for row in rows if row["cardinality_id"] == cardinality_id]
    if not matches:
        raise ConversionError(f"{cardinality_id}: no matching estimate in this frame")
    first = matches[0]
    if any(row != first for row in matches[1:]):
        raise ConversionError(f"{cardinality_id}: estimates with this ID disagree in this frame")
    return first


def build_count_sql(rows, row, *, whole_table=False):
    if whole_table and row["kind"] != "base":
        raise UnsupportedEstimate("whole-table count requires a base estimate")
    tables = {}
    clauses = []
    collect_count_inputs(rows, row, tables, clauses, whole_table=whole_table)
    sql = "SELECT pg_catalog.count(*)\nFROM " + ",\n     ".join(tables.values())
    if clauses:
        sql += "\nWHERE " + "\n  AND ".join(f"({clause})" for clause in clauses)
    return sql + ";"


def generate_count_sql(path, cardinality_id, *, frame=None):
    rows = read_frame(path, frame)
    return build_count_sql(rows, find_estimate(rows, cardinality_id))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("cardinality_id")
    parser.add_argument("--frame", type=int, help="zero-based planning frame")
    args = parser.parse_args()
    try:
        print(generate_count_sql(args.capture, args.cardinality_id,
                                 frame=args.frame))
    except UnsupportedEstimate as error:
        parser.exit(2, f"unsupported: {error}\n")
    except (ConversionError, OSError) as error:
        parser.exit(1, f"error: {error}\n")


if __name__ == "__main__":
    main()
