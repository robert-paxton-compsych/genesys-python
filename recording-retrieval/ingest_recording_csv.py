#!/usr/bin/env python3
"""Load z-input/recording-retrieval/*.csv (one row per call recording) into a SQLite database.

Usage:
    python recording-retrieval/ingest_recording_csv.py
    python recording-retrieval/ingest_recording_csv.py --rebuild
    python recording-retrieval/ingest_recording_csv.py --csv-dir path --db path

Files already loaded are skipped unless --rebuild is given.
"""

import argparse
import csv
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from path_bootstrap import get_input_dir, get_output_dir

DEFAULT_CSV_DIR = get_input_dir(__file__)
DEFAULT_DB = get_output_dir(__file__) / "recordings.db"
BATCH_SIZE = 50_000

# CSV header -> DB column
COLUMN_MAP = {
    "StartTime": "start_time",
    "Duration": "duration_sec",
    "AgentFirstName": "agent_first_name",
    "AgentLastName": "agent_last_name",
    "Agent ID": "agent_id",
    "ANI": "ani",
    "DNIS": "dnis",
    "Extension": "extension",
    "Direction": "direction",
    "RecordingPath": "recording_path",
    "RecordingFilename": "recording_filename",
    "PlatformID": "platform_id",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    id                 INTEGER PRIMARY KEY,
    start_time         TEXT,
    start_utc          TEXT,
    duration_sec       INTEGER,
    agent_first_name   TEXT COLLATE NOCASE,
    agent_last_name    TEXT COLLATE NOCASE,
    agent_id           TEXT COLLATE NOCASE,
    ani                TEXT,
    dnis               TEXT,
    extension          TEXT,
    direction          TEXT COLLATE NOCASE,
    recording_path     TEXT,
    recording_filename TEXT,
    platform_id        TEXT,
    source_file        TEXT
);
CREATE TABLE IF NOT EXISTS loaded_files (
    source_file TEXT PRIMARY KEY,
    row_count   INTEGER,
    loaded_at   TEXT
);
"""

INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_rec_start_utc ON recordings(start_utc)",
    "CREATE INDEX IF NOT EXISTS ix_rec_agent_id_start ON recordings(agent_id, start_utc)",
    "CREATE INDEX IF NOT EXISTS ix_rec_agent_name ON recordings(agent_last_name, agent_first_name)",
    "CREATE INDEX IF NOT EXISTS ix_rec_ani_start ON recordings(ani, start_utc)",
    "CREATE INDEX IF NOT EXISTS ix_rec_dnis_start ON recordings(dnis, start_utc)",
    "CREATE INDEX IF NOT EXISTS ix_rec_path ON recordings(recording_path)",
]

DB_COLUMNS = list(COLUMN_MAP.values()) + ["start_utc", "source_file"]
INSERT_SQL = (
    f"INSERT INTO recordings ({', '.join(DB_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in DB_COLUMNS)})"
)


def to_utc(value: str) -> str | None:
    """Convert e.g. 2020-11-30T18:55:00.000-0500 to sortable UTC ISO text."""
    try:
        dt = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
    except (ValueError, TypeError):
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def to_int(value: str) -> int | None:
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def iter_rows(csv_path: Path):
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = set(COLUMN_MAP) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{csv_path.name}: missing columns {sorted(missing)}")
        for row in reader:
            values = [(row.get(src) or "").strip() or None for src in COLUMN_MAP]
            values[1] = to_int(values[1])  # duration_sec
            yield (*values, to_utc(values[0]), csv_path.name)


def load_file(conn: sqlite3.Connection, csv_path: Path) -> int:
    count = 0
    batch = []
    for row in iter_rows(csv_path):
        batch.append(row)
        if len(batch) >= BATCH_SIZE:
            conn.executemany(INSERT_SQL, batch)
            count += len(batch)
            batch.clear()
    if batch:
        conn.executemany(INSERT_SQL, batch)
        count += len(batch)
    conn.execute(
        "INSERT INTO loaded_files (source_file, row_count, loaded_at) VALUES (?, ?, ?)",
        (csv_path.name, count, datetime.now(timezone.utc).isoformat(timespec="seconds")),
    )
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--csv-dir", type=Path, default=DEFAULT_CSV_DIR)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--rebuild", action="store_true", help="Delete the existing database first")
    args = parser.parse_args()

    csv_files = sorted(args.csv_dir.glob("*.csv"))
    if not csv_files:
        print(f"No CSV files found in {args.csv_dir}")
        return 1

    args.db.parent.mkdir(parents=True, exist_ok=True)
    if args.rebuild and args.db.exists():
        args.db.unlink()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=OFF")
    conn.executescript(SCHEMA)

    already = {r[0] for r in conn.execute("SELECT source_file FROM loaded_files")}
    total = 0
    for csv_path in csv_files:
        if csv_path.name in already:
            print(f"skip  {csv_path.name} (already loaded)")
            continue
        try:
            with conn:  # one transaction per file
                n = load_file(conn, csv_path)
        except (ValueError, csv.Error, UnicodeDecodeError) as exc:
            print(f"ERROR {csv_path.name}: {exc}", file=sys.stderr)
            continue
        total += n
        print(f"load  {csv_path.name}: {n:,} rows")

    print("Building indexes...")
    with conn:
        for sql in INDEXES:
            conn.execute(sql)
    conn.execute("ANALYZE")

    grand = conn.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
    conn.close()
    print(f"Done. Inserted {total:,} rows this run; {grand:,} rows total in {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
