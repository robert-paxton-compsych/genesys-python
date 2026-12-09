#!/usr/bin/env python3
"""
Export the Callback Type (Agent First / Customer First) for all Genesys Cloud queues.

Usage:
    python queue_callback_type_export.py
"""

from __future__ import annotations

import csv
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import parse_qs, urlparse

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

OUTPUT_DIR = ROOT_DIR / "output" / "queue-callback-type"

HEADERS = ["Queue ID", "Queue Name", "Division", "Callback Type", "Routing Type"]

CALLBACK_TYPE_LABELS = {
    "AgentFirst": "Agent First",
    "CustomerFirst": "Customer First",
}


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


def callback_type(queue) -> str:
    """Return 'Agent First' / 'Customer First' (raw value if unrecognized, '' if unset)."""
    media = getattr(queue, "media_settings", None)
    callback = getattr(media, "callback", None) if media else None
    mode = getattr(callback, "mode", None) if callback else None
    if not mode:
        return ""
    return CALLBACK_TYPE_LABELS.get(mode, mode)


def get_predictive_queue_ids(routing_api) -> set:
    """IDs of queues that have an Active predictive routing predictor."""
    queue_ids: set = set()
    after = None
    try:
        while True:
            kwargs: Dict[str, Any] = {"page_size": "200", "state": "Active"}
            if after:
                kwargs["after"] = after
            page = api_call_with_retry(routing_api.get_routing_predictors, **kwargs)
            for predictor in page.entities or []:
                for q in getattr(predictor, "queues", None) or []:
                    if getattr(q, "id", None):
                        queue_ids.add(q.id)
            next_uri = getattr(page, "next_uri", None)
            if not next_uri:
                break
            after = parse_qs(urlparse(next_uri).query).get("after", [None])[0]
            if not after:
                break
    except ApiException as exc:
        print(f"WARNING: could not retrieve predictors (HTTP {exc.status}); Predictive will not be detected")
    return queue_ids


def routing_type(queue, predictive_ids: set) -> str:
    """
    Describe the queue's routing method(s). Multiple can apply (joined with ' + ').
    Falls back to 'Standard' when none of the others are configured.
    """
    types: List[str] = []
    if getattr(queue, "id", None) in predictive_ids:
        types.append("Predictive")
    rings = getattr(getattr(queue, "bullseye", None), "rings", None) or []
    if len(rings) > 1:  # a single ring is the default for standard queues
        types.append("Bullseye")
    if getattr(queue, "routing_rules", None):
        types.append("Preferred Agent")
    return " + ".join(types) if types else "Standard"


# ── Export ───────────────────────────────────────────────────────────────────

def export_csv(routing_api, auth_api) -> Path:
    division_map = get_division_map(auth_api)
    queues = get_all_queues(routing_api)
    predictive_ids = get_predictive_queue_ids(routing_api)

    rows: List[List[Any]] = []
    for queue in queues:
        div_id = getattr(getattr(queue, "division", None), "id", None)
        rows.append([
            getattr(queue, "id", "") or "",
            getattr(queue, "name", "") or "",
            division_map.get(div_id, "") if div_id else "",
            callback_type(queue),
            routing_type(queue, predictive_ids),
        ])

    cfg = load_genesys_config(echo_environment=False)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_file = OUTPUT_DIR / f"queue_callback_type_{cfg.env}_{timestamp}.csv"
    output_file.parent.mkdir(parents=True, exist_ok=True)

    with output_file.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADERS)
        writer.writerows(rows)

    print(f"Saved: {output_file}")
    return output_file


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    api_client = authenticate()
    routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)
    auth_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)
    export_csv(routing_api, auth_api)


if __name__ == "__main__":
    main()
