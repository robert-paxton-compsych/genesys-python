#!/usr/bin/env python3
"""Export all Genesys Cloud DID numbers to CSV, with assignee and related details.

One row per DID. Columns:
- DID Number, State, Assigned (Yes/No)
- Assignee Type, Assignee, Assignee Email (users only), Assignee ID
- Division
- DID Pool, Pool Provider, Pool Range, Pool Comments
- Date Created, Created By, Date Modified, Modified By
- DID ID

Assignee names are not always populated on the DID's owner reference, so they
are resolved per owner type (USER, PHONE, IVR_CONFIG, GROUP) and cached.
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_output_dir

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

PAGE_SIZE = 100
MAX_RETRIES = 5
BASE_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0

HEADERS = [
    "DID Number",
    "State",
    "Assigned",
    "Assignee Type",
    "Assignee",
    "Assignee Email",
    "Assignee ID",
    "Division",
    "DID Pool",
    "Pool Provider",
    "Pool Range",
    "Pool Comments",
    "Date Created",
    "Created By",
    "Date Modified",
    "Modified By",
    "DID ID",
]


def backoff_seconds(attempt: int) -> float:
    return min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)


def api_call_with_retry(func, *args, **kwargs):
    for attempt in range(MAX_RETRIES + 1):
        try:
            return func(*args, **kwargs)
        except ApiException as exc:
            if exc.status in (429, 502, 503, 504) and attempt < MAX_RETRIES:
                delay = backoff_seconds(attempt)
                print(f"  API busy (HTTP {exc.status}); retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            raise


def authenticate() -> Tuple[PureCloudPlatformClientV2.api_client.ApiClient, str]:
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

    print(f"Authentication successful (environment: {cfg.env.upper()}, host: {cfg.api_host})")
    return api_client, cfg.env


def fetch_all_pages(list_func: Callable[..., Any], label: str) -> List[Any]:
    entities: List[Any] = []
    page_number = 1
    while True:
        result = api_call_with_retry(list_func, page_size=PAGE_SIZE, page_number=page_number)
        page = result.entities or []
        entities.extend(page)
        if len(page) < PAGE_SIZE:
            break
        page_number += 1
    print(f"Retrieved {len(entities)} {label}")
    return entities


def build_pool_map(telephony_api) -> Dict[str, Dict[str, str]]:
    pools = fetch_all_pages(telephony_api.get_telephony_providers_edges_didpools, "DID pools")
    pool_map: Dict[str, Dict[str, str]] = {}
    for pool in pools:
        pool_id = getattr(pool, "id", None)
        if not pool_id:
            continue
        start = getattr(pool, "start_phone_number", "") or ""
        end = getattr(pool, "end_phone_number", "") or ""
        pool_map[pool_id] = {
            "name": getattr(pool, "name", "") or "",
            "provider": getattr(pool, "provider", "") or "",
            "range": f"{start} - {end}" if start or end else "",
            "comments": getattr(pool, "comments", "") or "",
        }
    return pool_map


class EntityResolver:
    """Resolve owner / user references to display names, caching lookups."""

    def __init__(self, api_client) -> None:
        self.users_api = PureCloudPlatformClientV2.UsersApi(api_client)
        self.groups_api = PureCloudPlatformClientV2.GroupsApi(api_client)
        self.arch_api = PureCloudPlatformClientV2.ArchitectApi(api_client)
        self.tel_api = PureCloudPlatformClientV2.TelephonyProvidersEdgeApi(api_client)
        self._cache: Dict[Tuple[str, str], Tuple[str, str]] = {}

    def _lookup(self, kind: str, entity_id: str) -> Tuple[str, str]:
        """Return (name, email) for an entity; email only populated for users."""
        try:
            if kind == "USER":
                user = api_call_with_retry(self.users_api.get_user, entity_id)
                return (user.name or "", user.email or "")
            if kind == "GROUP":
                return (api_call_with_retry(self.groups_api.get_group, entity_id).name or "", "")
            if kind == "IVR_CONFIG":
                return (api_call_with_retry(self.arch_api.get_architect_ivr, entity_id).name or "", "")
            if kind == "PHONE":
                return (
                    api_call_with_retry(self.tel_api.get_telephony_providers_edges_phone, entity_id).name or "",
                    "",
                )
        except ApiException as exc:
            if exc.status == 404:
                return ("(not found)", "")
            print(f"  Could not resolve {kind} {entity_id}: HTTP {exc.status}")
        return ("", "")

    def resolve(self, kind: str, entity_id: str) -> Tuple[str, str]:
        key = (kind, entity_id)
        if key not in self._cache:
            self._cache[key] = self._lookup(kind, entity_id)
        return self._cache[key]


def fmt_date(value: Any) -> str:
    if not value:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def ref_id(ref: Any) -> str:
    return str(getattr(ref, "id", "") or "") if ref else ""


def did_number(did_obj: Any) -> str:
    number = (
        getattr(did_obj, "phone_number", None)
        or getattr(did_obj, "did", None)
        or getattr(did_obj, "number", None)
    )
    return str(number or "")


def build_row(did_obj: Any, pool_map: Dict[str, Dict[str, str]], resolver: EntityResolver) -> List[str]:
    owner_type = str(getattr(did_obj, "owner_type", "") or "")
    owner = getattr(did_obj, "owner", None)
    owner_id = ref_id(owner)

    assignee, email = "", ""
    if owner_id:
        assignee, email = resolver.resolve(owner_type, owner_id)
        assignee = assignee or getattr(owner, "name", "") or ""

    pool_ref = getattr(did_obj, "did_pool", None)
    pool = pool_map.get(ref_id(pool_ref), {})
    pool_name = pool.get("name") or (getattr(pool_ref, "name", "") if pool_ref else "") or ""

    division = getattr(did_obj, "division", None)

    created_by_id = ref_id(getattr(did_obj, "created_by", None))
    modified_by_id = ref_id(getattr(did_obj, "modified_by", None))
    created_by = resolver.resolve("USER", created_by_id)[0] if created_by_id else ""
    modified_by = resolver.resolve("USER", modified_by_id)[0] if modified_by_id else ""

    return [
        did_number(did_obj),
        str(getattr(did_obj, "state", "") or ""),
        "Yes" if owner_id else "No",
        owner_type,
        assignee,
        email,
        owner_id,
        (getattr(division, "name", "") or "") if division else "",
        pool_name,
        pool.get("provider", ""),
        pool.get("range", ""),
        pool.get("comments", ""),
        fmt_date(getattr(did_obj, "date_created", None)),
        created_by,
        fmt_date(getattr(did_obj, "date_modified", None)),
        modified_by,
        str(getattr(did_obj, "id", "") or ""),
    ]


def write_csv(rows: List[List[str]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig so Excel opens the file with correct encoding.
    with output_path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADERS)
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export all Genesys DID numbers and assignees to CSV")
    parser.add_argument(
        "--output-dir",
        default=str(get_output_dir(__file__)),
        help="Output folder for the CSV file.",
    )
    args = parser.parse_args()

    api_client, env = authenticate()
    telephony_api = PureCloudPlatformClientV2.TelephonyProvidersEdgeApi(api_client)

    pool_map = build_pool_map(telephony_api)
    dids = fetch_all_pages(telephony_api.get_telephony_providers_edges_dids, "DIDs")

    resolver = EntityResolver(api_client)
    rows = []
    for index, did_obj in enumerate(dids, start=1):
        rows.append(build_row(did_obj, pool_map, resolver))
        if index % 100 == 0:
            print(f"  Processed {index}/{len(dids)} DIDs")
    rows.sort(key=lambda row: row[0])

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = Path(args.output_dir) / f"did_numbers_{env}_{timestamp}.csv"
    write_csv(rows, output_path)

    assigned = sum(1 for row in rows if row[2] == "Yes")
    print(f"Wrote CSV: {output_path}")
    print(f"Rows written: {len(rows)} ({assigned} assigned, {len(rows) - assigned} unassigned)")


if __name__ == "__main__":
    main()
