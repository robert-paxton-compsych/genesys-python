#!/usr/bin/env python3
"""
Debug script: Inspect recording object fields for a sample conversation.
Usage: python debug_recording_fields.py <conversation_id>
"""

import sys
import os
import json
from datetime import datetime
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


def main():
    if len(sys.argv) < 2:
        print("Usage: python debug_recording_fields.py <conversation_id>")
        sys.exit(1)

    conversation_id = sys.argv[1]

    PureCloudPlatformClientV2.configuration.host = API_HOST
    try:
        api_client = (
            PureCloudPlatformClientV2.api_client.ApiClient()
            .get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        )
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)

    recording_api = PureCloudPlatformClientV2.RecordingApi(api_client)

    print(f"Fetching recordings for conversation: {conversation_id}\n")

    try:
        recordings = recording_api.get_conversation_recordings(conversation_id)
    except ApiException as e:
        print(f"Error fetching recordings: {e}")
        sys.exit(1)

    if not recordings:
        print("No recordings found for this conversation.")
        sys.exit(0)

    print(f"Found {len(recordings)} recording(s):\n")

    for i, rec in enumerate(recordings, 1):
        print(f"{'='*60}")
        print(f"Recording #{i}")
        print(f"{'='*60}")

        # Get all attributes that aren't private/callable
        attrs = [a for a in dir(rec) if not a.startswith('_') and not callable(getattr(rec, a, None))]

        for attr in sorted(attrs):
            value = getattr(rec, attr, None)
            # Skip None values and empty strings for cleaner output
            if value is None or value == '':
                continue
            # Format datetime objects
            if isinstance(value, datetime):
                value = value.isoformat()
            # Truncate long values
            value_str = str(value)
            if len(value_str) > 100:
                value_str = value_str[:100] + '...'
            print(f"  {attr}: {value_str}")

        print()

    # Also try to get recording metadata via different endpoint
    print(f"{'='*60}")
    print("Attempting get_conversation_recording for first recording...")
    print(f"{'='*60}")

    try:
        first_rec_id = recordings[0].id
        detailed_rec = recording_api.get_conversation_recording(
            conversation_id, first_rec_id
        )
        print(f"\nDetailed recording fields for {first_rec_id}:\n")

        attrs = [a for a in dir(detailed_rec) if not a.startswith('_') and not callable(getattr(detailed_rec, a, None))]
        for attr in sorted(attrs):
            value = getattr(detailed_rec, attr, None)
            if value is None or value == '':
                continue
            if isinstance(value, datetime):
                value = value.isoformat()
            value_str = str(value)
            if len(value_str) > 100:
                value_str = value_str[:100] + '...'
            print(f"  {attr}: {value_str}")
    except ApiException as e:
        print(f"Error: {e}")


if __name__ == '__main__':
    main()
