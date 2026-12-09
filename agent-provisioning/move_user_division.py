#!/usr/bin/env python3
"""
Move users to a new division and rescope all of their roles to that division.

For each user in the input CSV:
- Move the user's division membership to the target division.
- For every role currently granted to the user, remove any division-scoped
  grants that point at a division other than the target, and add a grant
  scoped to the target division if one doesn't already exist.

CSV Format (header row required):
    Email,Division

Usage:
    python move_user_division.py <csv_file>                # dry run (default)
    python move_user_division.py <csv_file> --dry-run
    python move_user_division.py <csv_file> --apply
    python move_user_division.py <csv_file> --apply --yes
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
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

GENESYS_CONFIG = load_genesys_config(echo_environment=False)
env = GENESYS_CONFIG.env
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "output",
    "agent-division-role-rescope",
)
os.makedirs(OUTPUT_DIR, exist_ok=True)


class DivisionRoleRescoper:
    """Moves users to a target division and rescopes their role grants to match."""

    def __init__(self):
        self.api_client = None
        self.users_api = None
        self.auth_api = None
        self.log_entries = []
        self._division_cache = {}

    def log(self, message: str, level: str = "INFO"):
        timestamp_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp_local}] [{level}] {message}"
        print(line)
        self.log_entries.append(line)

    def save_log(self, log_file: str):
        with open(log_file, "w", encoding="utf-8") as f:
            f.write("\n".join(self.log_entries))
        print(f"Log saved to: {log_file}")

    def authenticate(self) -> bool:
        try:
            self.log("Authenticating with Genesys Cloud...")
            PureCloudPlatformClientV2.configuration.host = API_HOST
            self.api_client = (
                PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
                    CLIENT_ID, CLIENT_SECRET
                )
            )
            self.users_api = PureCloudPlatformClientV2.UsersApi(self.api_client)
            self.auth_api = PureCloudPlatformClientV2.AuthorizationApi(self.api_client)
            self.log("Authentication successful.")
            return True
        except ApiException as e:
            self.log(f"Authentication failed: {e}", "ERROR")
            return False

    def get_division_by_name(self, division_name):
        """Find a division by exact name, with caching."""
        key = division_name.lower()
        if key in self._division_cache:
            return self._division_cache[key]

        try:
            result = self.auth_api.get_authorization_divisions(name=division_name)
        except ApiException as e:
            self.log(f"Error looking up division '{division_name}': {e}", "ERROR")
            return None

        match = None
        for div in result.entities or []:
            if (div.name or "").lower() == division_name.lower():
                match = div
                break

        self._division_cache[key] = match
        return match

    def find_active_user_by_email(self, email):
        """Find an active user by exact email match."""
        try:
            search_criteria = {
                "query": [
                    {
                        "fields": ["email"],
                        "value": email,
                        "type": "EXACT",
                    }
                ]
            }
            result = self.users_api.post_users_search(search_criteria)
            if result.results and len(result.results) > 0:
                user = result.results[0]
                if getattr(user, "state", "").lower() != "active":
                    return None
                return user
            return None
        except ApiException as e:
            self.log(f"Error searching for user '{email}': {e}", "ERROR")
            return None

    def get_user_grants_by_role(self, user_id):
        """Return {role_id: {'role_name': str, 'division_ids': set()}} for a user."""
        try:
            subject = self.auth_api.get_authorization_subject(user_id)
        except ApiException as e:
            self.log(f"Error reading role grants: {e}", "ERROR")
            return None

        roles = {}
        for grant in subject.grants or []:
            role = getattr(grant, "role", None)
            role_id = getattr(role, "id", None)
            role_name = getattr(role, "name", "") or ""
            division = getattr(grant, "division", None)
            division_id = getattr(division, "id", None)

            if not role_id or not division_id:
                continue

            entry = roles.setdefault(role_id, {"role_name": role_name, "division_ids": set()})
            entry["division_ids"].add(division_id)

        return roles

    def move_user_to_division(self, user, division):
        """Move a user's division membership."""
        try:
            self.auth_api.post_authorization_division_object(
                division_id=division.id,
                object_type="USER",
                body=[user.id],
            )
            return True
        except ApiException as e:
            self.log(f"Error moving user to division '{division.name}': {e}", "ERROR")
            return False

    def rescope_role_to_division(self, user_id, role_id, current_division_ids, target_division_id):
        """Remove grants for other divisions and add target division for one role."""
        extra_ids = sorted(current_division_ids - {target_division_id})
        needs_add = target_division_id not in current_division_ids

        for division_id in extra_ids:
            try:
                self.auth_api.delete_authorization_subject_division_role(
                    subject_id=user_id,
                    division_id=division_id,
                    role_id=role_id,
                )
            except ApiException as e:
                if "not found" in str(e).lower() or "404" in str(e):
                    continue
                return False, f"Failed removing division grant {division_id}: {e}"

        if needs_add:
            try:
                self.auth_api.post_authorization_subject_division_role(
                    subject_id=user_id,
                    division_id=target_division_id,
                    role_id=role_id,
                    subject_type="PC_USER",
                )
            except ApiException as e:
                if "already exists" in str(e).lower() or "409" in str(e):
                    pass
                else:
                    return False, f"Failed adding division grant {target_division_id}: {e}"

        return True, f"Removed {len(extra_ids)} division grant(s), added: {needs_add}"


def read_rows(csv_file):
    """Read Email,Division rows from the input CSV (header row required)."""
    rows = []
    with open(csv_file, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader, None)
        for line_num, row in enumerate(reader, start=2):
            if not row or not any(cell.strip() for cell in row):
                continue
            if len(row) < 2:
                print(f"  Skipping row {line_num}: expected 2 columns, got {len(row)}")
                continue
            email = row[0].strip()
            division = row[1].strip()
            if not email or not division:
                print(f"  Skipping row {line_num}: missing email or division")
                continue
            rows.append({"email": email, "division": division})
    return rows


def build_parser():
    parser = argparse.ArgumentParser(
        description="Move users to a new division and rescope their roles to that division."
    )
    parser.add_argument("csv_file", help="CSV with columns: Email,Division")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Report planned changes without making changes (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Apply division moves and role rescoping.",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip confirmation prompt in --apply mode.",
    )
    return parser


def main():
    args = build_parser().parse_args()
    dry_run = not args.apply

    if not os.path.exists(args.csv_file):
        print(f"Error: CSV file not found: {args.csv_file}")
        sys.exit(1)

    rows = read_rows(args.csv_file)
    if not rows:
        print("No valid rows found in CSV.")
        sys.exit(1)

    run_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    mode_label = "dryrun" if dry_run else "apply"
    log_file = os.path.join(OUTPUT_DIR, f"division_role_rescope_{mode_label}_{run_stamp}.log")
    report_file = os.path.join(OUTPUT_DIR, f"division_role_rescope_{mode_label}_{run_stamp}.csv")

    rescoper = DivisionRoleRescoper()
    rescoper.log(f"Using Genesys Cloud environment: {env.upper()}")
    rescoper.log(f"Mode: {'DRY RUN' if dry_run else 'APPLY'}")
    rescoper.log(f"Loaded {len(rows)} row(s) from {args.csv_file}")

    if not rescoper.authenticate():
        rescoper.save_log(log_file)
        sys.exit(1)

    if not dry_run and not args.yes:
        print(f"\nAbout to move {len(rows)} user(s) and rescope their roles.")
        confirmation = input("Type 'YES!' to apply these changes: ")
        if confirmation != "YES!":
            rescoper.log("Apply run canceled by user. No changes were made.", "WARNING")
            dry_run = True

    report_rows = []
    moved = 0
    rescoped_roles_total = 0
    failed = 0

    for row in rows:
        email = row["email"]
        target_division_name = row["division"]
        rescoper.log(f"Processing: {email} -> {target_division_name}")

        user = rescoper.find_active_user_by_email(email)
        if not user:
            rescoper.log(f"  User not found or inactive: {email}", "ERROR")
            report_rows.append(
                {
                    "email": email,
                    "name": "",
                    "old_division": "",
                    "target_division": target_division_name,
                    "division_action": "error",
                    "roles_rescoped": 0,
                    "status": "error",
                    "detail": "User not found or inactive",
                }
            )
            failed += 1
            continue

        target_division = rescoper.get_division_by_name(target_division_name)
        if not target_division:
            rescoper.log(f"  Division not found: {target_division_name}", "ERROR")
            report_rows.append(
                {
                    "email": email,
                    "name": getattr(user, "name", ""),
                    "old_division": "",
                    "target_division": target_division_name,
                    "division_action": "error",
                    "roles_rescoped": 0,
                    "status": "error",
                    "detail": "Target division not found",
                }
            )
            failed += 1
            continue

        current_user = rescoper.users_api.get_user(user.id)
        old_division = getattr(current_user, "division", None)
        old_division_name = getattr(old_division, "name", "") or ""
        old_division_id = getattr(old_division, "id", None)

        division_action = "none"
        if old_division_id == target_division.id:
            rescoper.log(f"  Already in division '{target_division_name}' - skipping move")
        else:
            if dry_run:
                rescoper.log(f"  Would move from '{old_division_name}' to '{target_division_name}'")
                division_action = "would_move"
            else:
                if rescoper.move_user_to_division(user, target_division):
                    rescoper.log(f"  Moved from '{old_division_name}' to '{target_division_name}'")
                    division_action = "moved"
                else:
                    division_action = "move_failed"

        role_grants = rescoper.get_user_grants_by_role(user.id)
        if role_grants is None:
            report_rows.append(
                {
                    "email": email,
                    "name": getattr(user, "name", ""),
                    "old_division": old_division_name,
                    "target_division": target_division_name,
                    "division_action": division_action,
                    "roles_rescoped": 0,
                    "status": "error",
                    "detail": "Could not read role grants",
                }
            )
            failed += 1
            continue

        roles_needing_rescope = 0
        roles_rescoped = 0
        role_failures = []

        for role_id, info in role_grants.items():
            division_ids = info["division_ids"]
            if division_ids == {target_division.id}:
                continue

            roles_needing_rescope += 1
            if dry_run:
                rescoper.log(
                    f"  Would rescope role '{info['role_name']}' from "
                    f"{len(division_ids)} division(s) to '{target_division_name}'"
                )
                continue

            ok, detail = rescoper.rescope_role_to_division(
                user.id, role_id, division_ids, target_division.id
            )
            if ok:
                roles_rescoped += 1
                rescoper.log(f"  Rescoped role '{info['role_name']}': {detail}")
            else:
                role_failures.append(f"{info['role_name']}: {detail}")
                rescoper.log(f"  Failed rescoping role '{info['role_name']}': {detail}", "ERROR")

        rescoped_roles_total += roles_rescoped

        if dry_run:
            status = "would_update" if (division_action == "would_move" or roles_needing_rescope) else "in_sync"
            detail = f"{roles_needing_rescope} role(s) need rescoping"
        elif role_failures:
            status = "partial_failure"
            detail = "; ".join(role_failures)
            failed += 1
        else:
            status = "updated" if (division_action == "moved" or roles_rescoped) else "in_sync"
            detail = f"{roles_rescoped} role(s) rescoped"
            if division_action == "moved":
                moved += 1

        report_rows.append(
            {
                "email": email,
                "name": getattr(user, "name", ""),
                "old_division": old_division_name,
                "target_division": target_division_name,
                "division_action": division_action,
                "roles_rescoped": roles_rescoped if not dry_run else roles_needing_rescope,
                "status": status,
                "detail": detail,
            }
        )

    with open(report_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "email",
                "name",
                "old_division",
                "target_division",
                "division_action",
                "roles_rescoped",
                "status",
                "detail",
            ],
        )
        writer.writeheader()
        writer.writerows(report_rows)

    rescoper.log("")
    rescoper.log("Summary")
    rescoper.log(f"  Total rows processed: {len(rows)}")
    if dry_run:
        rescoper.log("  No changes applied (dry run).")
    else:
        rescoper.log(f"  Users moved to new division: {moved}")
        rescoper.log(f"  Roles rescoped: {rescoped_roles_total}")
        rescoper.log(f"  Failures: {failed}")

    rescoper.log(f"Report CSV: {report_file}")
    rescoper.save_log(log_file)


if __name__ == "__main__":
    main()
