#!/usr/bin/env python3
"""Export weekly maximum logged-in agent counts from Genesys Analytics status data."""

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import sys
import time

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import requests
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config


ANALYTICS_PAGE_SIZE = 100
WINDOW_DAYS = 7
USER_BATCH_SIZE = 100
MAX_RETRIES = 5
BASE_BACKOFF_SECS = 2.0
MAX_BACKOFF_SECS = 60.0


def parse_iso8601_utc(value: str) -> datetime:
    """Parse ISO 8601 input and normalize to a timezone-aware UTC datetime."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"

    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "start_date must be a valid ISO 8601 datetime/date"
        ) from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_interval(start_dt: datetime, end_dt: datetime) -> str:
    return (
        f"{start_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}/"
        f"{end_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
    )


def authenticate():
    config = load_genesys_config()
    PureCloudPlatformClientV2.configuration.host = config.api_host

    try:
        api_client = (
            PureCloudPlatformClientV2.api_client.ApiClient()
            .get_client_credentials_token(config.client_id, config.client_secret)
        )
    except ApiException as exc:
        print(f"Authentication failed: {exc}")
        sys.exit(1)

    token = api_client.access_token
    print(f"Authentication successful (host: {config.api_host})")
    return config, token


def backoff_seconds(attempt: int) -> float:
    backoff = min(BASE_BACKOFF_SECS * (2 ** attempt), MAX_BACKOFF_SECS)
    jitter = random.uniform(0.0, backoff * 0.3)
    return backoff + jitter


def query_users_aggregates(http_session, api_host, token, body):
    """POST one analytics users/aggregates query with retry for transient failures."""
    url = f"{api_host}/api/v2/analytics/users/aggregates/query"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }

    for attempt in range(MAX_RETRIES + 1):
        try:
            response = http_session.post(url, json=body, headers=headers, timeout=90)
        except requests.exceptions.ConnectionError as exc:
            if attempt < MAX_RETRIES:
                delay = backoff_seconds(attempt)
                print(
                    f"Connection error; retrying in {delay:.1f}s "
                    f"({exc.__class__.__name__})"
                )
                time.sleep(delay)
                continue
            raise RuntimeError(f"Connection failed after retries: {exc}") from exc

        if response.status_code in (429, 502, 503, 504) and attempt < MAX_RETRIES:
            delay = backoff_seconds(attempt)
            print(f"HTTP {response.status_code}; retrying in {delay:.1f}s...")
            time.sleep(delay)
            continue

        return response

    raise RuntimeError("Unexpected retry loop exit")


def metric_has_activity(metric_obj: dict) -> bool:
    """Return True if a metric object indicates activity in this interval."""
    stats = metric_obj.get("stats") or {}
    for key in ("sum", "count", "max", "min"):
        value = stats.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return True

    for key in ("value", "count"):
        value = metric_obj.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return True

    return False


def fetch_all_user_ids(api_client):
    """Retrieve all user IDs via paginated /users calls."""
    users_api = PureCloudPlatformClientV2.UsersApi(api_client)

    all_ids = []
    page_number = 1
    while True:
        page = users_api.get_users(page_size=ANALYTICS_PAGE_SIZE, page_number=page_number)
        entities = page.entities or []
        if not entities:
            break

        for user in entities:
            if getattr(user, "id", None):
                all_ids.append(user.id)

        if len(entities) < ANALYTICS_PAGE_SIZE:
            break
        page_number += 1

    return all_ids


def chunked(seq, size):
    for idx in range(0, len(seq), size):
        yield seq[idx : idx + size]


def fetch_status_activity_by_interval(api_host, token, user_ids, start_dt: datetime, end_dt: datetime):
    """
    Returns:
            - interval_users: {interval_start_iso: set(user_id)}
            - interval_status_users: {interval_start_iso: {status: set(user_id)}}
      - statuses_seen: set(status)
    """
    http_session = requests.Session()
    interval_users = defaultdict(set)
    interval_status_users = defaultdict(lambda: defaultdict(set))
    statuses_seen = set()

    window_start = start_dt
    while window_start < end_dt:
        window_end = min(window_start + timedelta(days=WINDOW_DAYS), end_dt)
        print(
            "Querying interval window "
            f"{window_start.isoformat()} to {window_end.isoformat()}"
        )

        for batch_number, user_batch in enumerate(chunked(user_ids, USER_BATCH_SIZE), start=1):
            if batch_number % 10 == 0:
                print(f"  User batch {batch_number}...")

            predicates = [
                {
                    "type": "dimension",
                    "dimension": "userId",
                    "operator": "matches",
                    "value": user_id,
                }
                for user_id in user_batch
            ]

            body = {
                "interval": iso_interval(window_start, window_end),
                "granularity": "PT15M",
                "groupBy": ["userId"],
                "metrics": ["tSystemPresence"],
                "filter": {
                    "type": "or",
                    "predicates": predicates,
                },
            }

            response = query_users_aggregates(http_session, api_host, token, body)

            if response.status_code != 200:
                snippet = response.text[:400].replace("\n", " ")
                raise RuntimeError(
                    "Users aggregates query failed "
                    f"(HTTP {response.status_code}) batch {batch_number}: {snippet}"
                )

            payload = response.json()
            results = payload.get("results") or []

            for user_block in results:
                group = user_block.get("group") or {}
                user_id = group.get("userId")
                if not user_id:
                    continue

                for data_point in user_block.get("data") or []:
                    interval_str = data_point.get("interval")
                    if not interval_str:
                        continue

                    active_statuses = set()
                    for metric in data_point.get("metrics") or []:
                        if metric.get("metric") != "tSystemPresence":
                            continue
                        if not metric_has_activity(metric):
                            continue
                        status = str(metric.get("qualifier") or "UNSPECIFIED").strip() or "UNSPECIFIED"
                        active_statuses.add(status)
                        statuses_seen.add(status)

                    if not active_statuses:
                        continue

                    interval_start_str = interval_str.split("/", 1)[0]
                    # Logged-in means any non-OFFLINE presence in the interval.
                    if any(status.upper() != "OFFLINE" for status in active_statuses):
                        interval_users[interval_start_str].add(user_id)

                    for status in active_statuses:
                        interval_status_users[interval_start_str][status].add(user_id)

        window_start = window_end

    return interval_users, interval_status_users, statuses_seen


def build_interval_series(start_dt: datetime, end_dt: datetime):
    """Build all 15-minute bucket start times from start (inclusive) to end (exclusive)."""
    minutes = start_dt.minute % 15
    aligned = start_dt.replace(second=0, microsecond=0) - timedelta(minutes=minutes)
    if aligned < start_dt:
        aligned += timedelta(minutes=15)

    buckets = []
    current = aligned
    while current < end_dt:
        buckets.append(current)
        current += timedelta(minutes=15)
    return buckets


def week_start(dt: datetime) -> datetime:
    day_start = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    return day_start - timedelta(days=day_start.weekday())


def autosize_columns(ws):
    for col_idx, column_cells in enumerate(ws.columns, start=1):
        max_len = 0
        for cell in column_cells:
            val = "" if cell.value is None else str(cell.value)
            if len(val) > max_len:
                max_len = len(val)
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 2, 80)


def write_report(
    output_file: Path,
    buckets,
    interval_users,
    interval_status_users,
    statuses,
    generated_at_utc: datetime,
):
    wb = Workbook()
    ws = wb.active
    ws.title = "Interval Counts"

    status_columns = sorted(statuses)
    headers = [
        "Interval Start (UTC)",
        "Interval End (UTC)",
        "Logged In Agent Count",
        *[f"Status: {s}" for s in status_columns],
    ]
    ws.append(headers)

    weekly = {}

    for bucket in buckets:
        start_iso = bucket.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_iso = (bucket + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        lookup_key = bucket.strftime("%Y-%m-%dT%H:%M:%S.000Z")

        logged_in_count = len(interval_users.get(lookup_key, set()))
        row = [start_iso, end_iso, logged_in_count]

        for status in status_columns:
            row.append(len(interval_status_users.get(lookup_key, {}).get(status, set())))

        ws.append(row)

        w_start = week_start(bucket)
        best = weekly.get(w_start)
        if best is None or logged_in_count > best["max_count"]:
            weekly[w_start] = {
                "max_count": logged_in_count,
                "interval_start": start_iso,
            }

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    autosize_columns(ws)

    ws_week = wb.create_sheet("Weekly Max")
    ws_week.append(
        [
            "Week Start (UTC)",
            "Week End (UTC)",
            "Max Logged In Agent Count",
            "Interval Start Of Max (UTC)",
            "Report Generated (UTC)",
        ]
    )

    for w_start in sorted(weekly.keys()):
        data = weekly[w_start]
        w_end = w_start + timedelta(days=6)
        ws_week.append(
            [
                w_start.strftime("%Y-%m-%d"),
                w_end.strftime("%Y-%m-%d"),
                data["max_count"],
                data["interval_start"],
                generated_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ]
        )

    ws_week.freeze_panes = "A2"
    ws_week.auto_filter.ref = ws_week.dimensions
    autosize_columns(ws_week)

    output_file.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_file)


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Query Genesys Analytics agent status data at 15-minute granularity and "
            "export weekly maximum logged-in counts."
        )
    )
    parser.add_argument(
        "start_date",
        type=parse_iso8601_utc,
        help=(
            "Required start date/time in ISO 8601 format "
            "(example: 2026-08-01T00:00:00Z or 2026-08-01)"
        ),
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output XLSX path.",
    )
    args = parser.parse_args()

    start_dt = args.start_date
    end_dt = datetime.now(timezone.utc)

    if start_dt >= end_dt:
        print("ERROR: start_date must be earlier than current UTC time.")
        sys.exit(1)

    config, token = authenticate()
    api_client = PureCloudPlatformClientV2.api_client.ApiClient()
    api_client.access_token = token
    api_client.host = config.api_host
    PureCloudPlatformClientV2.configuration.host = config.api_host

    print(f"Start date (UTC): {start_dt.isoformat()}")
    print(f"End date (UTC):   {end_dt.isoformat()}")

    print("Loading user IDs...")
    user_ids = fetch_all_user_ids(api_client)
    print(f"Users loaded: {len(user_ids)}")

    if not user_ids:
        print("ERROR: No users found.")
        sys.exit(1)

    try:
        interval_users, interval_status_users, statuses = fetch_status_activity_by_interval(
            config.api_host,
            token,
            user_ids,
            start_dt,
            end_dt,
        )
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        sys.exit(1)

    buckets = build_interval_series(start_dt, end_dt)

    script_root = Path(__file__).resolve().parent.parent
    output_dir = script_root / "output"
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    env_indicator = config.env.upper()
    default_name = f"weekly_agent_login_max_{env_indicator}_{timestamp}.xlsx"

    output_file = Path(args.output) if args.output else (output_dir / default_name)

    write_report(
        output_file=output_file,
        buckets=buckets,
        interval_users=interval_users,
        interval_status_users=interval_status_users,
        statuses=statuses,
        generated_at_utc=end_dt,
    )

    print(f"Report written: {output_file}")
    print(f"Intervals processed: {len(buckets)}")
    print(f"Distinct statuses observed: {len(statuses)}")


if __name__ == "__main__":
    main()
