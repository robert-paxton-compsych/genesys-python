#!/usr/bin/env python3
"""
Genesys Cloud Daily Interaction Export

Exports all interactions for a given date (or range of dates) to CSV file(s).
Filters out interactions that have no internal (agent/user) participants.

Usage:
    python export_daily_interactions.py <yyyy-mm-dd> [days]

    <yyyy-mm-dd>  Start date (required). Interpreted as UTC midnight.
    [days]        Number of consecutive days to process, 1-100 (default: 1).

Examples:
    python export_daily_interactions.py 2026-04-01
    python export_daily_interactions.py 2026-04-01 5

Output:
    One CSV per day: interactions_<date>.csv in the current directory.

Notes:
    - Start Date/Time is reported in US Eastern time (EDT/EST as appropriate).
    - Recording delete-date lookups are parallelised (5 concurrent workers).
    - Set GENESYS_CLOUD_API_HOST in .env to override the default region endpoint.
"""

import sys
import csv
import os
import argparse
import threading
import time
import random
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_output_dir

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config()
env = GENESYS_CONFIG.env
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

ANALYTICS_PAGE_SIZE = 100   # max supported by Genesys
RECORDING_WORKERS   = 10    # parallel threads for recording delete-date lookups
EASTERN             = ZoneInfo("America/New_York")

# Retry configuration for rate-limited requests
MAX_RETRIES         = 5
BASE_BACKOFF_SECS   = 1.0   # initial wait before first retry
MAX_BACKOFF_SECS    = 30.0  # cap on backoff time

# Output directory (relative to the 0-scripts folder)
SCRIPT_DIR  = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT_DIR  = str(get_output_dir(__file__))

# Log file (created at script start with timestamp)
_log_file = None


def _init_log():
    """Initialize the log file with a timestamped name."""
    global _log_file
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    log_path = os.path.join(OUTPUT_DIR, f'export_log_{timestamp}.txt')
    _log_file = open(log_path, 'w', encoding='utf-8')
    print(f"Log file: {log_path}")
    return log_path


def _log(message):
    """Write a timestamped message to the log file."""
    if _log_file:
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        _log_file.write(f"[{ts}] {message}\n")
        _log_file.flush()


def _close_log():
    """Close the log file."""
    global _log_file
    if _log_file:
        _log_file.close()
        _log_file = None

# Thread-local storage so each worker thread gets its own RecordingApi instance.
_thread_local = threading.local()


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def authenticate():
    PureCloudPlatformClientV2.configuration.host = API_HOST
    try:
        api_client = (
            PureCloudPlatformClientV2.api_client.ApiClient()
            .get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        )
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)
    print(f"Authentication successful  (host: {API_HOST})")
    return api_client


# ---------------------------------------------------------------------------
# Cached lookup helpers
# ---------------------------------------------------------------------------

def get_queue_name(routing_api, queue_id, cache):
    if queue_id in cache:
        return cache[queue_id]
    try:
        name = routing_api.get_routing_queue(queue_id).name or queue_id
    except ApiException:
        name = queue_id
    cache[queue_id] = name
    return name


def get_division_name(auth_api, division_id, cache):
    if division_id in cache:
        return cache[division_id]
    try:
        name = auth_api.get_authorization_division(division_id).name or division_id
    except ApiException:
        name = division_id
    cache[division_id] = name
    return name


# ---------------------------------------------------------------------------
# Recording delete-date lookup
# ---------------------------------------------------------------------------

def _recording_api_for_thread(api_client):
    """Returns a per-thread RecordingApi instance (created once per thread)."""
    if not hasattr(_thread_local, 'recording_api'):
        _thread_local.recording_api = PureCloudPlatformClientV2.RecordingApi(api_client)
    return _thread_local.recording_api


def _parse_date_field(value):
    """Coerce an SDK date field (datetime obj or ISO string) to a datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None


def get_audio_recording_delete_date(api_client, conversation_id):
    """
    Returns the latest delete_date across all audio recordings for the
    conversation, as a 'YYYY-MM-DD' string.  Returns '' when nothing is found.
    Implements exponential backoff for rate-limited (429) responses.
    """
    recording_api = _recording_api_for_thread(api_client)

    recordings = None
    last_exception = None

    for attempt in range(MAX_RETRIES + 1):
        try:
            recordings = recording_api.get_conversation_recordings(conversation_id)
            break  # success
        except ApiException as e:
            last_exception = e
            if e.status == 429 and attempt < MAX_RETRIES:
                # Rate limited — exponential backoff with jitter
                backoff = min(BASE_BACKOFF_SECS * (2 ** attempt), MAX_BACKOFF_SECS)
                jitter  = random.uniform(0, backoff * 0.3)
                time.sleep(backoff + jitter)
                continue
            # Non-retryable error or final attempt exhausted
            return ''

    if recordings is None:
        return ''

    if not recordings:
        return ''

    delete_dates = []
    for rec in recordings:
        # Skip screen recordings (media field is 'audio', 'screen', etc.)
        media = (getattr(rec, 'media', '') or '').lower()
        if media != 'audio':
            continue

        # Get delete_date directly
        dd = getattr(rec, 'delete_date', None)
        if dd is None:
            continue

        # The SDK returns a datetime object
        if isinstance(dd, datetime):
            delete_dates.append(dd)
        else:
            # Fallback: try parsing as ISO string
            parsed = _parse_date_field(dd)
            if parsed:
                delete_dates.append(parsed)

    if not delete_dates:
        return ''

    return max(delete_dates).strftime('%Y-%m-%d')


# ---------------------------------------------------------------------------
# Analytics query — paginated
# ---------------------------------------------------------------------------

def fetch_all_conversations(analytics_api, interval):
    """Pages through the analytics conversations query and returns all results."""
    all_conversations = []
    page_number = 1

    while True:
        paging = PureCloudPlatformClientV2.PagingSpec()
        paging.page_size   = ANALYTICS_PAGE_SIZE
        paging.page_number = page_number

        body = PureCloudPlatformClientV2.ConversationQuery()
        body.interval  = interval
        body.order     = "asc"
        body.order_by  = "conversationStart"
        body.paging    = paging

        try:
            response = analytics_api.post_analytics_conversations_details_query(body)
        except ApiException as e:
            print(f"  Error fetching page {page_number}: {e}")
            break

        batch = getattr(response, 'conversations', []) or []
        all_conversations.extend(batch)
        print(
            f"  Page {page_number}: {len(batch)} conversations "
            f"(total so far: {len(all_conversations)})"
        )

        if len(batch) < ANALYTICS_PAGE_SIZE:
            break
        page_number += 1

    return all_conversations


# ---------------------------------------------------------------------------
# Field extraction helpers
# ---------------------------------------------------------------------------

def extract_ani_dnis(participants):
    ani, dnis = '', ''
    for p in participants:
        if getattr(p, 'purpose', '') != 'customer':
            continue
        for session in (getattr(p, 'sessions', []) or []):
            ani  = ani  or (getattr(session, 'ani',  '') or '')
            dnis = dnis or (getattr(session, 'dnis', '') or '')
        if ani and dnis:
            break
    return ani, dnis


def extract_queue_id(participants):
    """
    Returns the first queue_id found by searching participant session segments.
    The queue_id lives on segments (e.g. interact, hold, wrapup), not on the
    session object itself.
    Priority order: 'acd' participant first, then 'agent', then others.
    """
    priority_order = ['acd', 'agent']
    seen_purposes  = set()

    for purpose in priority_order:
        seen_purposes.add(purpose)
        for p in participants:
            if getattr(p, 'purpose', '') == purpose:
                for session in (getattr(p, 'sessions', []) or []):
                    for segment in (getattr(session, 'segments', []) or []):
                        qid = getattr(segment, 'queue_id', None)
                        if qid:
                            return qid

    # Fall back to any remaining participant type
    for p in participants:
        if getattr(p, 'purpose', '') not in seen_purposes:
            for session in (getattr(p, 'sessions', []) or []):
                for segment in (getattr(session, 'segments', []) or []):
                    qid = getattr(segment, 'queue_id', None)
                    if qid:
                        return qid

    return None


def extract_user_id(participants):
    """
    Returns the Genesys user_id of the first internal participant.
    Checks 'agent' purpose first, then 'user' as a fallback.
    """
    for purpose in ('agent', 'user'):
        for p in participants:
            if getattr(p, 'purpose', '') == purpose:
                uid = getattr(p, 'user_id', '') or ''
                if uid:
                    return uid
    return ''


def has_internal_participant(participants):
    """Returns True if any participant has purpose 'agent' or 'user'."""
    return any(
        getattr(p, 'purpose', '') in ('agent', 'user')
        for p in participants
    )


# ---------------------------------------------------------------------------
# Per-conversation row builder (everything except recording delete date)
# ---------------------------------------------------------------------------

def build_row(conv, routing_api, auth_api, queue_cache, division_cache):
    participants    = getattr(conv, 'participants', []) or []
    conversation_id = conv.conversation_id

    # Start time: convert UTC → Eastern (honours DST automatically)
    start_time = getattr(conv, 'conversation_start', None)
    if start_time:
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=timezone.utc)
        eastern_dt = start_time.astimezone(EASTERN)
        start_str  = eastern_dt.strftime('%Y-%m-%d %H:%M:%S %Z')
    else:
        start_str = ''

    # Duration
    end_time = getattr(conv, 'conversation_end', None)
    if start_time and end_time:
        if end_time.tzinfo is None:
            end_time = end_time.replace(tzinfo=timezone.utc)
        duration_secs = int((end_time - start_time).total_seconds())
    else:
        duration_secs = ''

    ani, dnis = extract_ani_dnis(participants)

    queue_name = ''
    queue_id   = extract_queue_id(participants)
    if queue_id:
        queue_name = get_queue_name(routing_api, queue_id, queue_cache)

    user_id = extract_user_id(participants)

    division_name = ''
    division_ids  = getattr(conv, 'division_ids', []) or []
    if division_ids:
        division_name = get_division_name(auth_api, division_ids[0], division_cache)

    return {
        '_conversation_id':           conversation_id,   # used for recording lookup; not in CSV
        'Interaction ID':             conversation_id,
        'Start Date/Time':            start_str,
        'Duration (seconds)':         duration_secs,
        'ANI':                        ani,
        'DNIS':                       dnis,
        'Queue':                      queue_name,
        'User ID':                    user_id,
        'Division':                   division_name,
        'Audio Recording Delete Date': '',              # filled in by parallel step
    }


# ---------------------------------------------------------------------------
# Process one calendar day
# ---------------------------------------------------------------------------

def process_day(date_str, api_client, test_mode=False):
    target_date = datetime.strptime(date_str, '%Y-%m-%d')

    if test_mode:
        # TEST mode: 12pm-1pm Eastern on the given date
        start_dt = datetime(
            target_date.year, target_date.month, target_date.day,
            12, 0, 0, tzinfo=EASTERN
        ).astimezone(timezone.utc)
        end_dt = start_dt + timedelta(hours=1)
    else:
        # Normal mode: full day UTC midnight to midnight
        start_dt = datetime(
            target_date.year, target_date.month, target_date.day,
            0, 0, 0, tzinfo=timezone.utc
        )
        end_dt = start_dt + timedelta(days=1)

    interval = (
        f"{start_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}/"
        f"{end_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
    )

    mode_label = "TEST (12pm-1pm Eastern)" if test_mode else "Full day"
    print(f"\n{'='*60}")
    print(f"Date: {date_str}   Mode: {mode_label}")
    print(f"Interval: {interval}")
    print('='*60)

    analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)
    routing_api   = PureCloudPlatformClientV2.RoutingApi(api_client)
    auth_api      = PureCloudPlatformClientV2.AuthorizationApi(api_client)

    queue_cache    = {}
    division_cache = {}

    print("Fetching conversations...")
    all_conversations = fetch_all_conversations(analytics_api, interval)
    total_fetched = len(all_conversations)
    print(f"Conversations fetched: {total_fetched}")
    _log(f"Conversation fetch completed: {total_fetched} conversations for {date_str}")

    # Build base rows, filtering out non-agent interactions
    print("Building row data...")
    rows    = []
    skipped = 0
    for conv in all_conversations:
        participants = getattr(conv, 'participants', []) or []
        if not has_internal_participant(participants):
            skipped += 1
            continue
        rows.append(build_row(conv, routing_api, auth_api, queue_cache, division_cache))

    total_rows = len(rows)
    print(f"Rows to export: {total_rows}  |  Skipped (no agent/user): {skipped}")

    # Parallel recording delete-date lookups
    print(f"Looking up recording delete dates ({RECORDING_WORKERS} parallel workers)...")
    enriched  = [None] * total_rows
    completed = 0

    def lookup(args):
        idx, row = args
        row['Audio Recording Delete Date'] = get_audio_recording_delete_date(
            api_client, row['_conversation_id']
        )
        return idx, row

    with ThreadPoolExecutor(max_workers=RECORDING_WORKERS) as executor:
        futures = {
            executor.submit(lookup, (i, row)): i
            for i, row in enumerate(rows)
        }
        for future in as_completed(futures):
            idx, row = future.result()
            enriched[idx] = row
            completed += 1
            if completed % 250 == 0 or completed == total_rows:
                print(f"  Recording lookups: {completed}/{total_rows}", end='\r')

    print(f"\nRecording lookups complete.")
    _log(f"Recording lookups completed: {total_rows} recordings processed for {date_str}")

    # Ensure output directory exists
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # Write CSV
    output_file = os.path.join(OUTPUT_DIR, f"interactions_{date_str}.csv")
    fieldnames  = [
        'Interaction ID',
        'Start Date/Time',
        'Duration (seconds)',
        'ANI',
        'DNIS',
        'Queue',
        'User ID',
        'Division',
        'Audio Recording Delete Date',
    ]

    with open(output_file, 'w', newline='', encoding='utf-8') as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(enriched)

    print(f"Written: {output_file}  ({total_rows} rows)")
    return total_rows, skipped


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description='Export Genesys Cloud interactions to CSV (one file per day).'
    )
    parser.add_argument(
        'date',
        help='Start date in yyyy-mm-dd format (UTC midnight).'
    )
    parser.add_argument(
        'days',
        nargs='?',
        default='1',
        help="Number of consecutive days (1-100), or 'TEST' for 1-hour sample at 12pm Eastern."
    )
    args = parser.parse_args()

    try:
        start_date = datetime.strptime(args.date, '%Y-%m-%d')
    except ValueError:
        print(f"Error: Invalid date '{args.date}'. Expected yyyy-mm-dd.")
        sys.exit(1)

    # Determine mode: TEST or numeric days
    test_mode = args.days.upper() == 'TEST'
    if test_mode:
        num_days = 1
    else:
        try:
            num_days = int(args.days)
        except ValueError:
            print(f"Error: days must be an integer 1-100 or 'TEST' (got '{args.days}').")
            sys.exit(1)
        if not 1 <= num_days <= 100:
            print(f"Error: days must be between 1 and 100 (got {num_days}).")
            sys.exit(1)

    api_client = authenticate()

    # Initialize logging
    _init_log()
    _log(f"Script started: date={args.date}, days={args.days}")

    overall_exported = 0
    overall_skipped  = 0
    days_processed   = 0
    weekends_skipped = 0

    for i in range(num_days):
        day_date = start_date + timedelta(days=i)
        day_str  = day_date.strftime('%Y-%m-%d')

        # Skip weekends in batch mode (Saturday=5, Sunday=6)
        if num_days > 1 and day_date.weekday() >= 5:
            print(f"\nSkipping {day_str} (weekend)")
            _log(f"Skipped weekend: {day_str}")
            weekends_skipped += 1
            continue

        exported, skipped = process_day(day_str, api_client, test_mode=test_mode)
        overall_exported += exported
        overall_skipped  += skipped
        days_processed   += 1

    print(f"\n{'='*60}")
    print(f"All done.")
    print(f"  Days processed : {days_processed}{' (TEST mode)' if test_mode else ''}")
    if weekends_skipped:
        print(f"  Weekends skipped: {weekends_skipped}")
    print(f"  Total exported : {overall_exported}")
    print(f"  Total skipped  : {overall_skipped} (no agent/user participant)")

    _log(f"Script ended: {days_processed} day(s) processed, {weekends_skipped} weekend(s) skipped, {overall_exported} exported, {overall_skipped} skipped")
    _close_log()


if __name__ == '__main__':
    main()
