#!/usr/bin/env python3
"""
Genesys Cloud Conversation Summary & Analytics Viewer

Retrieves and displays the AI-generated summary and analytics details for
a given conversation. Outputs both sections as JSON.

Usage:
    python get_conversation_summary.py <conversation_id>

Examples:
    python get_conversation_summary.py abc123-def456-ghi789

Requirements:
    - PureCloudPlatformClientV2 SDK
    - Valid Genesys Cloud OAuth credentials
"""

import sys
import argparse
import json
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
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

print(f"Using Genesys Cloud environment: {env.upper()}")


def authenticate_genesys_cloud():
    """Authenticates with Genesys Cloud and returns an API client."""
    try:
        print("Authenticating with Genesys Cloud...")
        PureCloudPlatformClientV2.configuration.host = API_HOST
        api_client = PureCloudPlatformClientV2.api_client.ApiClient() \
            .get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        print("Authentication successful.")
        return api_client
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error during authentication: {e}")
        sys.exit(1)


def to_dict_safe(response):
    """Convert an SDK response object to a dict."""
    if hasattr(response, 'to_dict'):
        return response.to_dict()
    return str(response)


def main():
    parser = argparse.ArgumentParser(
        description="Retrieve the AI-generated summary and analytics for a Genesys Cloud conversation."
    )
    parser.add_argument("conversation_id", help="The Conversation ID to look up.")
    args = parser.parse_args()

    api_client = authenticate_genesys_cloud()
    conversations_api = PureCloudPlatformClientV2.ConversationsApi(api_client)
    analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)

    output = {}

    # Output directory
    script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    output_dir = os.path.join(script_dir, 'output')
    os.makedirs(output_dir, exist_ok=True)

    # --- Conversation Summary ---
    try:
        print(f"Retrieving summary for conversation: {args.conversation_id}")
        summary_response = conversations_api.get_conversation_summaries(args.conversation_id)
        output["summary"] = to_dict_safe(summary_response)
    except ApiException as e:
        if e.status == 404:
            print(f"No summary found for conversation {args.conversation_id}.")
        else:
            print(f"Summary API error ({e.status}): {e.body}")
        output["summary"] = None

    # --- Analytics Details ---
    try:
        print(f"Retrieving analytics for conversation: {args.conversation_id}")
        analytics_response = analytics_api.get_analytics_conversation_details(args.conversation_id)
        output["analytics"] = to_dict_safe(analytics_response)
    except ApiException as e:
        if e.status == 404:
            print(f"No analytics found for conversation {args.conversation_id}.")
        else:
            print(f"Analytics API error ({e.status}): {e.body}")
        output["analytics"] = None

    if not output["summary"] and not output["analytics"]:
        print("No data found for the given conversation ID.")
        sys.exit(1)

    # Write output files
    connid = args.conversation_id

    if output["summary"]:
        summary_path = os.path.join(output_dir, f"{connid}-summary.json")
        with open(summary_path, 'w', encoding='utf-8') as f:
            json.dump(output["summary"], f, indent=2, default=str)
        print(f"Summary written to: {summary_path}")

    if output["analytics"]:
        analytics_path = os.path.join(output_dir, f"{connid}-analytics.json")
        with open(analytics_path, 'w', encoding='utf-8') as f:
            json.dump(output["analytics"], f, indent=2, default=str)
        print(f"Analytics written to: {analytics_path}")


if __name__ == "__main__":
    main()
