#!/usr/bin/env python3
"""Export Genesys Cloud DID numbers to XLSX.

Columns:
- DID Number
- Assignee type
- Assignee
- Service Provider
- Comments
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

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
    "Assignee type",
    "Assignee",
    "Service Provider",
    "Comments",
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


def authenticate() -> Tuple[PureCloudPlatformClientV2.api_client.ApiClient, str, str]:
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
    return api_client, cfg.env, cfg.api_host


def get_all_did_pools(telephony_api) -> Dict[str, Dict[str, str]]:
    """Return DID pool metadata by pool ID."""
    pool_map: Dict[str, Dict[str, str]] = {}
    page_number = 1

    while True:
        result = api_call_with_retry(
            telephony_api.get_telephony_providers_edges_didpools,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = result.entities or []
        if not entities:
            break

        for pool in entities:
            pool_id = getattr(pool, "id", None)
            if not pool_id:
                continue
            pool_map[pool_id] = {
                "provider": getattr(pool, "provider", "") or "",
                "comments": getattr(pool, "comments", "") or "",
            }

        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    print(f"Retrieved {len(pool_map)} DID pools")
    return pool_map


def get_all_dids(telephony_api) -> List[Any]:
    """Return all DIDs in the org."""
    all_dids: List[Any] = []
    page_number = 1

    while True:
        result = api_call_with_retry(
            telephony_api.get_telephony_providers_edges_dids,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = result.entities or []
        if not entities:
            break

        all_dids.extend(entities)

        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    print(f"Retrieved {len(all_dids)} DIDs")
    return all_dids


def normalize_did_number(did_obj: Any) -> str:
    """Extract DID number from model variants."""
    number = (
        getattr(did_obj, "phone_number", None)
        or getattr(did_obj, "did", None)
        or getattr(did_obj, "number", None)
    )

    if not number and hasattr(did_obj, "to_dict"):
        did_dict = did_obj.to_dict() or {}
        number = did_dict.get("phone_number") or did_dict.get("did") or did_dict.get("number")

    return str(number or "")


def extract_assignee(did_obj: Any) -> Tuple[str, str]:
    owner_type = str(getattr(did_obj, "owner_type", "") or "")
    owner = getattr(did_obj, "owner", None)

    if not owner:
        return owner_type, ""

    assignee = (
        getattr(owner, "name", None)
        or getattr(owner, "id", None)
        or getattr(owner, "self_uri", None)
        or ""
    )
    return owner_type, str(assignee)


def extract_pool_metadata(did_obj: Any, pool_map: Dict[str, Dict[str, str]]) -> Tuple[str, str]:
    pool_ref = getattr(did_obj, "did_pool", None)
    pool_id = getattr(pool_ref, "id", None) if pool_ref else None

    if not pool_id and hasattr(did_obj, "to_dict"):
        did_dict = did_obj.to_dict() or {}
        did_pool_dict = did_dict.get("did_pool") or did_dict.get("didPool") or {}
        pool_id = did_pool_dict.get("id") if isinstance(did_pool_dict, dict) else None

    pool_meta = pool_map.get(pool_id or "", {})
    return pool_meta.get("provider", ""), pool_meta.get("comments", "")


def build_rows(dids: List[Any], pool_map: Dict[str, Dict[str, str]]) -> List[List[str]]:
    rows: List[List[str]] = []

    for did_obj in dids:
        did_number = normalize_did_number(did_obj)
        owner_type, assignee = extract_assignee(did_obj)
        provider, comments = extract_pool_metadata(did_obj, pool_map)

        rows.append([
            did_number,
            owner_type,
            assignee,
            provider,
            comments,
        ])

    rows.sort(key=lambda row: row[0])
    return rows


def write_xlsx(rows: List[List[str]], output_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "DIDs"

    ws.append(HEADERS)
    for row in rows:
        ws.append(row)

    header_font = Font(bold=True)
    for col_idx, header in enumerate(HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = header_font
        width = max(len(header) + 2, 18)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    ws.column_dimensions["A"].width = 20
    ws.column_dimensions["B"].width = 20
    ws.column_dimensions["C"].width = 42
    ws.column_dimensions["D"].width = 28
    ws.column_dimensions["E"].width = 60

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:E{max(ws.max_row, 1)}"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export Genesys DID number details to XLSX")
    parser.add_argument(
        "--output-dir",
        default=str(get_output_dir(__file__)),
        help="Output folder for the XLSX file.",
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir)
    api_client, env, _ = authenticate()
    telephony_api = PureCloudPlatformClientV2.TelephonyProvidersEdgeApi(api_client)

    pool_map = get_all_did_pools(telephony_api)
    dids = get_all_dids(telephony_api)
    rows = build_rows(dids, pool_map)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = output_dir / f"did_numbers_{env}_{timestamp}.xlsx"

    write_xlsx(rows, output_path)

    print(f"Wrote XLSX: {output_path}")
    print(f"Rows written: {len(rows)}")


if __name__ == "__main__":
    main()
