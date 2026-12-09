#!/usr/bin/env python3
"""
Genesys Cloud External Contacts Export Script

Exports all External Contacts to an XLSX file with columns:
Last Name, First Name, Work Phone.

Requirements:
    - PureCloudPlatformClientV2 SDK
    - pandas
    - openpyxl
    - Valid Genesys Cloud OAuth credentials
"""

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import pandas as pd
from datetime import datetime
import sys
import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config(echo_environment=False)
env = GENESYS_CONFIG.env

# --- Configuration ---
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host
OUTPUT_FILE = f"external_contacts_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

print(f"Using Genesys Cloud environment: {env.upper()}")


def authenticate_genesys_cloud():
    """Authenticates with Genesys Cloud and returns API client."""
    try:
        print("Authenticating with Genesys Cloud...")
        PureCloudPlatformClientV2.configuration.host = API_HOST
        api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        print("Authentication successful.")
        return api_client
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error during authentication: {e}")
        sys.exit(1)


def get_all_external_contacts(api_client):
    """Retrieves all external contacts from Genesys Cloud."""
    try:
        contacts_api = PureCloudPlatformClientV2.ExternalContactsApi(api_client)
        all_contacts = []
        page_size = 100
        page_number = 1

        print("Retrieving external contacts...")

        while True:
            response = contacts_api.get_externalcontacts_contacts(page_size=page_size, page_number=page_number)

            if response.entities:
                all_contacts.extend(response.entities)
                print(f"  Retrieved {len(all_contacts)} contacts so far...")

            if response.page_count and page_number < response.page_count:
                page_number += 1
            else:
                break

        print(f"Total external contacts retrieved: {len(all_contacts)}")
        return all_contacts

    except ApiException as e:
        print(f"Error retrieving external contacts: {e}")
        sys.exit(1)


def extract_work_phone(contact):
    """Extracts the work phone number from a contact."""
    if contact.work_phone and contact.work_phone.display:
        return contact.work_phone.display
    if contact.work_phone and contact.work_phone.e164:
        return contact.work_phone.e164
    return ""


def export_to_xlsx(contacts):
    """Exports contacts to an XLSX file."""
    rows = []
    for contact in contacts:
        rows.append({
            "Last Name": contact.last_name or "",
            "First Name": contact.first_name or "",
            "Work Phone": extract_work_phone(contact),
        })

    df = pd.DataFrame(rows, columns=["Last Name", "First Name", "Work Phone"])
    df.sort_values(by=["Last Name", "First Name"], inplace=True, ignore_index=True)

    output_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "output", OUTPUT_FILE)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    df.to_excel(output_path, index=False, engine="openpyxl")
    print(f"Exported {len(df)} contacts to: {output_path}")


def main():
    api_client = authenticate_genesys_cloud()
    contacts = get_all_external_contacts(api_client)
    export_to_xlsx(contacts)


if __name__ == "__main__":
    main()
