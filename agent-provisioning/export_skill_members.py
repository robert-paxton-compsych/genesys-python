#!/usr/bin/env python3
"""
Export agents possessing a given Skill to CSV.

Outputs: Division, Email, Skill Name, New Skill Name (empty), Skill Level

Usage:
    python export_skill_members.py "Skill Name"
"""

import os
import sys
import csv
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from datetime import datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config(echo_environment=False)
env = GENESYS_CONFIG.env
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'output', 'skill-swap')
os.makedirs(OUTPUT_DIR, exist_ok=True)


def authenticate():
    """Authenticate with Genesys Cloud and return API instances."""
    PureCloudPlatformClientV2.configuration.host = API_HOST
    api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
        CLIENT_ID, CLIENT_SECRET
    )
    routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)
    users_api = PureCloudPlatformClientV2.UsersApi(api_client)
    return routing_api, users_api


def find_skill_by_name(routing_api, skill_name):
    """Find a routing skill by exact name."""
    page = 1
    while True:
        skills = routing_api.get_routing_skills(page_size=100, page_number=page, name=skill_name)
        for skill in (skills.entities or []):
            if skill.name.lower() == skill_name.lower():
                return skill
        if not skills.entities or len(skills.entities) < 100:
            break
        page += 1
    return None


def get_skill_members(users_api, skill_id):
    """Get all active users who have the specified skill."""
    members = []
    page = 1
    total_checked = 0

    while True:
        try:
            users = users_api.get_users(page_size=100, page_number=page, state='active')
        except ApiException as e:
            print(f"Error getting users page {page}: {e}")
            break

        if not users.entities:
            break

        for user in users.entities:
            total_checked += 1
            try:
                user_skills = users_api.get_user_routingskills(user.id, page_size=100)
                for skill in (user_skills.entities or []):
                    if skill.id == skill_id:
                        members.append({
                            'id': user.id,
                            'email': user.email,
                            'division': user.division,
                            'proficiency': skill.proficiency
                        })
                        break
            except ApiException:
                pass

        if total_checked % 100 == 0:
            print(f"  Checked {total_checked} users, found {len(members)} with skill so far...")

        if len(users.entities) < 100:
            break
        page += 1

    print(f"  Checked {total_checked} total users.")
    return members


def main():
    if len(sys.argv) < 2:
        print("Usage: python export_skill_members.py \"Skill Name\"")
        sys.exit(1)

    skill_name = sys.argv[1].strip()
    print(f"Using Genesys Cloud environment: {env.upper()}")
    print(f"Looking for skill: {skill_name}")

    routing_api, users_api = authenticate()
    print("Authenticated.")

    skill = find_skill_by_name(routing_api, skill_name)
    if not skill:
        print(f"ERROR: Skill '{skill_name}' not found.")
        sys.exit(1)

    print(f"Found skill: {skill.name} (ID: {skill.id})")
    print("Retrieving members (scanning all users)...")

    members = get_skill_members(users_api, skill.id)
    print(f"Found {len(members)} agent(s) with skill '{skill.name}'")

    if not members:
        print("No members found. Nothing to export.")
        sys.exit(0)

    # Build CSV rows from collected members
    rows = []
    for member in members:
        division = member.get('division')
        division_name = division.name if division and hasattr(division, 'name') else ''

        rows.append({
            'Division': division_name,
            'Email': member.get('email', ''),
            'Skill Name': skill.name,
            'New Skill Name': '',
            'Skill Level': member.get('proficiency', 0.0)
        })

    # Write CSV
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_name = skill_name.replace(' ', '_').replace('/', '_')
    output_file = os.path.join(OUTPUT_DIR, f"skill_members_{safe_name}_{timestamp}.csv")

    with open(output_file, 'w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=['Division', 'Email', 'Skill Name', 'New Skill Name', 'Skill Level'])
        writer.writeheader()
        writer.writerows(rows)

    print(f"\nExported {len(rows)} rows to: {output_file}")


if __name__ == "__main__":
    main()
