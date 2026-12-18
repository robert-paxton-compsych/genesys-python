#!/usr/bin/env python3
"""Export inbound numbers (DID/TFN) that are assigned to an inbound call route.

Source: Architect IVR configurations (Admin > Routing > Call Routing), which hold
the list of numbers (DNIS) for each call route.

Columns:
- A: DID/TFN number
- B: Call Route (IVR configuration name)
- C: Call Flow (the route's open-hours flow)
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, List, Tuple

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from openpyxl import Workbook
from openpyxl.styles import Font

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

HEADERS = ["DID/TFN Number", "Call Route", "Call Flow"]


def api_call_with_retry(func, *args, **kwargs):
    for attempt in range(MAX_RETRIES + 1):
        try:
            return func(*args, **kwargs)
        except ApiException as exc:
            if exc.status in (429, 502, 503, 504) and attempt < MAX_RETRIES:
                delay = min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)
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

    print(f"Authentication successful (env: {cfg.env}, host: {cfg.api_host})")
    return api_client, cfg.env


def get_all_call_routes(architect_api) -> List[Any]:
    routes: List[Any] = []
    page_number = 1

    while True:
        result = api_call_with_retry(
            architect_api.get_architect_ivrs,
            page_number=page_number,
            page_size=PAGE_SIZE,
        )
        entities = result.entities or []
        routes.extend(entities)

        page_count = getattr(result, "page_count", None)
        if not entities or len(entities) < PAGE_SIZE or (page_count and page_number >= page_count):
            break
        page_number += 1

    print(f"Retrieved {len(routes)} call routes")
    return routes


def build_rows(routes: List[Any]) -> List[Tuple[str, str, str]]:
    rows: List[Tuple[str, str, str]] = []

    for route in routes:
        flow = getattr(route, "open_hours_flow", None)
        flow_name = (getattr(flow, "name", None) or getattr(flow, "id", None) or "") if flow else ""
        route_name = getattr(route, "name", None) or getattr(route, "id", "") or ""

        for number in getattr(route, "dnis", None) or []:
            if number:
                rows.append((str(number), str(route_name), str(flow_name)))

    rows.sort(key=lambda r: (r[0], r[1]))
    return rows


def write_xlsx(rows: List[Tuple[str, str, str]], output_path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Inbound Numbers"

    ws.append(HEADERS)
    for row in rows:
        ws.append(list(row))

    for col_idx in range(1, len(HEADERS) + 1):
        ws.cell(row=1, column=col_idx).font = Font(bold=True)

    # Keep numbers as text so Excel doesn't mangle the leading "+".
    for row in ws.iter_rows(min_row=2, max_col=1):
        row[0].number_format = "@"

    ws.column_dimensions["A"].width = 20
    ws.column_dimensions["B"].width = 45
    ws.column_dimensions["C"].width = 45
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:C{max(ws.max_row, 1)}"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export inbound numbers assigned to call routes, with route and flow, to XLSX"
    )
    parser.add_argument(
        "--output-dir",
        default=str(get_output_dir(__file__)),
        help="Output folder for the XLSX file.",
    )
    args = parser.parse_args()

    api_client, env = authenticate()
    architect_api = PureCloudPlatformClientV2.ArchitectApi(api_client)

    routes = get_all_call_routes(architect_api)
    rows = build_rows(routes)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = Path(args.output_dir) / f"did_call_routes_{env}_{timestamp}.xlsx"
    write_xlsx(rows, output_path)

    print(f"Wrote XLSX: {output_path}")
    print(f"Rows written: {len(rows)}")


if __name__ == "__main__":
    main()
