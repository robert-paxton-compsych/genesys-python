#!/usr/bin/env python3
"""Export Genesys Cloud External Trunk information to XLSX.

This export includes:
- External trunk entity fields
- Linked trunk base setting fields
- Dynamic trunk base properties (excluding sensitive secret-like keys)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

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

# Keep this focused: redact obvious secret-bearing keys from dynamic property export.
SENSITIVE_KEY_PATTERN = re.compile(r"password|secret|token", re.IGNORECASE)

TRUNK_COLUMNS = [
    "Trunk Name",
    "Trunk ID",
    "Description",
    "Enabled",
    "In Service",
    "State",
    "Connected Status",
    "IP Status",
    "Options Status",
    "Options Enabled Status",
    "Registers Status",
    "Registers Enabled Status",
    "Family",
    "Trunk Type",
    "Version",
    "Date Created",
    "Date Modified",
    "Division ID",
    "Division Name",
    "Edge ID",
    "Edge Name",
    "Edge Group ID",
    "Edge Group Name",
    "Logical Interface ID",
    "Logical Interface Name",
    "Proxy Address List",
    "Trunk Base ID",
    "Trunk Base Name",
    "Trunk Metabase ID",
    "Trunk Metabase Name",
]

TRUNK_BASE_COLUMNS = [
    "Trunk Base Managed",
    "Trunk Base State",
    "Trunk Base Version",
    "Trunk Base Date Created",
    "Trunk Base Date Modified",
    "Trunk Base Description",
    "Trunk Base Division ID",
    "Trunk Base Division Name",
    "Trunk Base Site ID",
    "Trunk Base Site Name",
    "Trunk Base Inbound Site ID",
    "Trunk Base Inbound Site Name",
    "Trunk Base Trunk Type",
    "Trunk Base Metabase ID",
    "Trunk Base Metabase Name",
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


def normalize_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=True, sort_keys=True, default=str)
    return str(value)


def safe_get(obj: Dict[str, Any], *path: str) -> Any:
    current: Any = obj
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
        if current is None:
            return None
    return current


def is_sensitive_property_key(key: str) -> bool:
    return bool(SENSITIVE_KEY_PATTERN.search(key))


def get_all_external_trunks(telephony_api) -> List[Dict[str, Any]]:
    trunks: List[Dict[str, Any]] = []
    page_number = 1

    while True:
        page = api_call_with_retry(
            telephony_api.get_telephony_providers_edges_trunks,
            page_size=PAGE_SIZE,
            page_number=page_number,
            trunk_type="EXTERNAL",
        )
        entities = page.entities or []
        if not entities:
            break

        for trunk in entities:
            trunks.append(trunk.to_dict() if hasattr(trunk, "to_dict") else {})

        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    trunks.sort(key=lambda t: (str(t.get("name") or "")).casefold())
    print(f"Retrieved {len(trunks)} external trunks")
    return trunks


def get_trunk_base_ids(trunks: List[Dict[str, Any]]) -> List[str]:
    ids: Set[str] = set()
    for trunk in trunks:
        trunk_base_id = safe_get(trunk, "trunk_base", "id")
        if trunk_base_id:
            ids.add(str(trunk_base_id))
    return sorted(ids)


def get_trunk_base_settings(telephony_api, trunk_base_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    settings_by_id: Dict[str, Dict[str, Any]] = {}

    for index, trunk_base_id in enumerate(trunk_base_ids, start=1):
        try:
            setting = api_call_with_retry(
                telephony_api.get_telephony_providers_edges_trunkbasesetting,
                trunk_base_id,
            )
            settings_by_id[trunk_base_id] = setting.to_dict() if hasattr(setting, "to_dict") else {}
        except ApiException as exc:
            print(f"  Warning: could not retrieve trunk base {trunk_base_id}: HTTP {exc.status}")
            settings_by_id[trunk_base_id] = {}

        if index % 25 == 0 or index == len(trunk_base_ids):
            print(f"  Retrieved trunk base settings: {index}/{len(trunk_base_ids)}")

    return settings_by_id


def collect_dynamic_property_columns(trunk_base_settings: Dict[str, Dict[str, Any]]) -> List[str]:
    keys: Set[str] = set()

    for setting in trunk_base_settings.values():
        properties = setting.get("properties") if isinstance(setting, dict) else None
        if not isinstance(properties, dict):
            continue

        for key in properties.keys():
            if not is_sensitive_property_key(str(key)):
                keys.add(str(key))

    return sorted(keys)


def build_row(
    trunk: Dict[str, Any],
    trunk_base_setting: Dict[str, Any],
    dynamic_property_columns: List[str],
) -> List[str]:
    trunk_cells = [
        normalize_value(trunk.get("name")),
        normalize_value(trunk.get("id")),
        normalize_value(trunk.get("description")),
        normalize_value(trunk.get("enabled")),
        normalize_value(trunk.get("in_service")),
        normalize_value(trunk.get("state")),
        normalize_value(trunk.get("connected_status")),
        normalize_value(trunk.get("ip_status")),
        normalize_value(trunk.get("options_status")),
        normalize_value(trunk.get("options_enabled_status")),
        normalize_value(trunk.get("registers_status")),
        normalize_value(trunk.get("registers_enabled_status")),
        normalize_value(trunk.get("family")),
        normalize_value(trunk.get("trunk_type")),
        normalize_value(trunk.get("version")),
        normalize_value(trunk.get("date_created")),
        normalize_value(trunk.get("date_modified")),
        normalize_value(safe_get(trunk, "division", "id")),
        normalize_value(safe_get(trunk, "division", "name")),
        normalize_value(safe_get(trunk, "edge", "id")),
        normalize_value(safe_get(trunk, "edge", "name")),
        normalize_value(safe_get(trunk, "edge_group", "id")),
        normalize_value(safe_get(trunk, "edge_group", "name")),
        normalize_value(safe_get(trunk, "logical_interface", "id")),
        normalize_value(safe_get(trunk, "logical_interface", "name")),
        normalize_value(trunk.get("proxy_address_list")),
        normalize_value(safe_get(trunk, "trunk_base", "id")),
        normalize_value(safe_get(trunk, "trunk_base", "name")),
        normalize_value(safe_get(trunk, "trunk_metabase", "id")),
        normalize_value(safe_get(trunk, "trunk_metabase", "name")),
    ]

    trunk_base_cells = [
        normalize_value(trunk_base_setting.get("managed")),
        normalize_value(trunk_base_setting.get("state")),
        normalize_value(trunk_base_setting.get("version")),
        normalize_value(trunk_base_setting.get("date_created")),
        normalize_value(trunk_base_setting.get("date_modified")),
        normalize_value(trunk_base_setting.get("description")),
        normalize_value(safe_get(trunk_base_setting, "division", "id")),
        normalize_value(safe_get(trunk_base_setting, "division", "name")),
        normalize_value(safe_get(trunk_base_setting, "site", "id")),
        normalize_value(safe_get(trunk_base_setting, "site", "name")),
        normalize_value(safe_get(trunk_base_setting, "inbound_site", "id")),
        normalize_value(safe_get(trunk_base_setting, "inbound_site", "name")),
        normalize_value(trunk_base_setting.get("trunk_type")),
        normalize_value(safe_get(trunk_base_setting, "trunk_metabase", "id")),
        normalize_value(safe_get(trunk_base_setting, "trunk_metabase", "name")),
    ]

    properties = trunk_base_setting.get("properties")
    if not isinstance(properties, dict):
        properties = {}

    dynamic_cells = [
        normalize_value(properties.get(key))
        for key in dynamic_property_columns
    ]

    return trunk_cells + trunk_base_cells + dynamic_cells


def write_xlsx(
    rows: List[List[str]],
    output_path: Path,
    dynamic_property_columns: List[str],
) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "ExternalTrunks"

    headers = TRUNK_COLUMNS + TRUNK_BASE_COLUMNS + dynamic_property_columns
    ws.append(headers)

    for row in rows:
        ws.append(row)

    bold = Font(bold=True)
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx)
        cell.font = bold

        width = min(max(len(header) + 2, 14), 60)
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(ws.max_row, 1)}"

    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(output_path)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export Genesys External Trunk details to XLSX")
    parser.add_argument(
        "--output-dir",
        default=str(get_output_dir(__file__)),
        help="Output folder for the XLSX file.",
    )
    args = parser.parse_args()

    output_dir = Path(args.output_dir)

    api_client, env, _ = authenticate()
    telephony_api = PureCloudPlatformClientV2.TelephonyProvidersEdgeApi(api_client)

    trunks = get_all_external_trunks(telephony_api)
    trunk_base_ids = get_trunk_base_ids(trunks)
    trunk_base_settings = get_trunk_base_settings(telephony_api, trunk_base_ids)

    dynamic_property_columns = collect_dynamic_property_columns(trunk_base_settings)

    rows: List[List[str]] = []
    for trunk in trunks:
        trunk_base_id = str(safe_get(trunk, "trunk_base", "id") or "")
        trunk_base_setting = trunk_base_settings.get(trunk_base_id, {})
        rows.append(build_row(trunk, trunk_base_setting, dynamic_property_columns))

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = output_dir / f"external_trunks_{env}_{timestamp}.xlsx"

    write_xlsx(rows, output_path, dynamic_property_columns)

    print(f"Wrote XLSX: {output_path}")
    print(f"Rows written: {len(rows)}")
    print(f"Distinct trunk bases: {len(trunk_base_ids)}")
    print(f"Dynamic property columns: {len(dynamic_property_columns)}")


if __name__ == "__main__":
    main()
