#!/usr/bin/env python3
"""Export still-open Genesys Cloud voice interactions to XLSX.

Only the voice channel is exported; email, messaging, and other media
types are excluded.

Usage:
    python export_open_interactions.py <start_date> <end_date>

Where:
    start_date is yyyy-mm-dd in Eastern time and marks the oldest date
    to examine.
    end_date is yyyy-mm-dd in Eastern time and marks the newest date
    to examine.

Output columns:
- datetime: interaction start datetime (Eastern)
- agentname: internal agent/user currently holding the open interaction
- connid: conversation ID
"""

from __future__ import annotations

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, time as dt_time
import json
import random
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config


PAGE_SIZE = 100
MAX_RETRIES = 5
BASE_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0
REQUEST_THROTTLE_SECONDS = 0.10
MINIMUM_CALL_AGE_MINUTES = 60
CONVERSATION_WORKERS = 8
USER_LOOKUP_WORKERS = 5
TRANSIENT_HTTP_STATUSES = (429, 500, 502, 503, 504)
HEADERS = ["datetime", "agentname", "connid"]
EASTERN = ZoneInfo("America/New_York")
# Bumped to 2 when the voice-only filter was added so stale checkpoints
# (which may contain email/messaging rows) are not resumed.
CHECKPOINT_VERSION = 2
CHECKPOINT_DIRNAME = "_open_interactions_recovery"
VOICE_MEDIA_TYPE = "voice"
# Server-side filter: only conversations that have a voice segment.
VOICE_SEGMENT_FILTERS = [
    {
        "type": "or",
        "predicates": [
            {
                "type": "dimension",
                "dimension": "mediaType",
                "operator": "matches",
                "value": VOICE_MEDIA_TYPE,
            }
        ],
    }
]
_thread_local = threading.local()


@dataclass(frozen=True)
class RecoveryPaths:
    recovery_dir: Path
    state_path: Path
    rows_csv_path: Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export open (not wrapped-up) interactions that started between "
            "the oldest date (Eastern) and now minus 60 minutes."
        )
    )
    parser.add_argument(
        "start_date",
        type=str,
        help="Start date to examine in yyyy-mm-dd format (Eastern time).",
    )
    parser.add_argument(
        "end_date",
        type=str,
        help="End date to examine in yyyy-mm-dd format (Eastern time).",
    )
    return parser.parse_args()


def parse_cli_date(text: str, label: str) -> date:
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        print(f"Error: {label} must be yyyy-mm-dd.")
        sys.exit(1)


def iso_interval(start_dt: datetime, end_dt: datetime) -> str:
    return (
        f"{start_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
        f"/{end_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
    )


def backoff_seconds(attempt: int) -> float:
    backoff = min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)
    jitter = random.uniform(0.0, backoff * 0.30)
    return backoff + jitter


def retry_after_seconds(exc: ApiException) -> Optional[float]:
    headers = getattr(exc, "headers", None)
    if not headers:
        return None

    value = headers.get("Retry-After") or headers.get("retry-after")
    if not value:
        return None

    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def api_call_with_retry(func, *args, **kwargs):
    for attempt in range(MAX_RETRIES + 1):
        try:
            time.sleep(REQUEST_THROTTLE_SECONDS)
            return func(*args, **kwargs)
        except ApiException as exc:
            if exc.status in TRANSIENT_HTTP_STATUSES and attempt < MAX_RETRIES:
                delay = retry_after_seconds(exc)
                if delay is None:
                    delay = backoff_seconds(attempt)
                print(f"  API busy (HTTP {exc.status}); retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            raise


def authenticate():
    cfg = load_genesys_config(echo_environment=False)
    PureCloudPlatformClientV2.configuration.host = cfg.api_host

    try:
        api_client = (
            PureCloudPlatformClientV2.api_client.ApiClient()
            .get_client_credentials_token(cfg.client_id, cfg.client_secret)
        )
    except ApiException as exc:
        print(f"Authentication failed: {exc}")
        sys.exit(1)

    print(f"Authentication successful (host: {cfg.api_host})")
    return api_client


def fetch_all_conversations_for_interval(analytics_api, interval: str) -> List:
    all_conversations: List = []
    page_number = 1

    while True:
        query = {
            "interval": interval,
            "order": "asc",
            "orderBy": "conversationStart",
            "segmentFilters": VOICE_SEGMENT_FILTERS,
            "paging": {
                "pageSize": PAGE_SIZE,
                "pageNumber": page_number,
            },
        }

        response = api_call_with_retry(
            analytics_api.post_analytics_conversations_details_query,
            query,
        )

        batch = getattr(response, "conversations", []) or []
        all_conversations.extend(batch)
        print(
            f"  Page {page_number}: {len(batch)} conversations "
            f"(total so far: {len(all_conversations)})"
        )

        if len(batch) < PAGE_SIZE:
            break

        page_number += 1

    return all_conversations


def iter_daily_windows(start_dt: datetime, end_dt: datetime) -> Iterable[Tuple[datetime, datetime]]:
    cursor = start_dt
    while cursor < end_dt:
        next_edge = min(cursor + timedelta(days=1), end_dt)
        yield cursor, next_edge
        cursor = next_edge


def has_open_segment(participant) -> bool:
    for session in getattr(participant, "sessions", []) or []:
        if getattr(session, "disconnect_time", None) is None:
            return True
        for segment in getattr(session, "segments", []) or []:
            if getattr(segment, "segment_end", None) is None:
                return True
    return False


def pick_active_internal_participant(participants) -> Optional[object]:
    # Prefer explicit agent participants, then internal user participants.
    for purpose in ("agent", "user"):
        for participant in participants:
            if getattr(participant, "purpose", "") != purpose:
                continue
            if not getattr(participant, "user_id", None):
                continue
            if getattr(participant, "end_time", None) is None or has_open_segment(participant):
                return participant

    # Fallback to any internal participant with a user_id.
    for participant in participants:
        if getattr(participant, "purpose", "") not in ("agent", "user"):
            continue
        if getattr(participant, "user_id", None):
            return participant

    return None


def get_thread_users_api(api_client):
    if not hasattr(_thread_local, "users_api"):
        _thread_local.users_api = PureCloudPlatformClientV2.UsersApi(api_client)
    return _thread_local.users_api


def fetch_user_name(api_client, user_id: str) -> str:
    users_api = get_thread_users_api(api_client)
    try:
        user = api_call_with_retry(users_api.get_user, user_id)
        display_name = (
            getattr(user, "name", None)
            or getattr(user, "email", None)
            or user_id
        )
    except ApiException:
        display_name = user_id

    return str(display_name)



def start_time_to_text(start_time: Optional[datetime]) -> str:
    if not start_time:
        return ""
    if start_time.tzinfo is None:
        start_time = start_time.replace(tzinfo=timezone.utc)
    eastern_dt = start_time.astimezone(EASTERN)
    return eastern_dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def is_voice_conversation(participants) -> bool:
    for participant in participants:
        for session in getattr(participant, "sessions", []) or []:
            if str(getattr(session, "media_type", "") or "").lower() == VOICE_MEDIA_TYPE:
                return True
    return False


def build_candidate_row(conv) -> Optional[Dict[str, str]]:
    if getattr(conv, "conversation_end", None) is not None:
        return None

    participants = getattr(conv, "participants", []) or []
    # Safety net in addition to the server-side filter: voice only.
    if not is_voice_conversation(participants):
        return None

    active_participant = pick_active_internal_participant(participants)
    if active_participant is None:
        return None

    user_id = str(getattr(active_participant, "user_id", "") or "")
    if not user_id:
        return None

    return {
        "datetime": start_time_to_text(getattr(conv, "conversation_start", None)),
        "agentname": str(getattr(active_participant, "name", "") or ""),
        "connid": str(getattr(conv, "conversation_id", "")),
        "_user_id": user_id,
    }


def build_rows_parallel(conversations: List, api_client) -> List[List[str]]:
    candidate_rows: List[Dict[str, str]] = []

    with ThreadPoolExecutor(max_workers=CONVERSATION_WORKERS) as executor:
        futures = [executor.submit(build_candidate_row, conv) for conv in conversations]
        for future in as_completed(futures):
            row = future.result()
            if row is not None:
                candidate_rows.append(row)

    unresolved_user_ids = sorted(
        {
            row["_user_id"]
            for row in candidate_rows
            if not row.get("agentname")
        }
    )

    user_name_cache: Dict[str, str] = {}
    if unresolved_user_ids:
        print(f"Resolving {len(unresolved_user_ids)} agent names in parallel...")
        with ThreadPoolExecutor(max_workers=USER_LOOKUP_WORKERS) as executor:
            future_map = {
                executor.submit(fetch_user_name, api_client, user_id): user_id
                for user_id in unresolved_user_ids
            }
            for future in as_completed(future_map):
                user_id = future_map[future]
                try:
                    user_name_cache[user_id] = future.result()
                except Exception:
                    user_name_cache[user_id] = user_id

    rows: List[List[str]] = []
    for row in candidate_rows:
        if not row.get("agentname"):
            row["agentname"] = user_name_cache.get(row["_user_id"], row["_user_id"])
        rows.append([row["datetime"], row["agentname"], row["connid"]])

    rows.sort(key=lambda item: item[0])
    return rows


def write_xlsx_from_csv(rows_csv_path: Path, output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet(title="Open Interactions")

    header_font = Font(bold=True)
    header_row = []
    for header in HEADERS:
        cell = WriteOnlyCell(sheet, value=header)
        cell.font = header_font
        header_row.append(cell)
    sheet.append(header_row)

    with rows_csv_path.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        for row in reader:
            if not row:
                continue
            sheet.append(row)

    workbook.save(output_path)


def recovery_paths_for_date_range(start_date: date, end_date: date) -> RecoveryPaths:
    recovery_dir = ROOT_DIR / "output" / "interaction-export" / CHECKPOINT_DIRNAME
    key = f"{start_date.strftime('%Y%m%d')}_{end_date.strftime('%Y%m%d')}"
    state_path = recovery_dir / f"open_interactions_{key}.json"
    rows_csv_path = recovery_dir / f"open_interactions_{key}.rows.csv"
    return RecoveryPaths(
        recovery_dir=recovery_dir,
        state_path=state_path,
        rows_csv_path=rows_csv_path,
    )


def init_rows_csv(rows_csv_path: Path) -> None:
    rows_csv_path.parent.mkdir(parents=True, exist_ok=True)
    with rows_csv_path.open("w", newline="", encoding="utf-8"):
        pass


def append_rows_csv(rows_csv_path: Path, rows: List[List[str]]) -> None:
    if not rows:
        return

    with rows_csv_path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerows(rows)


def isoformat_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_checkpoint_dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def save_checkpoint(
    state_path: Path,
    *,
    start_date: date,
    end_date: date,
    start_dt: datetime,
    end_dt: datetime,
    next_day_start_dt: datetime,
    rows_csv_path: Path,
    rows_written: int,
    days_completed: int,
    status: str,
    output_xlsx_path: Optional[Path] = None,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": CHECKPOINT_VERSION,
        "status": status,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "start_utc": isoformat_utc(start_dt),
        "end_utc": isoformat_utc(end_dt),
        "next_day_start_utc": isoformat_utc(next_day_start_dt),
        "rows_csv_path": str(rows_csv_path),
        "rows_written": rows_written,
        "days_completed": days_completed,
        "updated_at_utc": isoformat_utc(datetime.now(timezone.utc)),
    }
    if output_xlsx_path is not None:
        payload["output_xlsx_path"] = str(output_xlsx_path)

    temp_path = state_path.with_suffix(".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    temp_path.replace(state_path)


def load_checkpoint(
    state_path: Path,
    expected_start_date: date,
    expected_end_date: date,
) -> Optional[dict]:
    if not state_path.exists():
        return None

    try:
        with state_path.open("r", encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Ignoring invalid checkpoint at {state_path}: {exc}")
        return None

    if state.get("version") != CHECKPOINT_VERSION:
        print("Ignoring checkpoint with unsupported version.")
        return None

    if state.get("status") != "in_progress":
        return None

    if state.get("start_date") != expected_start_date.isoformat():
        print("Ignoring checkpoint: start_date does not match this run.")
        return None

    if state.get("end_date") != expected_end_date.isoformat():
        print("Ignoring checkpoint: end_date does not match this run.")
        return None

    rows_csv_path = Path(str(state.get("rows_csv_path", "")))
    if not rows_csv_path.exists():
        print("Ignoring checkpoint: staged rows CSV is missing.")
        return None

    return state


def cleanup_recovery_files(paths: RecoveryPaths) -> None:
    for path in (paths.state_path, paths.rows_csv_path):
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass

    try:
        if paths.recovery_dir.exists() and not any(paths.recovery_dir.iterdir()):
            paths.recovery_dir.rmdir()
    except OSError:
        pass


def process_single_day(
    analytics_api,
    api_client,
    *,
    day_start: datetime,
    day_end: datetime,
    rows_csv_path: Path,
) -> Tuple[int, int]:
    interval = iso_interval(day_start, day_end)
    page_number = 1
    day_conversation_count = 0
    day_open_count = 0

    while True:
        query = {
            "interval": interval,
            "order": "asc",
            "orderBy": "conversationStart",
            "segmentFilters": VOICE_SEGMENT_FILTERS,
            "paging": {
                "pageSize": PAGE_SIZE,
                "pageNumber": page_number,
            },
        }

        response = api_call_with_retry(
            analytics_api.post_analytics_conversations_details_query,
            query,
        )

        batch = getattr(response, "conversations", []) or []
        day_conversation_count += len(batch)

        rows = build_rows_parallel(batch, api_client)
        append_rows_csv(rows_csv_path, rows)
        day_open_count += len(rows)

        print(
            f"  Page {page_number}: {len(batch)} conversations, "
            f"{len(rows)} open interactions"
        )

        if len(batch) < PAGE_SIZE:
            break

        page_number += 1

    return day_conversation_count, day_open_count


def default_output_path() -> Path:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return ROOT_DIR / "output" / "interaction-export" / f"open_interactions_{timestamp}.xlsx"


def build_search_window(start_date: date, end_date: date) -> Tuple[datetime, datetime]:
    if end_date < start_date:
        print("Error: end_date must be on or after start_date.")
        sys.exit(1)

    now_utc = datetime.now(timezone.utc)
    safe_now_end_dt = now_utc - timedelta(minutes=MINIMUM_CALL_AGE_MINUTES)

    start_eastern = datetime.combine(start_date, dt_time.min, tzinfo=EASTERN)
    end_eastern_exclusive = datetime.combine(
        end_date + timedelta(days=1),
        dt_time.min,
        tzinfo=EASTERN,
    )

    start_dt = start_eastern.astimezone(timezone.utc)
    requested_end_dt = end_eastern_exclusive.astimezone(timezone.utc)
    end_dt = min(requested_end_dt, safe_now_end_dt)

    if start_dt >= end_dt:
        print(
            "Error: start_date/end_date resolve to a window with no data "
            f"before the fixed {MINIMUM_CALL_AGE_MINUTES}-minute minimum age cutoff."
        )
        sys.exit(1)

    return start_dt, end_dt


def main() -> None:
    args = parse_args()
    start_date = parse_cli_date(args.start_date, "start_date")
    end_date = parse_cli_date(args.end_date, "end_date")
    paths = recovery_paths_for_date_range(start_date, end_date)

    checkpoint = load_checkpoint(paths.state_path, start_date, end_date)
    if checkpoint:
        start_dt = parse_checkpoint_dt(checkpoint["start_utc"])
        end_dt = parse_checkpoint_dt(checkpoint["end_utc"])
        cursor = parse_checkpoint_dt(checkpoint["next_day_start_utc"])
        rows_written = int(checkpoint.get("rows_written", 0) or 0)
        days_completed = int(checkpoint.get("days_completed", 0) or 0)
        print(
            f"Resuming recovery checkpoint: {paths.state_path} "
            f"(rows staged: {rows_written}, days completed: {days_completed})"
        )
    else:
        start_dt, end_dt = build_search_window(start_date, end_date)
        cursor = start_dt
        rows_written = 0
        days_completed = 0
        init_rows_csv(paths.rows_csv_path)
        save_checkpoint(
            paths.state_path,
            start_date=start_date,
            end_date=end_date,
            start_dt=start_dt,
            end_dt=end_dt,
            next_day_start_dt=cursor,
            rows_csv_path=paths.rows_csv_path,
            rows_written=rows_written,
            days_completed=days_completed,
            status="in_progress",
        )
        print(f"Created recovery checkpoint: {paths.state_path}")

    print(
        "Searching for open interactions with start times between "
        f"{start_dt.isoformat()} and {end_dt.isoformat()} "
        f"(minimum age fixed at {MINIMUM_CALL_AGE_MINUTES} minutes)"
    )

    api_client = authenticate()
    analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)

    day_windows = list(iter_daily_windows(start_dt, end_dt))
    start_index = 0
    for index, (day_start, _) in enumerate(day_windows):
        if day_start == cursor:
            start_index = index
            break
    else:
        if cursor >= end_dt:
            start_index = len(day_windows)
        else:
            print("Checkpoint cursor does not align with expected day windows; starting over.")
            cursor = start_dt
            start_index = 0
            rows_written = 0
            days_completed = 0
            init_rows_csv(paths.rows_csv_path)
            save_checkpoint(
                paths.state_path,
                start_date=start_date,
                end_date=end_date,
                start_dt=start_dt,
                end_dt=end_dt,
                next_day_start_dt=cursor,
                rows_csv_path=paths.rows_csv_path,
                rows_written=rows_written,
                days_completed=days_completed,
                status="in_progress",
            )

    total_conversations = 0
    print("Fetching conversations from Analytics and staging one day at a time...")
    for index in range(start_index, len(day_windows)):
        day_start, day_end = day_windows[index]
        print(
            f"Day window {index + 1}/{len(day_windows)}: "
            f"{day_start.isoformat()} -> {day_end.isoformat()}"
        )
        day_conversations, day_open = process_single_day(
            analytics_api,
            api_client,
            day_start=day_start,
            day_end=day_end,
            rows_csv_path=paths.rows_csv_path,
        )
        total_conversations += day_conversations
        rows_written += day_open
        days_completed += 1

        save_checkpoint(
            paths.state_path,
            start_date=start_date,
            end_date=end_date,
            start_dt=start_dt,
            end_dt=end_dt,
            next_day_start_dt=day_end,
            rows_csv_path=paths.rows_csv_path,
            rows_written=rows_written,
            days_completed=days_completed,
            status="in_progress",
        )
        print(
            f"  Window {index + 1} complete: {day_conversations} conversations, "
            f"{day_open} open interactions (staged total: {rows_written})"
        )

    print(f"Fetched {total_conversations} conversations in range")
    print(f"Open interactions found: {rows_written}")

    output_path = default_output_path()
    print("Building XLSX from staged rows...")
    write_xlsx_from_csv(paths.rows_csv_path, output_path)
    save_checkpoint(
        paths.state_path,
        start_date=start_date,
        end_date=end_date,
        start_dt=start_dt,
        end_dt=end_dt,
        next_day_start_dt=end_dt,
        rows_csv_path=paths.rows_csv_path,
        rows_written=rows_written,
        days_completed=days_completed,
        status="completed",
        output_xlsx_path=output_path,
    )
    print(f"Wrote XLSX: {output_path}")
    cleanup_recovery_files(paths)
    print("Recovery checkpoint cleared.")


if __name__ == "__main__":
    main()
