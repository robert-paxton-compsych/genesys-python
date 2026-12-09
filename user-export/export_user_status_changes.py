#!/usr/bin/env python3
"""
Genesys Cloud User Status Change Export

Exports every presence and routing-status change for a single user on a single
day to a timestamped CSV.

Usage:
    python export_user_status_changes.py <yyyy-mm-dd> <user@example.com> [--timezone America/New_York]

Examples:
    python export_user_status_changes.py 2026-08-20 jane.doe@example.com
    python export_user_status_changes.py 2026-08-20 jane.doe@example.com --timezone UTC

Output:
    output/user-status-changes/status_changes_<user>_<date>.csv
"""

import argparse
import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path
import random
import sys
import time
from zoneinfo import ZoneInfo

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config


DEFAULT_TIMEZONE = "America/New_York"
OUTPUT_DIR = ROOT_DIR / "output" / "user-status-changes"
DETAILS_PAGE_SIZE = 100
MAX_RETRIES = 5
BASE_BACKOFF_SECS = 1.0
MAX_BACKOFF_SECS = 30.0


def parse_date(value: str) -> datetime:
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"date must be in yyyy-mm-dd format, got '{value}'"
        ) from exc


def parse_timezone(value: str) -> ZoneInfo:
    try:
        return ZoneInfo(value.strip())
    except Exception as exc:
        raise argparse.ArgumentTypeError(f"Unknown timezone '{value}'") from exc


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

    print(f"Authentication successful (host: {config.api_host})")
    return config, api_client


def find_user_by_email(users_api, email: str):
    criteria = PureCloudPlatformClientV2.UserSearchCriteria()
    criteria.type = "EXACT"
    criteria.fields = ["email"]
    criteria.values = [email]

    search_body = PureCloudPlatformClientV2.UserSearchRequest()
    search_body.query = [criteria]

    try:
        result = users_api.post_users_search(search_body)
    except ApiException as exc:
        print(f"ERROR: User search failed: {exc}")
        sys.exit(1)

    if not result.results:
        print(f"ERROR: No user found with email: {email}")
        sys.exit(1)

    return result.results[0]


def load_presence_labels(api_client) -> dict:
    """Map organization presence definition IDs to their en_US labels."""
    presence_api = PureCloudPlatformClientV2.PresenceApi(api_client)
    labels = {}

    # /presence/definitions is not paged; it returns the full org list in one call.
    try:
        listing = presence_api.get_presence_definitions(locale_code="en_US")
    except ApiException as exc:
        print(f"WARNING: Could not load presence definitions: {exc}")
        return labels

    for definition in listing.entities or []:
        language_labels = getattr(definition, "language_labels", None) or {}
        label = language_labels.get("en_US") or next(
            iter(language_labels.values()), None
        )
        if definition.id and label:
            labels[definition.id] = label

    return labels


def backoff_seconds(attempt: int) -> float:
    backoff = min(BASE_BACKOFF_SECS * (2 ** attempt), MAX_BACKOFF_SECS)
    return backoff + random.uniform(0.0, backoff * 0.3)


def post_user_details_query(http_session, api_host, token, body):
    url = f"{api_host}/api/v2/analytics/users/details/query"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }

    for attempt in range(MAX_RETRIES + 1):
        response = http_session.post(url, json=body, headers=headers, timeout=90)

        if response.status_code in (429, 502, 503, 504) and attempt < MAX_RETRIES:
            delay = backoff_seconds(attempt)
            print(f"HTTP {response.status_code}; retrying in {delay:.1f}s...")
            time.sleep(delay)
            continue

        if response.status_code != 200:
            snippet = response.text[:400].replace("\n", " ")
            raise RuntimeError(
                f"User details query failed (HTTP {response.status_code}): {snippet}"
            )

        return response.json()

    raise RuntimeError("Unexpected retry loop exit")


def fetch_user_details(api_host, token, user_id: str, start_utc: datetime, end_utc: datetime):
    """Return all userDetails blocks for the user over the interval."""
    http_session = requests.Session()
    interval = (
        f"{start_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z')}/"
        f"{end_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
    )

    blocks = []
    page_number = 1
    while True:
        body = {
            "interval": interval,
            "order": "asc",
            "userFilters": [
                {
                    "type": "or",
                    "predicates": [
                        {
                            "type": "dimension",
                            "dimension": "userId",
                            "operator": "matches",
                            "value": user_id,
                        }
                    ],
                }
            ],
            "paging": {"pageSize": DETAILS_PAGE_SIZE, "pageNumber": page_number},
        }

        payload = post_user_details_query(http_session, api_host, token, body)
        user_details = payload.get("userDetails") or []
        if not user_details:
            break

        blocks.extend(user_details)

        if len(user_details) < DETAILS_PAGE_SIZE:
            break
        page_number += 1

    return blocks


def parse_api_timestamp(value):
    """Parse a Genesys ISO 8601 timestamp into an aware UTC datetime, or None."""
    if not value:
        return None

    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"

    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def first_key(record: dict, *keys):
    for key in keys:
        if record.get(key) is not None:
            return record[key]
    return None


def build_rows(blocks, presence_labels, local_tz, start_utc, end_utc):
    """Flatten primaryPresence and routingStatus timelines into sorted CSV rows."""
    events = []

    for block in blocks:
        for record in block.get("primaryPresence") or []:
            events.append(("Presence", record))
        for record in block.get("routingStatus") or []:
            events.append(("Routing Status", record))

    rows = []
    for change_type, record in events:
        start_dt = parse_api_timestamp(first_key(record, "startTime", "start"))
        if start_dt is None or not (start_utc <= start_dt < end_utc):
            continue

        end_dt = parse_api_timestamp(first_key(record, "endTime", "end"))

        if change_type == "Presence":
            status = first_key(record, "systemPresence") or ""
            presence_id = first_key(record, "organizationPresenceId") or ""
            detail = presence_labels.get(presence_id, "")
        else:
            status = first_key(record, "routingStatus") or ""
            presence_id = ""
            detail = ""

        duration = ""
        if end_dt is not None:
            duration = int((end_dt - start_dt).total_seconds())

        rows.append(
            {
                "_sort": start_dt,
                "Timestamp (Local)": start_dt.astimezone(local_tz).strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "Timestamp (UTC)": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "Change Type": change_type,
                "Status": status,
                "Presence Label": detail,
                "Organization Presence ID": presence_id,
                "End Timestamp (Local)": (
                    end_dt.astimezone(local_tz).strftime("%Y-%m-%d %H:%M:%S")
                    if end_dt
                    else ""
                ),
                "Duration (seconds)": duration,
            }
        )

    rows.sort(key=lambda row: (row["_sort"], row["Change Type"]))
    for row in rows:
        del row["_sort"]

    return rows


def write_csv(rows, email: str, date_str: str, user_id: str, tz_name: str) -> Path:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    safe_email = email.replace("@", "_at_").replace(".", "_")
    output_file = OUTPUT_DIR / f"status_changes_{safe_email}_{date_str}.csv"

    fieldnames = [
        "User Email",
        "User ID",
        "Timezone",
        "Timestamp (Local)",
        "Timestamp (UTC)",
        "Change Type",
        "Status",
        "Presence Label",
        "Organization Presence ID",
        "End Timestamp (Local)",
        "Duration (seconds)",
    ]

    with open(output_file, "w", newline="", encoding="utf-8") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "User Email": email,
                    "User ID": user_id,
                    "Timezone": tz_name,
                    **row,
                }
            )

    return output_file


def main():
    parser = argparse.ArgumentParser(
        description="Export a user's presence and routing status changes for one day."
    )
    parser.add_argument("date", type=parse_date, help="Date in yyyy-mm-dd format.")
    parser.add_argument("email", help="Genesys Cloud user email address.")
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIMEZONE,
        help=f"IANA timezone for day boundaries and output (default: {DEFAULT_TIMEZONE}).",
    )
    args = parser.parse_args()

    local_tz = parse_timezone(args.timezone)
    date_str = args.date.strftime("%Y-%m-%d")

    day_start_local = args.date.replace(tzinfo=local_tz)
    day_end_local = day_start_local + timedelta(days=1)
    start_utc = day_start_local.astimezone(timezone.utc)
    end_utc = day_end_local.astimezone(timezone.utc)

    config, api_client = authenticate()
    users_api = PureCloudPlatformClientV2.UsersApi(api_client)

    user = find_user_by_email(users_api, args.email)
    print(f"User: {user.name} ({user.id})")
    print(f"Interval: {start_utc.isoformat()} to {end_utc.isoformat()} (UTC)")

    presence_labels = load_presence_labels(api_client)
    blocks = fetch_user_details(
        config.api_host, api_client.access_token, user.id, start_utc, end_utc
    )
    rows = build_rows(blocks, presence_labels, local_tz, start_utc, end_utc)

    if not rows:
        print(f"No status changes found for {args.email} on {date_str}.")

    output_file = write_csv(rows, args.email, date_str, user.id, args.timezone)
    print(f"Written: {output_file}  ({len(rows)} rows)")


if __name__ == "__main__":
    main()
