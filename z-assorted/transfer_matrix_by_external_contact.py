#!/usr/bin/env python3
"""
Genesys Cloud: External Contact Transfer Matrix

For a given date range, queries conversations that were routed to agents
via the Corporate_Operators skill (i.e. calls distributed BECAUSE of that
skill), identifies transfers to External Contacts, and outputs an XLSX with:
  - Column A: External Contact name in [Last Name, First Name] format
  - Columns B+: One column per day (start → end), with transfer counts

Usage:
    python transfer_matrix_by_external_contact.py <start_date> <end_date>

Examples:
    python transfer_matrix_by_external_contact.py 2026-07-01 2026-07-15

Requirements:
    - PureCloudPlatformClientV2 SDK
    - pandas, openpyxl
    - Valid Genesys Cloud OAuth credentials
"""

import sys
import os
import argparse
import time
import random
from datetime import datetime, timezone, timedelta
from collections import defaultdict
from pathlib import Path

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import pandas as pd
import requests
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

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

ANALYTICS_PAGE_SIZE = 100
SKILL_NAME = "Corporate_Operators"

# Retry configuration for transient network errors
MAX_RETRIES = 5
BASE_BACKOFF_SECS = 2.0
MAX_BACKOFF_SECS = 60.0

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUT_DIR = str(get_output_dir(__file__))

# Friendly name overrides keyed by DN (digits only, no tel: prefix)
DESTINATION_ALIASES = {
    "+16101953112": "Directly to Retail IVR",
    "+16101953113": "Directly to IM IVR",
    "+16101953114": "Directly to Group DI IVR",
    "+16101953115": "Directly to Dental IVR",
    "+16101953116": "Directly to Broker IVR",
}


def authenticate():
    """Authenticates with Genesys Cloud and returns an API client."""
    PureCloudPlatformClientV2.configuration.host = API_HOST
    try:
        api_client = (
            PureCloudPlatformClientV2.api_client.ApiClient()
            .get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        )
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)
    print(f"Authentication successful (host: {API_HOST})")
    return api_client


def get_skill_id(api_client, skill_name):
    """Looks up the routing skill ID by name."""
    routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)
    response = routing_api.get_routing_skills(name=skill_name)
    if response.entities:
        for skill in response.entities:
            if skill.name == skill_name:
                print(f"Found skill '{skill_name}' → {skill.id}")
                return skill.id
    print(f"ERROR: Skill '{skill_name}' not found.")
    sys.exit(1)


def fetch_conversations_for_day(http_session, token, date_str, skill_id):
    """
    Queries analytics for all conversations on a given date that were
    routed/distributed to an agent because of the specified skill.

    Uses a direct requests call to avoid SDK enum validation replacing the
    dimension value with 'outdated_sdk_version'.
    """
    start_dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end_dt = start_dt + timedelta(days=1)

    interval = (
        f"{start_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}/"
        f"{end_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
    )

    url = f"{API_HOST}/api/v2/analytics/conversations/details/query"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }

    all_conversations = []
    page_number = 1

    while True:
        body = {
            "interval": interval,
            "order": "asc",
            "orderBy": "conversationStart",
            "paging": {
                "pageSize": ANALYTICS_PAGE_SIZE,
                "pageNumber": page_number,
            },
            "segmentFilters": [
                {
                    "type": "and",
                    "clauses": [
                        {
                            "type": "or",
                            "predicates": [
                                {
                                    "type": "dimension",
                                    "dimension": "requestedRoutingSkillId",
                                    "operator": "matches",
                                    "value": skill_id,
                                }
                            ],
                        }
                    ],
                }
            ],
        }

        # Retry with exponential backoff for transient errors
        resp = None
        for attempt in range(MAX_RETRIES + 1):
            try:
                resp = http_session.post(url, json=body, headers=headers)
                if resp.status_code == 429:  # rate limited
                    backoff = min(BASE_BACKOFF_SECS * (2 ** attempt), MAX_BACKOFF_SECS)
                    jitter = random.uniform(0, backoff * 0.3)
                    print(f"    Rate limited, retrying in {backoff + jitter:.1f}s...")
                    time.sleep(backoff + jitter)
                    continue
                break  # success or non-retryable HTTP error
            except requests.exceptions.ConnectionError as e:
                if attempt < MAX_RETRIES:
                    backoff = min(BASE_BACKOFF_SECS * (2 ** attempt), MAX_BACKOFF_SECS)
                    jitter = random.uniform(0, backoff * 0.3)
                    print(f"    Connection error, retrying in {backoff + jitter:.1f}s... ({e.__class__.__name__})")
                    time.sleep(backoff + jitter)
                    continue
                print(f"  Connection failed after {MAX_RETRIES} retries for {date_str} page {page_number}: {e}")
                return all_conversations

        if resp is None or resp.status_code != 200:
            status = resp.status_code if resp else "no response"
            text = resp.text[:200] if resp else ""
            print(f"  Error fetching page {page_number} for {date_str}: ({status}) {text}")
            break

        data = resp.json()
        batch = data.get("conversations", []) or []
        all_conversations.extend(batch)

        if len(batch) < ANALYTICS_PAGE_SIZE:
            break
        page_number += 1

    return all_conversations


def extract_transfer_targets(conversation, skill_id):
    """
    Identifies external contacts that the Corporate_Operators agent transferred to.

    Logic:
      1. Find the agent participant whose segments have requestedRoutingSkillIds
         containing our skill and disconnectType == 'transfer'.
      2. The next 'customer' participant (by position) after that agent with an
         externalContactId is the transfer target.

    Returns a list of (externalContactId, participantName, dnis) tuples.
    """
    participants = conversation.get("participants", []) or []

    # Find the first customer (inbound caller) to exclude
    first_customer_ext_id = None
    for p in participants:
        if p.get("purpose") == "customer" and p.get("externalContactId"):
            first_customer_ext_id = p.get("externalContactId")
            break

    targets = []

    for i, p in enumerate(participants):
        if p.get("purpose") != "agent":
            continue

        # Check if this agent was routed via our skill and transferred
        is_skill_agent = False
        did_transfer = False
        for sess in p.get("sessions", []):
            for seg in sess.get("segments", []):
                req_skills = seg.get("requestedRoutingSkillIds", []) or []
                if skill_id in req_skills:
                    is_skill_agent = True
                if seg.get("disconnectType") == "transfer":
                    did_transfer = True

        if not (is_skill_agent and did_transfer):
            continue

        # Find the next customer participant after this agent
        for j in range(i + 1, len(participants)):
            np = participants[j]
            if np.get("purpose") == "customer":
                ext_id = np.get("externalContactId")
                pname = np.get("participantName", "")
                # Extract sessionDnis (IVR-specific number); fall back to dnis
                dn = ""
                for sess in np.get("sessions", []):
                    raw_session = sess.get("sessionDnis", "") or ""
                    raw_dnis = sess.get("dnis", "") or ""
                    if raw_session:
                        dn = raw_session.replace("tel:", "")
                    elif raw_dnis:
                        dn = raw_dnis.replace("tel:", "")
                    if dn:
                        break
                if ext_id and ext_id != first_customer_ext_id:
                    targets.append((ext_id, pname, dn))
                break  # only the immediate next customer

    return targets


def main():
    parser = argparse.ArgumentParser(
        description="Export transfer-to-External-Contact matrix for Corporate Operators skill."
    )
    parser.add_argument("start_date", help="Start date (YYYY-MM-DD)")
    parser.add_argument("end_date", help="End date (YYYY-MM-DD)")
    args = parser.parse_args()

    # Validate dates
    try:
        start = datetime.strptime(args.start_date, "%Y-%m-%d")
        end = datetime.strptime(args.end_date, "%Y-%m-%d")
    except ValueError:
        print("ERROR: Dates must be in YYYY-MM-DD format.")
        sys.exit(1)

    if end < start:
        print("ERROR: End date must be on or after start date.")
        sys.exit(1)

    # Build list of date strings (weekdays only — Corporate Operators closed weekends)
    num_days = (end - start).days + 1
    date_list = [
        (start + timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(num_days)
        if (start + timedelta(days=i)).weekday() < 5  # Mon=0 … Fri=4
    ]
    print(f"Date range: {args.start_date} to {args.end_date} ({len(date_list)} weekdays)")

    api_client = authenticate()

    # Look up skill ID
    skill_id = get_skill_id(api_client, SKILL_NAME)

    # Persistent HTTP session for connection reuse
    http_session = requests.Session()
    token = api_client.access_token

    # Collect raw transfer data: list of (ext_id, pname, dn, date_str)
    raw_transfers = []

    for date_str in date_list:
        print(f"\nProcessing {date_str}...")
        conversations = fetch_conversations_for_day(http_session, token, date_str, skill_id)
        print(f"  {len(conversations)} conversations found")

        day_transfers = 0
        for conv in conversations:
            targets = extract_transfer_targets(conv, skill_id)
            for ext_id, pname, dn in targets:
                if not dn:
                    continue
                raw_transfers.append((ext_id, pname, dn, date_str))
                day_transfers += 1

        print(f"  {day_transfers} transfers to external contacts")

    if not raw_transfers:
        print("\nNo transfers to external contacts found in the date range.")
        sys.exit(0)

    # --- Classify transfers ---
    # Look up all unique external contact IDs to find named ones (class 2)
    unique_ext_ids = set(t[0] for t in raw_transfers)
    print(f"\nResolving {len(unique_ext_ids)} external contact IDs...")
    contacts_api = PureCloudPlatformClientV2.ExternalContactsApi(api_client)
    named_contacts = {}  # {ext_id: "LastName,FirstName"} for class 2 contacts

    for ext_id in unique_ext_ids:
        try:
            contact = contacts_api.get_externalcontacts_contact(ext_id)
            last_name = getattr(contact, "last_name", "") or ""
            first_name = getattr(contact, "first_name", "") or ""
            if last_name or first_name:
                named_contacts[ext_id] = f"{last_name},{first_name}"
        except ApiException:
            pass

    print(f"  {len(named_contacts)} named External Contacts (class 2)")

    # Build matrix with hybrid grouping:
    #   Class 2 (named contact): key = ext_id
    #   Class 1 & 3 (unnamed):   key = DN
    matrix = defaultdict(lambda: defaultdict(int))
    row_meta = {}  # {key: {"destination": name, "dn": number}}

    for ext_id, pname, dn, date_str in raw_transfers:
        if ext_id in named_contacts:
            # Class 2: group by external contact ID
            key = f"contact:{ext_id}"
            matrix[key][date_str] += 1
            if key not in row_meta:
                row_meta[key] = {"destination": named_contacts[ext_id], "dn": dn}
        else:
            # Class 1 or 3: group by DN
            key = f"dn:{dn}"
            matrix[key][date_str] += 1
            if key not in row_meta:
                display = DESTINATION_ALIASES.get(dn, pname or dn)
                row_meta[key] = {"destination": display, "dn": dn}

    # Build DataFrame
    rows = []
    for key in sorted(row_meta.keys(), key=lambda k: row_meta[k]["destination"]):
        meta = row_meta[key]
        day_values = [matrix[key].get(d, 0) for d in date_list]
        row = {"Destination": meta["destination"], "DN": meta["dn"],
               "Interval Total": sum(day_values)}
        for date_str, val in zip(date_list, day_values):
            row[date_str] = val
        rows.append(row)

    df = pd.DataFrame(rows)

    # Write XLSX with formatting
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    output_file = os.path.join(
        OUTPUT_DIR,
        f"transfer_matrix_{args.start_date}_to_{args.end_date}.xlsx",
    )
    with pd.ExcelWriter(output_file, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Transfer Matrix")
        ws = writer.sheets["Transfer Matrix"]

        # Freeze top row (header)
        ws.freeze_panes = "A2"

        # Bold header row
        bold_font = Font(bold=True)
        for cell in ws[1]:
            cell.font = bold_font

        # Auto-filters on all columns
        ws.auto_filter.ref = ws.dimensions

        # Force DN column (B) to text format so '+' prefix is preserved
        from openpyxl.styles.numbers import FORMAT_TEXT
        for row_idx in range(2, ws.max_row + 1):
            ws.cell(row=row_idx, column=2).number_format = FORMAT_TEXT

        # Center-align Interval Total column and all date columns (col 3 onward)
        center = Alignment(horizontal="center")
        for col_idx in range(3, ws.max_column + 1):
            for row_idx in range(1, ws.max_row + 1):
                ws.cell(row=row_idx, column=col_idx).alignment = center

        # Auto-set column widths
        for col_idx in range(1, ws.max_column + 1):
            max_len = 0
            col_letter = get_column_letter(col_idx)
            for row_idx in range(1, ws.max_row + 1):
                val = ws.cell(row=row_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, len(str(val)))
            ws.column_dimensions[col_letter].width = max_len + 3

    print(f"\nOutput written to: {output_file}")
    print(f"  {len(rows)} destinations × {len(date_list)} weekdays")


if __name__ == "__main__":
    main()
