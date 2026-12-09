#!/usr/bin/env python3
"""
Export and update the Voice (call) Alerting Timeout for all Genesys Cloud queues.

Workflow:
  1. Export a CSV of every queue and its current voice alerting timeout.
  2. Edit the "New Alerting Timeout (s)" column in that CSV.
  3. Re-run with --apply to push the edited values back to Genesys Cloud.

Usage:
    python queue_voice_alerting_timeout.py --export
    python queue_voice_alerting_timeout.py --import <csv>            # dry run
    python queue_voice_alerting_timeout.py --import <csv> --apply
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException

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

# Genesys Cloud enforces a minimum voice alerting timeout of 7 seconds.
MIN_ALERTING_TIMEOUT = 7
MAX_ALERTING_TIMEOUT = 7200

OUTPUT_DIR = ROOT_DIR / "output" / "queue-alerting-timeout"

HEADERS = [
    "Queue ID",
    "Queue Name",
    "Division",
    "Current Alerting Timeout (s)",
    "New Alerting Timeout (s)",
]


# ── Authentication ───────────────────────────────────────────────────────────

def authenticate() -> PureCloudPlatformClientV2.api_client.ApiClient:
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


# ── Retry helper ─────────────────────────────────────────────────────────────

def backoff_seconds(attempt: int) -> float:
    return min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)


def api_call_with_retry(func, *args, **kwargs):
    for attempt in range(MAX_RETRIES + 1):
        try:
            return func(*args, **kwargs)
        except ApiException as exc:
            if exc.status in (429, 502, 503, 504) and attempt < MAX_RETRIES:
                delay = backoff_seconds(attempt)
                print(f"  Rate-limited/unavailable (HTTP {exc.status}); retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            raise


# ── Queue retrieval ──────────────────────────────────────────────────────────

def get_all_queues(routing_api) -> List[Any]:
    queues: List[Any] = []
    page_number = 1

    while True:
        page = api_call_with_retry(
            routing_api.get_routing_queues,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = page.entities or []
        if not entities:
            break
        queues.extend(entities)
        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    queues.sort(key=lambda q: (getattr(q, "name", "") or "").casefold())
    print(f"Retrieved {len(queues)} queues")
    return queues


def get_division_map(auth_api) -> Dict[str, str]:
    division_map: Dict[str, str] = {}
    page_number = 1
    while True:
        page = api_call_with_retry(
            auth_api.get_authorization_divisions,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = page.entities or []
        if not entities:
            break
        for div in entities:
            div_id = getattr(div, "id", None)
            if div_id:
                division_map[div_id] = getattr(div, "name", None) or div_id
        if len(entities) < PAGE_SIZE:
            break
        page_number += 1
    return division_map


def voice_alerting_timeout(queue) -> Any:
    media = getattr(queue, "media_settings", None)
    call = getattr(media, "call", None) if media else None
    value = getattr(call, "alerting_timeout_seconds", None) if call else None
    return "" if value is None else value


# ── Export ───────────────────────────────────────────────────────────────────

def export_csv(routing_api, auth_api) -> Path:
    division_map = get_division_map(auth_api)
    queues = get_all_queues(routing_api)

    rows: List[List[Any]] = []
    for queue in queues:
        div_id = getattr(getattr(queue, "division", None), "id", None)
        current = voice_alerting_timeout(queue)
        rows.append([
            getattr(queue, "id", "") or "",
            getattr(queue, "name", "") or "",
            division_map.get(div_id, "") if div_id else "",
            current,
            current,
        ])

    cfg = load_genesys_config(echo_environment=False)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_file = OUTPUT_DIR / f"queue_voice_alerting_timeout_{cfg.env}_{timestamp}.csv"
    output_file.parent.mkdir(parents=True, exist_ok=True)

    with output_file.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADERS)
        writer.writerows(rows)

    print(f"Saved: {output_file}")
    print("Edit the 'New Alerting Timeout (s)' column, then re-run with --import <csv> --apply")
    return output_file


# ── Import / update ──────────────────────────────────────────────────────────

def read_import_rows(csv_path: Path) -> List[Dict[str, str]]:
    with csv_path.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        missing = [h for h in ("Queue ID", "New Alerting Timeout (s)") if h not in (reader.fieldnames or [])]
        if missing:
            print(f"ERROR: CSV is missing required column(s): {', '.join(missing)}")
            sys.exit(1)
        return [row for row in reader]


def parse_timeout(raw: str) -> int | None:
    """Return validated timeout in seconds, or None if blank/invalid."""
    value = (raw or "").strip()
    if not value:
        return None
    try:
        seconds = int(float(value))
    except ValueError:
        return None
    if seconds < MIN_ALERTING_TIMEOUT or seconds > MAX_ALERTING_TIMEOUT:
        return None
    return seconds


def update_queue_timeout(routing_api, queue_id: str, seconds: int) -> None:
    """Re-fetch the queue, set the voice alerting timeout, and PUT it back."""
    queue = api_call_with_retry(routing_api.get_routing_queue, queue_id)

    media = getattr(queue, "media_settings", None)
    if media is None:
        media = PureCloudPlatformClientV2.QueueMediaSettings()
        queue.media_settings = media
    if getattr(media, "call", None) is None:
        media.call = PureCloudPlatformClientV2.MediaSettings()
    media.call.alerting_timeout_seconds = seconds

    api_call_with_retry(routing_api.put_routing_queue, queue_id, queue)


def apply_csv(routing_api, csv_path: Path, apply: bool) -> None:
    rows = read_import_rows(csv_path)
    print(f"Loaded {len(rows)} row(s) from {csv_path}")
    mode = "APPLY" if apply else "DRY RUN"
    print(f"Mode: {mode}\n")

    results: List[List[Any]] = []
    changed = skipped = failed = 0

    for index, row in enumerate(rows, 1):
        queue_id = (row.get("Queue ID") or "").strip()
        queue_name = (row.get("Queue Name") or "").strip()
        label = queue_name or queue_id
        raw_new = row.get("New Alerting Timeout (s)") or ""

        if not queue_id:
            print(f"  [{index}] SKIP (no Queue ID)")
            results.append([queue_id, queue_name, "", raw_new, "SKIPPED", "Missing Queue ID"])
            skipped += 1
            continue

        new_value = parse_timeout(raw_new)
        if new_value is None:
            reason = (
                "Blank value"
                if not raw_new.strip()
                else f"Invalid value (must be {MIN_ALERTING_TIMEOUT}-{MAX_ALERTING_TIMEOUT})"
            )
            print(f"  [{index}] {label}: SKIP ({reason}: '{raw_new.strip()}')")
            results.append([queue_id, queue_name, "", raw_new, "SKIPPED", reason])
            skipped += 1
            continue

        try:
            queue = api_call_with_retry(routing_api.get_routing_queue, queue_id)
        except ApiException as exc:
            print(f"  [{index}] {label}: ERROR fetching queue (HTTP {exc.status})")
            results.append([queue_id, queue_name, "", raw_new, "FAILED", f"Fetch failed: HTTP {exc.status}"])
            failed += 1
            continue

        current = voice_alerting_timeout(queue)
        if current == new_value:
            print(f"  [{index}] {label}: unchanged ({current}s)")
            results.append([queue_id, queue_name, current, new_value, "UNCHANGED", ""])
            skipped += 1
            continue

        if not apply:
            print(f"  [{index}] {label}: would change {current}s -> {new_value}s")
            results.append([queue_id, queue_name, current, new_value, "WOULD CHANGE", ""])
            changed += 1
            continue

        try:
            update_queue_timeout(routing_api, queue_id, new_value)
        except ApiException as exc:
            print(f"  [{index}] {label}: ERROR updating queue (HTTP {exc.status})")
            results.append([queue_id, queue_name, current, new_value, "FAILED", f"Update failed: HTTP {exc.status}"])
            failed += 1
            continue

        print(f"  [{index}] {label}: updated {current}s -> {new_value}s")
        results.append([queue_id, queue_name, current, new_value, "UPDATED", ""])
        changed += 1

    print(f"\nSummary: {changed} {'changed' if apply else 'to change'}, {skipped} skipped/unchanged, {failed} failed")
    write_results(results, apply)


def write_results(results: List[List[Any]], apply: bool) -> None:
    cfg = load_genesys_config(echo_environment=False)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    suffix = "apply" if apply else "dryrun"
    output_file = OUTPUT_DIR / f"queue_voice_alerting_timeout_{suffix}_{cfg.env}_{timestamp}.csv"
    output_file.parent.mkdir(parents=True, exist_ok=True)

    with output_file.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow([
            "Queue ID",
            "Queue Name",
            "Previous Alerting Timeout (s)",
            "Requested Alerting Timeout (s)",
            "Result",
            "Detail",
        ])
        writer.writerows(results)

    print(f"Results saved: {output_file}")


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--export", action="store_true", help="Export current queue voice alerting timeouts to CSV")
    group.add_argument("--import", dest="import_file", metavar="CSV", help="Read an edited CSV and update queues")
    parser.add_argument("--apply", action="store_true", help="With --import, actually write changes (default is dry run)")
    args = parser.parse_args()

    api_client = authenticate()
    routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)

    if args.export:
        auth_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)
        export_csv(routing_api, auth_api)
        return

    csv_path = Path(args.import_file).expanduser()
    if not csv_path.is_file():
        print(f"ERROR: CSV not found: {csv_path}")
        sys.exit(1)
    apply_csv(routing_api, csv_path, args.apply)


if __name__ == "__main__":
    main()
