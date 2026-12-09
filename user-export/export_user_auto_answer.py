#!/usr/bin/env python3
"""
Export each user's current ACD auto-answer setting to CSV.

Input:  .txt file, one user email address per line.
Output: .csv file with columns: Email, Auto-Answer.

Usage:
    python export_user_auto_answer.py <input_file.txt>
"""

import os
import sys
import csv
from datetime import datetime
from pathlib import Path

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_default_input_file

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config(echo_environment=False)
env = GENESYS_CONFIG.env
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'output', 'user-auto-answer')
os.makedirs(OUTPUT_DIR, exist_ok=True)

print(f"Using Genesys Cloud environment: {env.upper()}")


def authenticate():
    """Authenticate with Genesys Cloud and return a UsersApi instance."""
    PureCloudPlatformClientV2.configuration.host = API_HOST
    api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
        CLIENT_ID, CLIENT_SECRET
    )
    return PureCloudPlatformClientV2.UsersApi(api_client)


def read_emails(filepath):
    """Read user emails from a text file, one email per line."""
    try:
        with open(filepath, 'r') as f:
            emails = [line.strip() for line in f if line.strip()]
        print(f"Loaded {len(emails)} email(s) from {filepath}")
        return emails
    except FileNotFoundError:
        print(f"Error: File {filepath} not found.")
        return []


def find_user_by_email(users_api, email):
    """Find a user by exact email match. Returns user object or None."""
    try:
        search_criteria = {
            "query": [
                {
                    "fields": ["email"],
                    "value": email,
                    "type": "EXACT"
                }
            ]
        }
        result = users_api.post_users_search(search_criteria)
        if result.results:
            return result.results[0]
        return None
    except ApiException as e:
        print(f"  Error searching for user: {e}")
        return None


def get_auto_answer(users_api, user_id):
    """Get whether ACD auto-answer is enabled for the user."""
    try:
        user_details = users_api.get_user(user_id)
        return 'yes' if getattr(user_details, 'acd_auto_answer', False) else 'no'
    except ApiException as e:
        print(f"  Error getting auto-answer: {e}")
        return 'error'


def main():
    if len(sys.argv) > 1:
        input_file = sys.argv[1]
    else:
        input_file = get_default_input_file(__file__, 'txt')

    emails = read_emails(input_file)
    if not emails:
        sys.exit(1)

    users_api = authenticate()

    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    output_file = os.path.join(OUTPUT_DIR, f'user_auto_answer_{timestamp}.csv')

    with open(output_file, 'w', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(['Email', 'Auto-Answer'])

        for email in emails:
            print(f"Processing: {email}")
            user = find_user_by_email(users_api, email)
            if not user:
                print(f"  User not found.")
                writer.writerow([email, 'not found'])
                continue

            auto_answer = get_auto_answer(users_api, user.id)
            writer.writerow([email, auto_answer])

    print(f"\nDone. Output written to {output_file}")


if __name__ == '__main__':
    main()
