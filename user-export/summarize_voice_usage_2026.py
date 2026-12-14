#!/usr/bin/env python3
"""Summarize monthly voice usage from CSV files into a single XLSX workbook.

Input assumptions (0-based indexes shown in parentheses):
- Destination: column C (2)
- Direction: column G (6)
- Start Time: column H (7)
- Adjusted duration (minutes): column L (11)

Outputs three sheets:
- OUTBOUND: OUTBOUND calls by Destination x Month
- TFN: INBOUND calls where Destination is toll-free (800/888/877/866/855/833)
- DID: INBOUND calls where Destination is not toll-free
"""

from __future__ import annotations

import argparse
import csv
from collections import defaultdict
from datetime import datetime
from pathlib import Path
import sys
from typing import DefaultDict, Dict, Iterable, List, Optional, Set, Tuple

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from path_bootstrap import get_input_dir, get_output_dir  # noqa: E402

# CSV column indexes (0-based)
DESTINATION_IDX = 2
DIRECTION_IDX = 6
START_TIME_IDX = 7
DURATION_MINUTES_IDX = 11

TOLL_FREE_NPA = {"800", "888", "877", "866", "855", "833"}

# Common datetime formats seen in telecom exports.
DATETIME_FORMATS = [
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y %I:%M %p",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f%z",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Summarize monthly voice usage from CSV files into one XLSX."
    )
    parser.add_argument(
        "--input-dir",
        default=str(get_input_dir(__file__)),
        help="Directory containing only source CSV files (default: z-input/user-export)",
    )
    parser.add_argument(
        "--output-file",
        default=str(get_output_dir(__file__) / "voice_usage_2026_summary.xlsx"),
        help="Output XLSX path (default: z-output/user-export/voice_usage_2026_summary.xlsx)",
    )
    return parser.parse_args()


def normalize_destination(raw_destination: str) -> str:
    """Normalize phone destination for stable grouping and toll-free detection.

    If at least one digit is present, return digits-only value. Otherwise return
    stripped original text.
    """
    stripped = (raw_destination or "").strip()
    digits = "".join(ch for ch in stripped if ch.isdigit())
    return digits if digits else stripped


def is_toll_free(destination: str) -> bool:
    """Return True if destination appears to be a US toll-free number."""
    digits = "".join(ch for ch in destination if ch.isdigit())
    if len(digits) >= 11 and digits.startswith("1") and digits[1:4] in TOLL_FREE_NPA:
        return True
    if len(digits) >= 10 and digits[0:3] in TOLL_FREE_NPA:
        return True
    return False


def parse_month(start_time_text: str) -> Optional[str]:
    """Parse Start Time and return month key as YYYY-MM."""
    value = (start_time_text or "").strip()
    if not value:
        return None

    # Fast path for ISO-ish values that datetime can often parse directly.
    iso_candidate = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt.strftime("%Y-%m")
    except ValueError:
        pass

    for fmt in DATETIME_FORMATS:
        try:
            dt = datetime.strptime(value, fmt)
            return dt.strftime("%Y-%m")
        except ValueError:
            continue

    return None


def parse_duration_minutes(duration_text: str) -> Optional[float]:
    value = (duration_text or "").strip()
    if not value:
        return None

    # Remove thousands separators if present.
    cleaned = value.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def month_sort_key(month: str) -> Tuple[int, int]:
    year_str, month_str = month.split("-", 1)
    return int(year_str), int(month_str)


def ingest_csv(
    csv_path: Path,
    outbound: DefaultDict[str, DefaultDict[str, float]],
    tfn: DefaultDict[str, DefaultDict[str, float]],
    did: DefaultDict[str, DefaultDict[str, float]],
    months_seen: Set[str],
) -> Dict[str, int]:
    stats = {
        "rows_total": 0,
        "rows_used": 0,
        "rows_short": 0,
        "rows_bad_duration": 0,
        "rows_bad_month": 0,
        "rows_no_destination": 0,
    }

    with csv_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
        reader = csv.reader(f)
        for row in reader:
            stats["rows_total"] += 1

            if len(row) <= DURATION_MINUTES_IDX:
                stats["rows_short"] += 1
                continue

            destination_raw = row[DESTINATION_IDX]
            direction = (row[DIRECTION_IDX] or "").strip().upper()
            start_time = row[START_TIME_IDX]
            duration_text = row[DURATION_MINUTES_IDX]

            destination = normalize_destination(destination_raw)
            if not destination:
                stats["rows_no_destination"] += 1
                continue

            duration = parse_duration_minutes(duration_text)
            if duration is None:
                stats["rows_bad_duration"] += 1
                continue

            month = parse_month(start_time)
            if month is None:
                stats["rows_bad_month"] += 1
                continue

            if direction == "OUTBOUND":
                outbound[destination][month] += duration
                months_seen.add(month)
                stats["rows_used"] += 1
            elif direction == "INBOUND":
                if is_toll_free(destination):
                    tfn[destination][month] += duration
                else:
                    did[destination][month] += duration
                months_seen.add(month)
                stats["rows_used"] += 1

    return stats


def write_sheet(
    wb: Workbook,
    sheet_name: str,
    data: DefaultDict[str, DefaultDict[str, float]],
    months: Iterable[str],
) -> None:
    ws = wb.create_sheet(title=sheet_name)

    month_cols = list(months)
    header = ["Destination", *month_cols]
    ws.append(header)

    header_font = Font(bold=True)
    for col_idx, _ in enumerate(header, start=1):
        ws.cell(row=1, column=col_idx).font = header_font

    for destination in sorted(data.keys()):
        row_values: List[object] = [destination]
        month_map = data[destination]
        for month in month_cols:
            value = month_map.get(month, 0.0)
            row_values.append(round(value, 2) if value else 0)
        ws.append(row_values)

    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions

    ws.column_dimensions[get_column_letter(1)].width = 24
    for col_idx in range(2, len(header) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = 13


def write_workbook(
    output_file: Path,
    outbound: DefaultDict[str, DefaultDict[str, float]],
    tfn: DefaultDict[str, DefaultDict[str, float]],
    did: DefaultDict[str, DefaultDict[str, float]],
    months_seen: Set[str],
) -> None:
    months_sorted = sorted(months_seen, key=month_sort_key)

    wb = Workbook()
    default_ws = wb.active
    wb.remove(default_ws)

    write_sheet(wb, "OUTBOUND", outbound, months_sorted)
    write_sheet(wb, "TFN", tfn, months_sorted)
    write_sheet(wb, "DID", did, months_sorted)

    output_file.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_file)


def main() -> int:
    args = parse_args()

    input_dir = Path(args.input_dir)
    output_file = Path(args.output_file)

    if not input_dir.exists() or not input_dir.is_dir():
        print(f"Input directory not found or not a directory: {input_dir}")
        return 1

    csv_files = sorted(input_dir.glob("*.csv"))
    if not csv_files:
        print(f"No CSV files found in: {input_dir}")
        return 1

    print(f"Found {len(csv_files)} CSV files in {input_dir}")

    outbound: DefaultDict[str, DefaultDict[str, float]] = defaultdict(lambda: defaultdict(float))
    tfn: DefaultDict[str, DefaultDict[str, float]] = defaultdict(lambda: defaultdict(float))
    did: DefaultDict[str, DefaultDict[str, float]] = defaultdict(lambda: defaultdict(float))
    months_seen: Set[str] = set()

    grand_totals = {
        "rows_total": 0,
        "rows_used": 0,
        "rows_short": 0,
        "rows_bad_duration": 0,
        "rows_bad_month": 0,
        "rows_no_destination": 0,
    }

    for idx, csv_file in enumerate(csv_files, start=1):
        print(f"[{idx}/{len(csv_files)}] Processing {csv_file.name}...")
        file_stats = ingest_csv(csv_file, outbound, tfn, did, months_seen)
        for key in grand_totals:
            grand_totals[key] += file_stats[key]

    write_workbook(output_file, outbound, tfn, did, months_seen)

    print("Done.")
    print(f"Output file: {output_file}")
    print(f"Months included: {', '.join(sorted(months_seen, key=month_sort_key))}")
    print(
        "Rows: "
        f"total={grand_totals['rows_total']}, "
        f"used={grand_totals['rows_used']}, "
        f"short={grand_totals['rows_short']}, "
        f"bad_duration={grand_totals['rows_bad_duration']}, "
        f"bad_month={grand_totals['rows_bad_month']}, "
        f"no_destination={grand_totals['rows_no_destination']}"
    )
    print(
        "Destinations: "
        f"OUTBOUND={len(outbound)}, TFN={len(tfn)}, DID={len(did)}"
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
