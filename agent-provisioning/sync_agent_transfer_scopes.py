#!/usr/bin/env python3
"""
Normalize Agent_Transfer role scopes for all active users.

Behavior:
- Finds all active users that currently have the Agent_Transfer role.
- Reports each user's current Agent_Transfer division scope.
- In apply mode, makes each user's Agent_Transfer scope match the required
  division set exactly.

Usage:
    python sync_agent_transfer_scopes.py                # dry run (default)
    python sync_agent_transfer_scopes.py --dry-run
    python sync_agent_transfer_scopes.py --apply
    python sync_agent_transfer_scopes.py --apply --yes
"""

from __future__ import annotations

import argparse
import csv
import os
import re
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

TARGET_DIVISIONS = [
    "ASM",
    "AASM",
    "ACL",
    "EDI",
    "Executive Benefits",
    "Foundever Dental",
    "Foundever Group DI",
    "Foundever Retail",
    "GLIC Dental",
    "GLIC Group DI",
    "GLIC Retail",
    "Global",
    "IM Claims",
    "IM Life Specialist",
    "IM New Business",
    "IMCC",
    "MyHR",
    "National Conversion",
    "NSC",
    "PAS",
]

OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "output",
    "agent-transfer-scope",
)
os.makedirs(OUTPUT_DIR, exist_ok=True)


def normalize_label(value: str) -> str:
    """Normalize names like Agent_Transfer and Agent Transfer for comparison."""
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


class AgentTransferScopeSync:
    """Audit and optionally enforce Agent_Transfer division scopes."""

    def __init__(self):
        self.api_client = None
        self.users_api = None
        self.auth_api = None
        self.log_entries = []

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
                    CLIENT_ID,
                    CLIENT_SECRET,
                )
            )
            self.users_api = PureCloudPlatformClientV2.UsersApi(self.api_client)
            self.auth_api = PureCloudPlatformClientV2.AuthorizationApi(self.api_client)
            self.log("Authentication successful.")
            return True
        except ApiException as e:
            self.log(f"Authentication failed: {e}", "ERROR")
            return False

    def resolve_target_divisions(self):
        """Resolve required division names to division objects and IDs."""
        resolved = []
        missing = []

        for division_name in TARGET_DIVISIONS:
            try:
                result = self.auth_api.get_authorization_divisions(name=division_name)
            except ApiException as e:
                self.log(f"Error looking up division '{division_name}': {e}", "ERROR")
                missing.append(division_name)
                continue

            match = None
            for div in result.entities or []:
                if (div.name or "").lower() == division_name.lower():
                    match = div
                    break

            if not match:
                missing.append(division_name)
            else:
                resolved.append(match)

        if missing:
            self.log(
                "Missing required divisions: " + ", ".join(missing),
                "ERROR",
            )
            return None

        return resolved

    def get_all_active_users(self):
        """Return all active users with pagination."""
        users = []
        page = 1

        while True:
            try:
                response = self.users_api.get_users(
                    state="active",
                    page_number=page,
                    page_size=100,
                )
            except ApiException as e:
                self.log(f"Error getting users page {page}: {e}", "ERROR")
                break

            entities = response.entities or []
            if not entities:
                break

            users.extend(entities)
            self.log(f"Loaded active users page {page} ({len(entities)} users)")

            if len(entities) < 100:
                break

            page += 1
            if page > 1000:
                self.log("Safety stop reached while paging users.", "WARNING")
                break

        return users

    def find_users_with_agent_transfer(self, users):
        """Return per-user Agent_Transfer grant details."""
        role_key = normalize_label("Agent_Transfer")
        matches = []

        for user in users:
            try:
                subject = self.auth_api.get_authorization_subject(user.id)
            except ApiException as e:
                self.log(f"Error reading grants for {user.email or user.name}: {e}", "WARNING")
                continue

            grants = []
            for grant in subject.grants or []:
                role_name = getattr(getattr(grant, "role", None), "name", "") or ""
                if normalize_label(role_name) != role_key:
                    continue

                role_id = getattr(getattr(grant, "role", None), "id", None)
                division_obj = getattr(grant, "division", None)
                division_id = getattr(division_obj, "id", None)
                division_name = getattr(division_obj, "name", None) or "<No Division>"

                grants.append(
                    {
                        "role_id": role_id,
                        "role_name": role_name,
                        "division_id": division_id,
                        "division_name": division_name,
                    }
                )

            if grants:
                matches.append(
                    {
                        "user": user,
                        "grants": grants,
                    }
                )

        return matches

    @staticmethod
    def summarize_scope(grants):
        """Return sorted unique division names and ids for this role's grants."""
        division_names = sorted({g["division_name"] for g in grants if g.get("division_name")})
        division_ids = {g["division_id"] for g in grants if g.get("division_id")}
        role_ids = {g["role_id"] for g in grants if g.get("role_id")}
        return division_names, division_ids, role_ids

    def enforce_user_scope(self, user, grants, target_divisions):
        """Apply add/remove changes so user exactly matches the target scope."""
        _, current_ids, role_ids = self.summarize_scope(grants)

        if len(role_ids) != 1:
            return False, "User has ambiguous Agent_Transfer role IDs; skipped"

        role_id = next(iter(role_ids))
        target_by_id = {d.id: d for d in target_divisions}
        target_ids = set(target_by_id.keys())

        extra_ids = sorted(current_ids - target_ids)
        missing_ids = sorted(target_ids - current_ids)

        for division_id in extra_ids:
            try:
                self.auth_api.delete_authorization_subject_division_role(
                    subject_id=user.id,
                    division_id=division_id,
                    role_id=role_id,
                )
            except ApiException as e:
                if "not found" in str(e).lower() or "404" in str(e):
                    continue
                return False, f"Failed removing division grant {division_id}: {e}"

        for division_id in missing_ids:
            try:
                self.auth_api.post_authorization_subject_division_role(
                    subject_id=user.id,
                    division_id=division_id,
                    role_id=role_id,
                    subject_type="PC_USER",
                )
            except ApiException as e:
                if "already exists" in str(e).lower() or "409" in str(e):
                    continue
                return False, f"Failed adding division grant {division_id}: {e}"

        return True, f"Removed {len(extra_ids)}, added {len(missing_ids)}"


def build_parser():
    parser = argparse.ArgumentParser(
        description="Audit and fix Agent_Transfer role division scopes for active users."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Report current Agent_Transfer scopes without making changes (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes to enforce required Agent_Transfer scopes.",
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

    run_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    mode_label = "dryrun" if dry_run else "apply"
    log_file = os.path.join(OUTPUT_DIR, f"agent_transfer_scope_{mode_label}_{run_stamp}.log")
    report_file = os.path.join(OUTPUT_DIR, f"agent_transfer_scope_{mode_label}_{run_stamp}.csv")

    syncer = AgentTransferScopeSync()

    syncer.log(f"Using Genesys Cloud environment: {env.upper()}")
    syncer.log(f"Mode: {'DRY RUN' if dry_run else 'APPLY'}")

    if not syncer.authenticate():
        syncer.save_log(log_file)
        sys.exit(1)

    target_divisions = syncer.resolve_target_divisions()
    if not target_divisions:
        syncer.save_log(log_file)
        sys.exit(1)

    target_names_sorted = sorted([d.name for d in target_divisions])
    target_ids = {d.id for d in target_divisions}
    syncer.log("Target Agent_Transfer division scope:")
    for name in target_names_sorted:
        syncer.log(f"  - {name}")

    users = syncer.get_all_active_users()
    syncer.log(f"Total active users scanned: {len(users)}")

    matched = syncer.find_users_with_agent_transfer(users)
    syncer.log(f"Users with Agent_Transfer role: {len(matched)}")

    report_rows = []
    user_states = []
    out_of_sync = 0
    updated = 0
    failed = 0

    for item in matched:
        user = item["user"]
        grants = item["grants"]

        current_names, current_ids, role_ids = syncer.summarize_scope(grants)
        missing_names = sorted([d.name for d in target_divisions if d.id not in current_ids])
        extra_names = sorted([name for name in current_names if name not in target_names_sorted])
        in_sync = (current_ids == target_ids) and (len(role_ids) == 1)
        if not in_sync:
            out_of_sync += 1

        username = getattr(user, "username", "") or ""
        email = getattr(user, "email", "") or ""
        display_name = getattr(user, "name", "") or ""
        current_scope_text = "; ".join(current_names)

        user_states.append(
            {
                "user": user,
                "grants": grants,
                "username": username,
                "email": email,
                "name": display_name,
                "current_names": current_names,
                "missing_names": missing_names,
                "extra_names": extra_names,
                "in_sync": in_sync,
                "detail": "already in sync" if in_sync else "scope mismatch",
                "action": "none" if in_sync else ("would_update" if dry_run else "pending_update"),
                "current_scope_text": current_scope_text,
            }
        )

        syncer.log(
            f"User: {username or email or display_name} | Current Agent_Transfer scope: {current_scope_text}"
        )

    if not dry_run and out_of_sync > 0 and not args.yes:
        print("\nPlanned updates:")
        print(f"  Users with Agent_Transfer role: {len(matched)}")
        print(f"  Out of sync users: {out_of_sync}")
        confirmation = input("Type 'YES!' to apply these Agent_Transfer scope updates: ")
        if confirmation != "YES!":
            syncer.log("Apply run canceled by user. No changes were made.", "WARNING")
            dry_run = True

    if not dry_run:
        for state in user_states:
            if state["in_sync"]:
                continue

            ok, result_detail = syncer.enforce_user_scope(
                state["user"],
                state["grants"],
                target_divisions,
            )
            state["detail"] = result_detail
            if ok:
                state["action"] = "updated"
                updated += 1
            else:
                state["action"] = "failed"
                failed += 1
                syncer.log(
                    f"Failed updating {state['email'] or state['name']}: {result_detail}",
                    "ERROR",
                )

    for state in user_states:
        report_rows.append(
            {
                "username": state["username"],
                "email": state["email"],
                "name": state["name"],
                "current_scope": state["current_scope_text"],
                "missing_scope": "; ".join(state["missing_names"]),
                "extra_scope": "; ".join(state["extra_names"]),
                "status": "in_sync" if state["in_sync"] else "out_of_sync",
                "action": state["action"],
                "detail": state["detail"],
            }
        )

    report_rows.sort(key=lambda r: (r["status"], r["username"], r["email"]))

    with open(report_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "username",
                "email",
                "name",
                "current_scope",
                "missing_scope",
                "extra_scope",
                "status",
                "action",
                "detail",
            ],
        )
        writer.writeheader()
        writer.writerows(report_rows)

    syncer.log("")
    syncer.log("Summary")
    syncer.log(f"  Users with Agent_Transfer role: {len(matched)}")
    syncer.log(f"  Out of sync users: {out_of_sync}")
    if dry_run:
        syncer.log("  No changes applied (dry run).")
    else:
        syncer.log(f"  Updated users: {updated}")
        syncer.log(f"  Failed updates: {failed}")

    syncer.log(f"Report CSV: {report_file}")
    syncer.save_log(log_file)

    return


if __name__ == "__main__":
    main()