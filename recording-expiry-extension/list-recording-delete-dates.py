#!/usr/bin/env python3
"""
Genesys Cloud Recording Expiry Extension

Extends the delete date of all audio recordings (within a date range) to
2028-12-31, unless the delete date is already later than that.
Saturdays and Sundays are skipped entirely.
Conversations without internal participants (IVR-only) are skipped.

Processes conversations concurrently using 5 worker threads, with automatic
backoff when rate-limited (HTTP 429). When one thread is throttled, all
threads pause to respect the API rate limit.

Usage:
    Normal mode (date range, inclusive):
        python extend_recording_expiry.py <start_date> <end_date>
        Dates must be in yyyy-mm-dd format.

    Debug mode (shows media types for each recording):
        python extend_recording_expiry.py <start_date> <end_date> DEBUG

    Test mode (single conversation):
        python extend_recording_expiry.py TEST <conversation_id>
        Evaluates and extends all audio recordings for one conversation.

Output:
    Log file written to ../output/ with a timestamped filename.
    Every evaluated audio recording is logged with one of these outcomes:
        EXTENDED         – delete date successfully pushed to 2028-12-31
        ALREADY EXTENDED – delete date is already beyond 2028-12-31
        ALREADY DELETED  – delete date is in the past (recording gone)
        NO DELETE DATE   – recording has no delete date; extension attempted
        TIMEOUT          – rate-limited and all retries exhausted
        ERROR            – unexpected API error

Required env vars (in .env):
    GENESYS_ENV (dev or prod)
    DEV_GENESYS_CLOUD_CLIENT_ID / PROD_GENESYS_CLOUD_CLIENT_ID
    DEV_GENESYS_CLOUD_CLIENT_SECRET / PROD_GENESYS_CLOUD_CLIENT_SECRET
    DEV_GENESYS_CLOUD_ENVIRONMENT_HOST / PROD_GENESYS_CLOUD_ENVIRONMENT_HOST
"""

import sys
import os
import time
import random
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta, date
from pathlib import Path

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config()
env = GENESYS_CONFIG.env
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

# The target delete date: 2028-12-31 end-of-day UTC
TARGET_DELETE_DATE = datetime(2028, 12, 31, 23, 59, 59, tzinfo=timezone.utc)

ANALYTICS_PAGE_SIZE = 100   # max supported by Genesys Cloud Analytics API
MAX_RETRIES         = 5     # attempts before giving up on a single API call
BASE_BACKOFF_SECS   = 1.0   # initial backoff before first retry
MAX_BACKOFF_SECS    = 30.0  # backoff ceiling
WORKER_THREADS      = 5     # number of concurrent threads

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(os.path.dirname(SCRIPT_DIR), "output")

_log_file = None
_log_lock = threading.Lock()
_stats_lock = threading.Lock()
_throttle_lock = threading.Lock()
_global_throttle_until = 0.0  # timestamp when global throttle expires


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def init_log():
    global _log_file
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = os.path.join(OUTPUT_DIR, f"expiry_extension_log_{ts}.txt")
    _log_file = open(log_path, "w", encoding="utf-8")
    print(f"Log file: {log_path}")
    return log_path


def log(message, echo=False):
    """Write a timestamped line to the log file; optionally echo to stdout."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {message}"
    with _log_lock:
        if _log_file:
            _log_file.write(line + "\n")
            _log_file.flush()
        if echo:
            print(line)


def close_log():
    global _log_file
    if _log_file:
        _log_file.close()
        _log_file = None


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def authenticate():
    """Authenticate with Genesys Cloud and return an api_client."""
    PureCloudPlatformClientV2.configuration.host = API_HOST
    try:
        api_client = (
            PureCloudPlatformClientV2.api_client.ApiClient()
            .get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        )
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)
    print(f"Authenticated successfully  (host: {API_HOST})")
    return api_client


# ---------------------------------------------------------------------------
# Retry helper
# ---------------------------------------------------------------------------

def _wait_for_global_throttle():
    """Block until any global throttle expires."""
    global _global_throttle_until
    while True:
        with _throttle_lock:
            wait_until = _global_throttle_until
        now = time.time()
        if now >= wait_until:
            return
        time.sleep(min(wait_until - now, 1.0))


def _set_global_throttle(seconds):
    """Set a global throttle that all threads must respect."""
    global _global_throttle_until
    with _throttle_lock:
        new_until = time.time() + seconds
        if new_until > _global_throttle_until:
            _global_throttle_until = new_until
            log(f"Global throttle set: waiting {seconds:.1f}s", echo=True)


def api_call_with_retry(fn, *args, **kwargs):
    """
    Call fn(*args, **kwargs) up to MAX_RETRIES times, backing off on HTTP 429.
    Returns (result, None) on success, or (None, exception) on failure.
    Respects global throttle set by other threads.
    """
    last_exc = None
    for attempt in range(MAX_RETRIES + 1):
        _wait_for_global_throttle()  # respect throttle from other threads
        try:
            return fn(*args, **kwargs), None
        except ApiException as e:
            last_exc = e
            if e.status == 429 and attempt < MAX_RETRIES:
                backoff = min(BASE_BACKOFF_SECS * (2 ** attempt), MAX_BACKOFF_SECS)
                jitter  = random.uniform(0, backoff * 0.3)
                total_wait = backoff + jitter
                _set_global_throttle(total_wait)  # signal other threads
                time.sleep(total_wait)
                continue
            break  # non-retryable, or final attempt
    return None, last_exc


# ---------------------------------------------------------------------------
# Analytics: fetch conversations for a single day
# ---------------------------------------------------------------------------

def fetch_conversations_for_day(analytics_api, day: date):
    """Return all conversation summaries for the given UTC calendar day."""
    day_start = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=timezone.utc)
    day_end   = day_start + timedelta(days=1)
    interval  = (
        f"{day_start.strftime('%Y-%m-%dT%H:%M:%S.000Z')}/"
        f"{day_end.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
    )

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

        result, exc = api_call_with_retry(
            analytics_api.post_analytics_conversations_details_query, body
        )
        if exc:
            log(f"  ERROR fetching conversations page {page_number}: HTTP {exc.status}", echo=True)
            break

        batch = getattr(result, "conversations", []) or []
        all_conversations.extend(batch)

        if len(batch) < ANALYTICS_PAGE_SIZE:
            break
        page_number += 1

    return all_conversations


# ---------------------------------------------------------------------------
# Recording evaluation and extension
# ---------------------------------------------------------------------------

def evaluate_and_extend(recording_api, conversation_id, rec):
    """
    Check a single audio Recording object and extend its delete date if needed.
    Returns (outcome, detail_string).
    """
    recording_id = rec.id
    raw_dd = getattr(rec, "delete_date", None)

    # Normalise delete_date to a timezone-aware datetime (or None)
    delete_date = None
    if isinstance(raw_dd, datetime):
        delete_date = raw_dd if raw_dd.tzinfo else raw_dd.replace(tzinfo=timezone.utc)
    elif raw_dd is not None:
        try:
            delete_date = datetime.fromisoformat(str(raw_dd).replace("Z", "+00:00"))
        except ValueError:
            pass  # treat unparseable value as absent

    now = datetime.now(timezone.utc)

    if delete_date is not None:
        if delete_date > TARGET_DELETE_DATE:
            return "ALREADY EXTENDED", f"delete_date={delete_date.strftime('%Y-%m-%d')}"
        if delete_date < now:
            return "ALREADY DELETED", f"delete_date={delete_date.strftime('%Y-%m-%d')}"
        prior_detail = f"was {delete_date.strftime('%Y-%m-%d')}"
    else:
        prior_detail = "no delete_date set"

    # Build update body — only set delete_date; leave everything else untouched
    body = PureCloudPlatformClientV2.Recording()
    body.delete_date = TARGET_DELETE_DATE

    result, exc = api_call_with_retry(
        recording_api.put_conversation_recording,
        conversation_id, recording_id, body
    )

    if exc is None:
        return "EXTENDED", prior_detail

    if exc.status == 404:
        return "ALREADY DELETED", f"recording no longer exists; {prior_detail}"

    if exc.status == 429:
        return "TIMEOUT", f"rate-limited after {MAX_RETRIES} retries; {prior_detail}"

    return "ERROR", f"HTTP {exc.status}: {str(exc)[:120]}"


# ---------------------------------------------------------------------------
# Process a single conversation (all audio recordings)
# ---------------------------------------------------------------------------

def process_conversation(recording_api, conversation_id, stats, debug=False):
    """Fetch recordings for a conversation, evaluate each audio recording."""
    recordings, exc = api_call_with_retry(
        recording_api.get_conversation_recordings, conversation_id
    )

    if exc is not None:
        if exc.status == 404:
            # 404 means no recordings exist for this conversation — skip silently
            if debug:
                log(f"{conversation_id} | (DEBUG) | API returned 404 (no recordings)", echo=True)
            return
        outcome = "TIMEOUT" if exc.status == 429 else "ERROR"
        detail  = f"HTTP {exc.status} fetching recordings"
        log(f"{conversation_id} | (fetch failed) | {outcome} | {detail}", echo=True)
        with _stats_lock:
            stats[outcome] = stats.get(outcome, 0) + 1
        return

    if debug:
        log(f"{conversation_id} | (DEBUG) | API returned: {type(recordings).__name__}, len={len(recordings) if recordings else 0}", echo=True)
        if recordings:
            for i, rec in enumerate(recordings):
                rec_id = getattr(rec, "id", "no-id")
                media = getattr(rec, "media", "no-media")
                delete_date = getattr(rec, "delete_date", "no-delete-date")
                log(f"{conversation_id} | (DEBUG) | rec[{i}]: id={rec_id}, media={media}, delete_date={delete_date}", echo=True)

    if not recordings:
        return  # no recordings for this conversation — nothing to log

    audio_found = False
    for rec in recordings:
        media = (getattr(rec, "media", "") or "").lower()
        if media != "audio":
            continue  # silently skip screen recordings, etc.
        audio_found = True

        outcome, detail = evaluate_and_extend(recording_api, conversation_id, rec)
        log(f"{conversation_id} | {rec.id} | {outcome} | {detail}")
        with _stats_lock:
            stats[outcome] = stats.get(outcome, 0) + 1

    # Conversations with zero audio recordings are silently ignored
    _ = audio_found  # suppress unused-variable hint


# ---------------------------------------------------------------------------
# Participant filtering
# ---------------------------------------------------------------------------

def has_internal_participant(conversation):
    """
    Check if conversation has at least one internal (agent/user) participant.
    Conversations with only external/IVR participants likely have no recordings.
    """
    participants = getattr(conversation, "participants", []) or []
    for p in participants:
        purpose = (getattr(p, "purpose", "") or "").lower()
        # Internal participants: agent, user, station, etc.
        if purpose in ("agent", "user", "station", "internal"):
            return True
    return False


# ---------------------------------------------------------------------------
# Day-level processing
# ---------------------------------------------------------------------------

def process_day(analytics_api, recording_api, day: date, stats, debug=False):
    print(f"\n--- {day} ---")
    log(f"=== Processing {day} ===")

    conversations = fetch_conversations_for_day(analytics_api, day)
    print(f"  Conversations found: {len(conversations)}")
    log(f"  Conversations found: {len(conversations)}")

    # Filter to conversations with internal participants (likely to have recordings)
    conversations_with_agents = [c for c in conversations if has_internal_participant(c)]
    skipped = len(conversations) - len(conversations_with_agents)
    print(f"  With internal participants: {len(conversations_with_agents)} (skipped {skipped} IVR-only)")
    log(f"  With internal participants: {len(conversations_with_agents)} (skipped {skipped} IVR-only)")

    conversation_ids = [
        getattr(conv, "conversation_id", None)
        for conv in conversations_with_agents
    ]
    conversation_ids = [cid for cid in conversation_ids if cid]

    with ThreadPoolExecutor(max_workers=WORKER_THREADS) as executor:
        futures = {
            executor.submit(process_conversation, recording_api, cid, stats, debug): cid
            for cid in conversation_ids
        }
        for future in as_completed(futures):
            # Exceptions are already handled inside process_conversation,
            # but catch any unexpected ones here
            try:
                future.result()
            except Exception as e:
                cid = futures[future]
                log(f"{cid} | (thread error) | ERROR | {str(e)[:120]}", echo=True)
                with _stats_lock:
                    stats["ERROR"] = stats.get("ERROR", 0) + 1


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def run_date_range(start_date: date, end_date: date, debug=False):
    api_client    = authenticate()
    analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)
    recording_api = PureCloudPlatformClientV2.RecordingApi(api_client)
    stats         = {}

    current = start_date
    while current <= end_date:
        dow = current.weekday()  # Monday=0 … Sunday=6
        if dow >= 5:             # Saturday=5, Sunday=6
            print(f"Skipping {current} ({current.strftime('%A')})")
            log(f"Skipping {current} ({current.strftime('%A')})")
            current += timedelta(days=1)
            continue

        process_day(analytics_api, recording_api, current, stats, debug)
        current += timedelta(days=1)

    _print_summary(stats)


def run_test(conversation_id: str):
    api_client    = authenticate()
    recording_api = PureCloudPlatformClientV2.RecordingApi(api_client)
    stats         = {}

    print(f"\nTEST MODE — conversation: {conversation_id}")
    log(f"TEST MODE — conversation_id={conversation_id}")

    process_conversation(recording_api, conversation_id, stats, debug=True)

    _print_summary(stats)


def _print_summary(stats):
    print("\n=== Summary ===")
    log("=== Summary ===")
    if not stats:
        print("  (no audio recordings evaluated)")
        log("  (no audio recordings evaluated)")
        return
    for outcome in sorted(stats):
        line = f"  {outcome}: {stats[outcome]}"
        print(line)
        log(line)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)

    init_log()
    try:
        if sys.argv[1].upper() == "TEST":
            conversation_id = sys.argv[2]
            log(f"Invoked: TEST {conversation_id}")
            run_test(conversation_id)
        else:
            try:
                start_date = date.fromisoformat(sys.argv[1])
                end_date   = date.fromisoformat(sys.argv[2])
            except ValueError:
                print("Error: dates must be in yyyy-mm-dd format")
                sys.exit(1)

            if start_date > end_date:
                print("Error: start_date must not be later than end_date")
                sys.exit(1)

            debug = len(sys.argv) > 3 and sys.argv[3].upper() == "DEBUG"
            log(f"Invoked: date range {start_date} to {end_date}{' (DEBUG)' if debug else ''}")
            run_date_range(start_date, end_date, debug)
    finally:
        close_log()


if __name__ == "__main__":
    main()
