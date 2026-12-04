#!/usr/bin/env python3

import argparse
import json
import math
import os
import re
import sys
import tempfile
from pathlib import Path


class ConversionError(ValueError):
    pass


PATH_ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
COSTS_HEADER = "# pg_plan_replay_costs format=4\n"
CARDINALITIES_HEADER = "# pg_plan_replay_cardinalities format=2\n"


def default_costs_path(path):
    suffix = ".paths.jsonl"
    if path.name.endswith(suffix):
        return path.with_name(path.name[:-len(suffix)] + ".costs")
    return path.with_suffix(".costs")


def default_rows_path(path):
    return path.with_suffix(".rows")


def load_jsonl(path):
    records = []

    with path.open("r", encoding="utf-8") as input_file:
        for line_number, line in enumerate(input_file, start=1):
            if not line.strip():
                raise ConversionError(f"{path}:{line_number}: empty line")
            try:
                record = json.loads(line)
            except json.JSONDecodeError as error:
                raise ConversionError(
                    f"{path}:{line_number}: invalid JSON: {error.msg}"
                ) from error
            if not isinstance(record, dict):
                raise ConversionError(
                    f"{path}:{line_number}: expected a JSON object"
                )
            records.append((line_number, record))

    if not records:
        raise ConversionError(f"{path}: input file is empty")
    return records


def validate_sequence(path, line_number, record, expected):
    sequence = record.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int):
        raise ConversionError(
            f"{path}:{line_number}: sequence must be an integer"
        )
    if sequence != expected:
        raise ConversionError(
            f"{path}:{line_number}: expected sequence {expected}, got {sequence}"
        )


def numeric_value(path, line_number, container, field):
    value = container.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConversionError(
            f"{path}:{line_number}: {field} must be a number"
        )
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ConversionError(
            f"{path}:{line_number}: {field} must be finite and nonnegative"
        )
    return value


def is_compact_capture(path):
    try:
        with path.open(encoding="utf-8") as source:
            first = json.loads(source.readline())
        return isinstance(first, dict) and first.get("record") == "header"
    except (ValueError, OSError):
        return False


def read_compact_capture(path, kind):
    """Yield records and frame boundaries while validating the capture."""
    header = None
    count = 0
    frames = 0
    version = 9 if kind == "path" else 12
    with path.open(encoding="utf-8") as source:
        for number, line in enumerate(source, 1):
            try:
                row = json.loads(line)
            except ValueError as error:
                raise ConversionError(f"{path}:{number}: invalid JSON") from error
            if not isinstance(row, dict):
                raise ConversionError(f"{path}:{number}: expected an object")
            if header is None:
                if row.get("record") != "header" or row.get("format_version") != version:
                    raise ConversionError(f"{kind} capture v{version} required; recapture the query")
                if kind == "path" and (row.get("path_id_version") != 3 or
                        type(row.get("parallel_leader_participation")) is not bool):
                    raise ConversionError("invalid Path identity or parallel header")
                if kind == "cardinality" and type(row.get("replay_enabled")) is not bool:
                    raise ConversionError("invalid cardinality capture replay header")
                header, count = row, 0
            elif row.get("record") == "end":
                if type(row.get("records")) is not int or row["records"] != count:
                    raise ConversionError("capture record count mismatch")
                if kind == "path":
                    stats = row.get("stats")
                    if not isinstance(stats, dict) or type(stats.get("paths")) is not int or stats["paths"] < count:
                        raise ConversionError("invalid planning frame statistics")
                header = None
                frames += 1
            else:
                key = row.get("path_id" if kind == "path" else "cardinality_id")
                if not isinstance(key, str) or not PATH_ID_PATTERN.fullmatch(key):
                    raise ConversionError("capture ID must be 32 lowercase hex digits")
                flags = ("partial", "cost_replay_applied", "path_prune_applied") if kind == "path" else ("cardinality_replay_applied",)
                allowed = {"path_id", "parallel_workers", *flags} if kind == "path" else {"cardinality_id", *flags}
                if kind == "cardinality":
                    values = ("native_rows", "effective_rows", "estimated_rows")
                    allowed.update(("kind", "restrict_clauses", "count_clauses", *values))
                    estimate_kind = row.get("kind")
                    if estimate_kind not in ("base", "parameterized_base", "join", "parameterized_join", "index_match"):
                        raise ConversionError(f"{path}:{number}: invalid cardinality kind")
                    for field in values:
                        if field not in row or row[field] is not None:
                            numeric_value(path, number, row, field)
                    if row.get("cardinality_replay_applied") and not header["replay_enabled"]:
                        raise ConversionError(f"{path}:{number}: unexpected cardinality replay hit")
                    clauses = row.get("restrict_clauses")
                    if not isinstance(clauses, list) or any(not isinstance(clause, str) for clause in clauses):
                        raise ConversionError(f"{path}:{number}: invalid restrict_clauses")
                    alias_fields = ("aliases",)
                    if estimate_kind in ("join", "parameterized_join"):
                        alias_fields = ("outer_aliases", "inner_aliases")
                        allowed.update(("join_type", "outer_cardinality_id", "inner_cardinality_id"))
                        for field in ("outer_cardinality_id", "inner_cardinality_id"):
                            value = row.get(field)
                            if not isinstance(value, str) or not PATH_ID_PATTERN.fullmatch(value):
                                raise ConversionError(f"{path}:{number}: invalid {field}")
                        join_type = row.get("join_type")
                        if not isinstance(join_type, str) or not join_type:
                            raise ConversionError(f"{path}:{number}: invalid join_type")
                    allowed.update(alias_fields)
                    for field in alias_fields:
                        aliases = row.get(field)
                        if not isinstance(aliases, list) or any(not isinstance(alias, str) for alias in aliases):
                            raise ConversionError(f"{path}:{number}: invalid {field}")
                    count_clauses = row.get("count_clauses")
                    if "count_clauses" not in row or (
                        count_clauses is not None and (
                            not isinstance(count_clauses, list) or
                            len(count_clauses) != len(clauses) or
                            any(not isinstance(clause, str) or not clause for clause in count_clauses)
                        )
                    ):
                        raise ConversionError(f"{path}:{number}: invalid count_clauses")
                    if estimate_kind == "base":
                        allowed.update(("base_tuples", "base_rows_raw", "count_relation"))
                        for field in ("base_tuples", "base_rows_raw"):
                            numeric_value(path, number, row, field)
                        relation = row.get("count_relation")
                        if "count_relation" not in row or (
                            relation is not None and (
                                not isinstance(relation, dict) or
                                not all(isinstance(relation.get(key), str) and relation[key]
                                        for key in ("schema", "table")) or
                                type(relation.get("inherit")) is not bool
                            )
                        ):
                            raise ConversionError(f"{path}:{number}: invalid count_relation")
                if set(row) - allowed:
                    raise ConversionError("unexpected compact capture fields")
                if kind == "path" and (type(row.get("parallel_workers")) is not int or row["parallel_workers"] < 0):
                    raise ConversionError("invalid parallel_workers")
                if any(type(row.get(flag, False)) is not bool for flag in flags):
                    raise ConversionError("invalid capture flag")
                count += 1
            yield row
    if header is not None or not frames:
        raise ConversionError("incomplete capture (missing footer)")


def validate_compact_capture(path, kind):
    for _ in read_compact_capture(path, kind):
        pass


def convert_costs(path):
    if is_compact_capture(path):
        validate_compact_capture(path, "path")
        return [COSTS_HEADER]
    output = [COSTS_HEADER]

    for expected, (line_number, record) in enumerate(load_jsonl(path)):
        validate_sequence(path, line_number, record, expected)
        if record.get("format_version") != 8 or record.get("path_id_version") != 3:
            raise ConversionError("Path ID v3 required; recapture legacy files")
        path_id = record.get("path_id")
        if not isinstance(path_id, str) or not PATH_ID_PATTERN.fullmatch(path_id):
            raise ConversionError(
                f"{path}:{line_number}: path_id must be 32 lowercase hex digits"
            )
        path_record = record.get("path")
        if not isinstance(path_record, dict):
            raise ConversionError(
                f"{path}:{line_number}: path must be a JSON object"
            )
        startup_cost = numeric_value(
            path, line_number, path_record, "startup_cost"
        )
        total_cost = numeric_value(path, line_number, path_record, "total_cost")
        if startup_cost > total_cost:
            raise ConversionError(
                f"{path}:{line_number}: startup_cost exceeds total_cost"
            )
    return output


def convert_rows(path):
    validate_compact_capture(path, "cardinality")
    return [CARDINALITIES_HEADER]


def write_atomic(path, lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="ascii",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as output_file:
            temporary_name = output_file.name
            output_file.writelines(lines)
        os.replace(temporary_name, path)
    except BaseException:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass
        raise


def parse_args():
    parser = argparse.ArgumentParser(
        description="Convert pg_plan_replay JSONL captures to replay files."
    )
    parser.add_argument("paths_jsonl", type=Path, help="Path capture JSONL")
    parser.add_argument(
        "cardinality_jsonl", type=Path, nargs="?", help="Optional cardinality capture JSONL"
    )
    parser.add_argument(
        "--costs-output", type=Path, help="Output .costs file"
    )
    parser.add_argument("--rows-output", type=Path, help="Output .rows file")
    return parser.parse_args()


def main():
    args = parse_args()
    costs_output = args.costs_output or default_costs_path(args.paths_jsonl)
    rows_output = args.rows_output or (default_rows_path(args.cardinality_jsonl)
                                       if args.cardinality_jsonl else costs_output.with_suffix(".rows"))

    input_paths = {args.paths_jsonl.resolve()}
    if args.cardinality_jsonl:
        input_paths.add(args.cardinality_jsonl.resolve())
    output_paths = {costs_output.resolve(), rows_output.resolve()}
    if len(output_paths) != 2 or input_paths & output_paths:
        raise ConversionError("input and output files must all have distinct paths")

    costs = convert_costs(args.paths_jsonl)
    rows = convert_rows(args.cardinality_jsonl) if args.cardinality_jsonl else [CARDINALITIES_HEADER]
    write_atomic(costs_output, costs)
    write_atomic(rows_output, rows)

    print(f"initialized sparse costs file at {costs_output}")
    print(f"initialized sparse cardinality file at {rows_output}")


if __name__ == "__main__":
    try:
        main()
    except (ConversionError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
