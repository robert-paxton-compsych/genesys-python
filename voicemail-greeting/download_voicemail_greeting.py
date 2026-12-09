#!/usr/bin/env python3
"""
Genesys Cloud - Download User Voicemail Greeting

Usage:
    python download_voicemail_greeting.py <email>
    python download_voicemail_greeting.py <email> [--format WAV|MP3]

Arguments:
    email       The Genesys Cloud login (email address) of the user.

Options:
    --format    Audio format for the downloaded greeting (default: WAV).

The script will download the user's current default voicemail greeting and
save it to the output/voicemail-greeting/ directory.

Environment variables (via .env):
    GENESYS_ENV                         dev or prod (default: prod)
    {ENV}_GENESYS_CLOUD_CLIENT_ID
    {ENV}_GENESYS_CLOUD_CLIENT_SECRET
    {ENV}_GENESYS_CLOUD_ENVIRONMENT_HOST
"""

import os
import sys
import argparse
from datetime import datetime
from pathlib import Path

import requests
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

# ---------------------------------------------------------------------------
# Environment setup
# ---------------------------------------------------------------------------
GENESYS_CONFIG = load_genesys_config()
env = GENESYS_CONFIG.env
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "output",
    "voicemail-greeting",
)
os.makedirs(OUTPUT_DIR, exist_ok=True)

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
parser = argparse.ArgumentParser(
    description="Download a Genesys Cloud user's voicemail greeting."
)
parser.add_argument("email", help="The user's Genesys Cloud login (email address).")
parser.add_argument(
    "--format",
    dest="format_id",
    default="WAV",
    choices=["WAV", "MP3"],
    help="Desired audio format for the download (default: WAV).",
)
args = parser.parse_args()

# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
def authenticate():
    """Authenticate with Genesys Cloud and return the API client."""
    print("Authenticating with Genesys Cloud...")
    PureCloudPlatformClientV2.configuration.host = API_HOST
    api_client = (
        PureCloudPlatformClientV2.api_client.ApiClient()
        .get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
    )
    print("Authentication successful.")
    return api_client


# ---------------------------------------------------------------------------
# User lookup
# ---------------------------------------------------------------------------
def find_user_by_email(users_api, email):
    """Return the first Genesys Cloud user whose email matches, or None."""
    criteria = PureCloudPlatformClientV2.UserSearchCriteria()
    criteria.type = "EXACT"
    criteria.fields = ["email"]
    criteria.values = [email]

    search_body = PureCloudPlatformClientV2.UserSearchRequest()
    search_body.query = [criteria]
    try:
        result = users_api.post_users_search(search_body)
    except ApiException as e:
        print(f"ERROR: User search failed: {e}")
        sys.exit(1)

    if result.results:
        return result.results[0]

    print(f"No user found with email: {email}")
    return None


# ---------------------------------------------------------------------------
# Greeting lookup
# ---------------------------------------------------------------------------
def get_voicemail_greeting_id(greetings_api, user_id):
    """
    Return the Greeting object for the user's default VOICEMAIL greeting,
    or None if not set.

    DefaultGreetingList.greetings is a dict keyed by greeting type string
    (e.g. "VOICEMAIL", "STATION", "BUSY", "AWAY").
    """
    try:
        defaults = greetings_api.get_user_greetings_defaults(user_id)
    except ApiException as e:
        print(f"ERROR: Could not fetch default greetings: {e}")
        sys.exit(1)

    if not defaults.greetings:
        return None

    voicemail = defaults.greetings.get("VOICEMAIL")
    if voicemail and voicemail.id:
        return voicemail

    return None


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------
def download_greeting(greetings_api, greeting, format_id, dest_path):
    """
    Fetch a pre-signed download URL for the greeting and save it to dest_path.
    """
    greeting_id = greeting.id
    owner_type = (getattr(greeting, "owner_type", "") or "").upper()

    print(
        f"Requesting download URL for greeting {greeting_id} "
        f"(owner type: {owner_type or 'UNKNOWN'}, format: {format_id})..."
    )

    # Preferred path: /media works for personal greetings and avoids owner-type
    # mismatches seen on legacy /downloads endpoints.
    media_info = None
    try:
        media_info = greetings_api.api_client.call_api(
            "/api/v2/greetings/{greetingId}/media",
            "GET",
            {"greetingId": greeting_id},
            {"formatId": format_id},
            {"Accept": "application/json"},
            response_type="object",
            auth_settings=["PureCloud OAuth"],
        )
    except ApiException as e:
        print(
            "Warning: direct media endpoint failed; "
            "falling back to legacy download endpoints."
        )
        print(f"Warning detail: {e}")

    endpoint_map = {
        "USER": [
            ("user", greetings_api.get_greeting_users_downloads),
            ("group", greetings_api.get_greeting_groups_downloads),
            ("organization", greetings_api.get_greeting_downloads),
        ],
        "GROUP": [
            ("group", greetings_api.get_greeting_groups_downloads),
            ("organization", greetings_api.get_greeting_downloads),
            ("user", greetings_api.get_greeting_users_downloads),
        ],
        "ORGANIZATION": [
            ("organization", greetings_api.get_greeting_downloads),
            ("group", greetings_api.get_greeting_groups_downloads),
            ("user", greetings_api.get_greeting_users_downloads),
        ],
    }
    attempts = endpoint_map.get(
        owner_type,
        [
            ("user", greetings_api.get_greeting_users_downloads),
            ("group", greetings_api.get_greeting_groups_downloads),
            ("organization", greetings_api.get_greeting_downloads),
        ],
    )

    last_error = None
    if not media_info:
        for endpoint_name, endpoint_fn in attempts:
            try:
                media_info = endpoint_fn(greeting_id, format_id=format_id)
                break
            except ApiException as e:
                last_error = e
                body_text = (getattr(e, "body", "") or "").lower()
                if e.status == 403 and "does not match greeting type for greeting" in body_text:
                    print(
                        f"Warning: greeting {greeting_id} is not compatible with "
                        f"the {endpoint_name} download endpoint. Retrying..."
                    )
                    continue
                print(f"ERROR: Could not get download URL: {e}")
                sys.exit(1)

    if not media_info:
        print(f"ERROR: Could not get download URL: {last_error}")
        sys.exit(1)

    if isinstance(media_info, dict):
        download_url = media_info.get("mediaFileUri") or media_info.get("media_file_uri")
    else:
        download_url = getattr(media_info, "media_file_uri", None)

    if not download_url:
        print("ERROR: API returned no media_file_uri. The greeting may be TTS-only or have no audio file.")
        sys.exit(1)

    print(f"Downloading from: {download_url}")
    response = requests.get(download_url, stream=True, timeout=60)
    response.raise_for_status()

    with open(dest_path, "wb") as f:
        for chunk in response.iter_content(chunk_size=8192):
            f.write(chunk)

    print(f"Saved to: {dest_path}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    api_client = authenticate()

    users_api = PureCloudPlatformClientV2.UsersApi(api_client)
    greetings_api = PureCloudPlatformClientV2.GreetingsApi(api_client)

    # 1. Find the user
    print(f"\nLooking up user: {args.email}")
    user = find_user_by_email(users_api, args.email)
    if not user:
        sys.exit(1)

    display_name = getattr(user, "name", args.email)
    print(f"Found user: {display_name} (ID: {user.id})")

    # 2. Find voicemail greeting from their defaults
    print("Fetching default greeting list...")
    greeting = get_voicemail_greeting_id(greetings_api, user.id)

    if not greeting:
        print(
            "This user has no custom default voicemail greeting set "
            "(they are using the system/organisation default)."
        )
        sys.exit(0)

    print(
        "Voicemail greeting ID: "
        f"{greeting.id} (owner type: {getattr(greeting, 'owner_type', 'UNKNOWN')})"
    )

    # 3. Build output filename and download
    safe_name = args.email.replace("@", "_at_").replace(".", "_")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    ext = args.format_id.lower()
    filename = f"voicemail_{safe_name}_{timestamp}.{ext}"
    dest_path = os.path.join(OUTPUT_DIR, filename)

    download_greeting(greetings_api, greeting, args.format_id, dest_path)
    print("\nDone.")


if __name__ == "__main__":
    main()
