#!/usr/bin/env python3
"""
Add skills based on an edited CSV from export_skill_members.py.

For each row:
  - Add the skill in the 'New Skill Name' column at the level in 'Skill Level'
  - 'Skill Name' column is informational only (not modified)

Usage:
    python add_skill.py <csv_file>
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

from path_bootstrap import ensure_repo_root_on_path, get_default_input_file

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


def find_user_by_email(users_api, email):
    """Find an active user by email."""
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
        if result.results and len(result.results) > 0:
            return result.results[0]
        return None
    except ApiException as e:
        print(f"  Error searching for user '{email}': {e}")
        return None


def add_skill_to_user(users_api, user_id, skill_id, skill_name, proficiency):
    """Add a skill to a user at the specified proficiency."""
    try:
        skill_assignment = {
            "id": skill_id,
            "proficiency": proficiency
        }
        users_api.post_user_routingskills(user_id, skill_assignment)
        print(f"    Added skill '{skill_name}' at level {proficiency}")
        return True
    except ApiException as e:
        if "already has skill" in str(e).lower():
            # Update proficiency if already assigned
            try:
                update_body = {"proficiency": proficiency}
                users_api.put_user_routingskill(user_id, skill_id, update_body)
                print(f"    Updated skill '{skill_name}' to level {proficiency}")
                return True
            except ApiException as e2:
                print(f"    Error updating skill '{skill_name}': {e2}")
                return False
        print(f"    Error adding skill '{skill_name}': {e}")
        return False


def main():
    args = sys.argv[1:]
    if len(args) != 1:
        print("Usage: python add_skill.py <csv_file | -batch>")
        print("\nCSV columns: Division, Email, Skill Name, New Skill Name, Skill Level")
        sys.exit(1)

    if args[0] in ("-batch", "--batch"):
        csv_file = get_default_input_file(__file__, "csv")
    else:
        csv_file = args[0]
    if not os.path.exists(csv_file):
        print(f"ERROR: CSV file not found: {csv_file}")
        sys.exit(1)

    # Read CSV
    rows = []
    with open(csv_file, 'r', newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(row)

    if not rows:
        print("CSV is empty. Nothing to do.")
        sys.exit(0)

    # Validate rows
    errors = []
    for i, row in enumerate(rows, 2):
        if not row.get('Email', '').strip():
            errors.append(f"Row {i}: Missing Email")
        if not row.get('New Skill Name', '').strip():
            errors.append(f"Row {i}: Missing New Skill Name")
        try:
            float(row.get('Skill Level', 0))
        except ValueError:
            errors.append(f"Row {i}: Invalid Skill Level '{row.get('Skill Level')}'")

    if errors:
        print("Validation errors:")
        for e in errors:
            print(f"  - {e}")
        sys.exit(1)

    print(f"Using Genesys Cloud environment: {env.upper()}")
    print(f"Loaded {len(rows)} row(s) from {csv_file}")

    routing_api, users_api = authenticate()
    print("Authenticated.\n")

    # Resolve unique skill names to IDs
    skill_names = set()
    for row in rows:
        skill_names.add(row['New Skill Name'].strip())

    print(f"Resolving {len(skill_names)} unique skill name(s)...")
    skill_cache = {}
    for name in skill_names:
        skill = find_skill_by_name(routing_api, name)
        if not skill:
            print(f"ERROR: Skill '{name}' not found in Genesys Cloud.")
            sys.exit(1)
        skill_cache[name.lower()] = skill
        print(f"  {skill.name} -> {skill.id}")

    # Display plan
    print(f"\nPlan: Add skill to {len(rows)} agent(s).")
    print("-" * 60)
    for row in rows:
        print(f"  {row['Email']}: add '{row['New Skill Name']}' @ {row['Skill Level']}")
    print("-" * 60)

    confirmation = input("\nType 'YES!' to proceed, or anything else to abort: ")
    if confirmation != 'YES!':
        print("Aborted by user.")
        sys.exit(0)

    # Process each row
    success_count = 0
    fail_count = 0
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = os.path.join(OUTPUT_DIR, f"skill_add_log_{timestamp}.txt")
    log_entries = []

    for i, row in enumerate(rows, 1):
        email = row['Email'].strip()
        new_skill_name = row['New Skill Name'].strip()
        proficiency = float(row['Skill Level'])

        msg = f"[{i}/{len(rows)}] {email}: add '{new_skill_name}' @ {proficiency}"
        print(f"\n{msg}")
        log_entries.append(msg)

        user = find_user_by_email(users_api, email)
        if not user:
            err = f"  User '{email}' not found - SKIPPED"
            print(err)
            log_entries.append(err)
            fail_count += 1
            continue

        new_skill = skill_cache[new_skill_name.lower()]
        added = add_skill_to_user(users_api, user.id, new_skill.id, new_skill_name, proficiency)

        if added:
            success_count += 1
            log_entries.append(f"  SUCCESS")
        else:
            fail_count += 1
            log_entries.append(f"  FAILED")

    # Summary
    print(f"\n{'=' * 60}")
    print(f"COMPLETE: {success_count} succeeded, {fail_count} failed, {len(rows)} total")
    print(f"{'=' * 60}")

    with open(log_file, 'w', encoding='utf-8') as f:
        f.write('\n'.join(log_entries))
    print(f"Log saved to: {log_file}")


if __name__ == "__main__":
    main()
