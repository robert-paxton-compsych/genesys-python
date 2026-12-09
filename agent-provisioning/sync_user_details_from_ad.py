#!/usr/bin/env python3
"""
Genesys Cloud User Detail Sync From Active Directory

Modes:
  -all (default, no args): Pulls all active Genesys Cloud users and syncs
      Department, Title, and Manager from Active Directory.
  <file>: Legacy file-based mode; reads one SamAccountName per line.

For each user, this script:
1) Looks up Department, Title, and Manager in Active Directory.
2) Updates Department, Title, and Manager in Genesys Cloud.

Notes:
- Designed for unattended / scheduled execution (use -all).
- Generates a timestamped log file.
"""

import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from ldap3 import ALL, SUBTREE, Connection, Server
from ldap3.core.exceptions import LDAPException

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_default_input_file

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config()
env = GENESYS_CONFIG.env
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "output",
    "user-detail-sync",
)
os.makedirs(OUTPUT_DIR, exist_ok=True)

timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
LOG_FILE = os.path.join(OUTPUT_DIR, f"user_detail_sync_log_{timestamp}.txt")


class ADLookup:
    """Handles Active Directory user lookups via LDAP using ldap3."""

    MAX_RETRIES = 3
    RETRY_DELAY_SECONDS = 3

    def __init__(self):
        self._cache = {}
        self._connection = None
        self._server = None
        self._base_dn = None
        self._ad_server = None
        self._ad_user = None
        self._ad_password = None

    def connect(self):
        """Connect to Active Directory via LDAP."""
        try:
            ad_server = os.environ.get("AD_SERVER")
            ad_base_dn = os.environ.get("AD_BASE_DN")
            ad_user = os.environ.get("AD_USER")
            ad_password = os.environ.get("AD_PASSWORD")

            if not all([ad_server, ad_base_dn, ad_user, ad_password]):
                print("[AD] Error: Missing AD environment variables")
                print("[AD] Required: AD_SERVER, AD_BASE_DN, AD_USER, AD_PASSWORD")
                return False

            self._base_dn = ad_base_dn
            self._ad_server = ad_server
            self._ad_user = ad_user
            self._ad_password = ad_password
            self._server = Server(ad_server, get_info=ALL)
            self._connection = Connection(
                self._server,
                user=ad_user,
                password=ad_password,
                auto_bind=True,
            )

            print(f"[AD] Connected to {ad_server}")
            return True
        except Exception as e:
            print(f"[AD] Error connecting to Active Directory: {e}")
            return False

    def _reconnect(self):
        """Re-establish the LDAP connection after a socket/session failure."""
        if self._connection:
            try:
                self._connection.unbind()
            except Exception:
                pass
            self._connection = None

        if not all([self._ad_server, self._base_dn, self._ad_user, self._ad_password]):
            print("[AD] Cannot reconnect: missing cached AD credentials")
            return False

        try:
            self._server = Server(self._ad_server, get_info=ALL)
            self._connection = Connection(
                self._server,
                user=self._ad_user,
                password=self._ad_password,
                auto_bind=True,
            )
            print(f"[AD] Reconnected to {self._ad_server}")
            return True
        except Exception as e:
            print(f"[AD] Reconnect attempt failed: {e}")
            self._connection = None
            return False

    def _ensure_connected(self):
        """Verify the connection is bound and alive, reconnecting if needed."""
        if self._connection is not None and getattr(self._connection, "bound", False):
            return True
        return self._reconnect()

    def disconnect(self):
        """Disconnect from Active Directory."""
        if self._connection:
            try:
                self._connection.unbind()
            except Exception:
                pass
            self._connection = None

    @staticmethod
    def _strip_middle_initial(name):
        """Remove middle initial from a name."""
        if not name:
            return ""
        cleaned = re.sub(r"\s+[A-Za-z]\.\?\s+", " ", name)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return cleaned

    def _search_user(self, filter_str, attributes=None):
        """Execute an LDAP search and return the first matching entry.

        Retries with reconnection if the connection socket has dropped.
        """
        if attributes is None:
            attributes = [
                "sAMAccountName",
                "mail",
                "givenName",
                "sn",
                "displayName",
                "telephoneNumber",
                "department",
                "title",
                "manager",
            ]

        for attempt in range(1, self.MAX_RETRIES + 1):
            if not self._ensure_connected():
                time.sleep(self.RETRY_DELAY_SECONDS)
                continue

            try:
                self._connection.search(
                    search_base=self._base_dn,
                    search_filter=filter_str,
                    search_scope=SUBTREE,
                    attributes=attributes,
                )

                if self._connection.entries:
                    return self._connection.entries[0]
                return None
            except (LDAPException, OSError) as e:
                print(f"[AD] LDAP search error (attempt {attempt}/{self.MAX_RETRIES}): {e}")
                self._connection = None
                if attempt < self.MAX_RETRIES:
                    time.sleep(self.RETRY_DELAY_SECONDS)
            except Exception as e:
                print(f"[AD] Unexpected LDAP search error: {e}")
                return None

        print("[AD] LDAP search failed after retries; giving up on this lookup")
        return None

    def _entry_to_dict(self, entry):
        """Convert an LDAP entry to a user info dictionary."""
        if not entry:
            return None

        def get_attr(attr_name):
            try:
                val = entry[attr_name].value
                return val if val else None
            except Exception:
                return None

        given = get_attr("givenName") or ""
        surname = get_attr("sn") or ""
        full_name = f"{given} {surname}".strip()

        if not full_name:
            display_name = get_attr("displayName") or ""
            full_name = self._strip_middle_initial(display_name)

        return {
            "name": full_name,
            "samaccountname": get_attr("sAMAccountName"),
            "email": get_attr("mail"),
            "department": get_attr("department"),
            "title": get_attr("title"),
            "phone": get_attr("telephoneNumber"),
            "manager_dn": get_attr("manager"),
        }

    def _lookup_manager_by_dn(self, manager_dn):
        """Look up a manager by their Distinguished Name."""
        if not manager_dn:
            return None

        cache_key = f"dn:{manager_dn}"
        if cache_key in self._cache:
            return self._cache[cache_key]

        for attempt in range(1, self.MAX_RETRIES + 1):
            if not self._ensure_connected():
                time.sleep(self.RETRY_DELAY_SECONDS)
                continue

            try:
                self._connection.search(
                    search_base=manager_dn,
                    search_filter="(objectClass=person)",
                    search_scope=SUBTREE,
                    attributes=["sAMAccountName", "mail", "givenName", "sn", "displayName"],
                )

                if self._connection.entries:
                    entry = self._connection.entries[0]

                    def get_attr(attr_name):
                        try:
                            val = entry[attr_name].value
                            return val if val else None
                        except Exception:
                            return None

                    given = get_attr("givenName") or ""
                    surname = get_attr("sn") or ""
                    manager_name = f"{given} {surname}".strip()
                    if not manager_name:
                        manager_name = self._strip_middle_initial(get_attr("displayName") or "")

                    result = {
                        "name": manager_name,
                        "email": get_attr("mail"),
                        "samaccountname": get_attr("sAMAccountName"),
                    }
                    self._cache[cache_key] = result
                    return result

                self._cache[cache_key] = None
                return None
            except (LDAPException, OSError) as e:
                print(f"[AD] Manager lookup error (attempt {attempt}/{self.MAX_RETRIES}): {e}")
                self._connection = None
                if attempt < self.MAX_RETRIES:
                    time.sleep(self.RETRY_DELAY_SECONDS)
            except Exception as e:
                print(f"[AD] Unexpected error looking up manager by DN: {e}")
                self._cache[cache_key] = None
                return None

        print("[AD] Manager lookup failed after retries; giving up")
        self._cache[cache_key] = None
        return None

    def lookup_user_by_samaccountname(self, samaccountname):
        """Look up a user in AD by SamAccountName."""
        if not samaccountname:
            return None

        samaccountname = samaccountname.strip()
        cache_key = f"sam:{samaccountname.lower()}"

        if cache_key in self._cache:
            return self._cache[cache_key]

        print(f"[AD] Looking up SamAccountName: {samaccountname}")

        filter_str = f"(&(objectClass=user)(sAMAccountName={samaccountname}))"
        entry = self._search_user(filter_str)
        result = self._entry_to_dict(entry)

        if result:
            if result.get("manager_dn"):
                manager_info = self._lookup_manager_by_dn(result["manager_dn"])
                if manager_info:
                    result["manager_name"] = manager_info.get("name")
                    result["manager_email"] = manager_info.get("email")
                else:
                    result["manager_name"] = None
                    result["manager_email"] = None
            else:
                result["manager_name"] = None
                result["manager_email"] = None

            self._cache[cache_key] = result
            print(
                f"[AD] Found user: {result['name']} ({result['samaccountname']}) - {result['email']}"
            )
        else:
            print(f"[AD] User not found for SamAccountName: {samaccountname}")
            self._cache[cache_key] = None

        return result

    def lookup_user_by_email(self, email):
        """Look up a user in AD by email address."""
        if not email:
            return None

        email = email.strip().lower()
        cache_key = f"email:{email}"

        if cache_key in self._cache:
            return self._cache[cache_key]

        filter_str = f"(&(objectClass=user)(mail={email}))"
        entry = self._search_user(filter_str)
        result = self._entry_to_dict(entry)

        if result:
            if result.get("manager_dn"):
                manager_info = self._lookup_manager_by_dn(result["manager_dn"])
                if manager_info:
                    result["manager_name"] = manager_info.get("name")
                    result["manager_email"] = manager_info.get("email")
                else:
                    result["manager_name"] = None
                    result["manager_email"] = None
            else:
                result["manager_name"] = None
                result["manager_email"] = None

            self._cache[cache_key] = result
        else:
            self._cache[cache_key] = None

        return result


class UserDetailSyncProvisioner:
    """Updates existing Genesys Cloud users with AD Department/Title/Manager."""

    def __init__(self):
        self.api_client = None
        self.users_api = None
        self.log_entries = []

    def log(self, message, level="INFO"):
        timestamp_local = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_line = f"[{timestamp_local}] [{level}] {message}"
        print(log_line)
        self.log_entries.append(log_line)

    def save_log(self):
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(self.log_entries))
        print(f"\nLog saved to: {LOG_FILE}")

    def authenticate(self):
        try:
            self.log("Authenticating with Genesys Cloud...")
            PureCloudPlatformClientV2.configuration.host = API_HOST
            self.api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
                CLIENT_ID,
                CLIENT_SECRET,
            )
            self.users_api = PureCloudPlatformClientV2.UsersApi(self.api_client)
            self.log("Authentication successful.")
            return True
        except ApiException as e:
            self.log(f"Authentication failed: {e}", "ERROR")
            return False

    def find_user_by_email(self, email):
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
                return result.results[0]
            return None
        except ApiException as e:
            self.log(f"Error searching for user '{email}': {e}", "ERROR")
            return None

    def set_user_details(self, user, title=None, department=None):
        """Set the user's Title and Department fields."""
        try:
            current_user = self.users_api.get_user(user.id)

            update_body = {"version": current_user.version}

            if title:
                update_body["title"] = title
                self.log(f"  Setting Title: {title}")

            if department:
                update_body["department"] = department
                self.log(f"  Setting Department: {department}")

            if "title" in update_body or "department" in update_body:
                self.users_api.patch_user(user.id, update_body)
            return True
        except ApiException as e:
            self.log(f"Error setting user details: {e}", "WARNING")
            return False

    @staticmethod
    def _is_version_conflict(exc):
        """Return True when the API error indicates an optimistic-lock version conflict."""
        try:
            if getattr(exc, "status", None) == 409:
                return True
            body = getattr(exc, "body", None)
            if body and "version you supplied" in str(body).lower():
                return True
        except Exception:
            pass
        return False

    def get_all_active_users(self):
        """Retrieve all active Genesys Cloud users via pagination."""
        self.log("Retrieving all active Genesys Cloud users...")
        all_users = []
        page = 1
        page_size = 100

        while True:
            result = self.users_api.get_users(page_size=page_size, page_number=page, state="active")
            if not result.entities:
                break
            all_users.extend(result.entities)
            if len(result.entities) < page_size:
                break
            page += 1

        self.log(f"Retrieved {len(all_users)} active users from Genesys Cloud.")
        return all_users

    def set_user_manager(self, user, manager_email):
        """Set the user's manager using the same proven approach as simple_agents.py."""
        if not manager_email:
            return True

        try:
            search_criteria = {
                "query": [
                    {
                        "fields": ["email"],
                        "value": manager_email,
                        "type": "EXACT",
                    }
                ]
            }
            manager_search = self.users_api.post_users_search(search_criteria)

            if not manager_search.results or len(manager_search.results) == 0:
                self.log(
                    f"  Manager '{manager_email}' not found in Genesys Cloud - skipping manager assignment",
                    "INFO",
                )
                return True

            manager = manager_search.results[0]
            # Retry on 409 conflict in case another update advanced the user version.
            max_attempts = 3
            for attempt in range(1, max_attempts + 1):
                try:
                    current_user = self.users_api.get_user(user.id)
                    update_body = {
                        "version": current_user.version,
                        "manager": manager.id,
                    }
                    self.users_api.patch_user(user.id, update_body)
                    self.log(f"  Set manager to: {manager.name} ({manager_email})")
                    return True
                except ApiException as e:
                    if self._is_version_conflict(e) and attempt < max_attempts:
                        self.log(
                            f"  Manager update version conflict for {user.name}; retrying ({attempt}/{max_attempts - 1})",
                            "INFO",
                        )
                        continue
                    raise
        except ApiException as e:
            self.log(f"Error setting user manager: {e}", "WARNING")
            return False


def read_samaccountnames(input_file):
    """Read one SamAccountName per line from text file."""
    names = []
    with open(input_file, "r", encoding="utf-8") as f:
        for raw in f:
            sam = raw.strip()
            if not sam or sam.startswith("#"):
                continue
            names.append(sam)
    return names


def main():
    args = sys.argv[1:]

    # Determine mode: no args or -all = auto-sync all active users
    auto_mode = len(args) == 0 or args[0] in ("-all", "--all")
    file_mode = not auto_mode

    if file_mode:
        if args[0] in ("-batch", "--batch"):
            input_file = get_default_input_file(__file__, "txt")
        else:
            input_file = args[0]
        if not os.path.exists(input_file):
            print(f"Error: Input file not found: {input_file}")
            sys.exit(1)

    start_time = datetime.now()
    print(f"\nScript started at: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    if file_mode:
        print(f"Mode: file-based (input: {input_file})")
    else:
        print("Mode: auto-sync all active Genesys Cloud users")

    ad = ADLookup()
    if not ad.connect():
        print("ERROR: Could not connect to Active Directory")
        sys.exit(1)

    provisioner = UserDetailSyncProvisioner()
    if not provisioner.authenticate():
        ad.disconnect()
        sys.exit(1)

    success_count = 0
    fail_count = 0
    skipped_count = 0
    total_input = 0

    try:
        if auto_mode:
            # Pull all active users from Genesys and sync each via AD email lookup
            genesys_users = provisioner.get_all_active_users()
            total = len(genesys_users)

            for idx, user in enumerate(genesys_users, 1):
                email = getattr(user, "email", None)
                if not email:
                    skipped_count += 1
                    continue

                try:
                    provisioner.log(f"[{idx}/{total}] Syncing: {user.name} ({email})")

                    ad_info = ad.lookup_user_by_email(email)
                    if not ad_info:
                        provisioner.log(f"  AD record not found for '{email}' - skipping", "INFO")
                        skipped_count += 1
                        continue

                    title = ad_info.get("title") or ""
                    department = ad_info.get("department") or ""
                    manager_email = ad_info.get("manager_email") or ""

                    details_ok = provisioner.set_user_details(
                        user, title=title if title else None, department=department if department else None
                    )
                    manager_ok = provisioner.set_user_manager(user, manager_email)

                    if details_ok and (manager_ok or not manager_email):
                        success_count += 1
                    else:
                        provisioner.log(f"  Sync completed with warnings for {user.name}", "WARNING")
                        fail_count += 1
                except Exception as e:
                    # Keep the run alive across unexpected per-user failures (e.g. transient network errors).
                    provisioner.log(f"  Unexpected error syncing {user.name} ({email}): {e}", "ERROR")
                    fail_count += 1

                # Periodic checkpoint so progress isn't lost if the script is interrupted.
                if idx % 50 == 0:
                    provisioner.save_log()

            total_input = total
        else:
            # Legacy file-based mode using SamAccountNames
            sam_list = read_samaccountnames(input_file)
            if not sam_list:
                print("No SamAccountName entries found in input file.")
                sys.exit(1)

            print(f"Loaded {len(sam_list)} SamAccountName entries")

            for idx, sam in enumerate(sam_list, 1):
                provisioner.log("=" * 60)
                provisioner.log(f"Processing SamAccountName: {sam}")
                provisioner.log("=" * 60)

                try:
                    ad_info = ad.lookup_user_by_samaccountname(sam)
                    if not ad_info:
                        provisioner.log(f"AD user not found for SamAccountName '{sam}'", "ERROR")
                        fail_count += 1
                        continue

                    email = ad_info.get("email")
                    if not email:
                        provisioner.log(f"AD user '{sam}' has no email; cannot locate Genesys user", "WARNING")
                        skipped_count += 1
                        continue

                    user = provisioner.find_user_by_email(email)
                    if not user:
                        provisioner.log(f"Genesys user not found for email '{email}' (SamAccountName: {sam})", "WARNING")
                        skipped_count += 1
                        continue

                    title = ad_info.get("title") or ""
                    department = ad_info.get("department") or ""
                    manager_email = ad_info.get("manager_email") or ""

                    details_ok = provisioner.set_user_details(
                        user, title=title if title else None, department=department if department else None
                    )
                    manager_ok = provisioner.set_user_manager(user, manager_email)

                    if details_ok and (manager_ok or not manager_email):
                        provisioner.log(f"Completed sync for {user.name} ({email})")
                        success_count += 1
                    else:
                        provisioner.log(f"Sync completed with warnings for {user.name} ({email})", "WARNING")
                        fail_count += 1
                except Exception as e:
                    # Keep the run alive across unexpected per-user failures (e.g. transient network errors).
                    provisioner.log(f"Unexpected error processing SamAccountName '{sam}': {e}", "ERROR")
                    fail_count += 1

                if idx % 50 == 0:
                    provisioner.save_log()

            total_input = len(sam_list)
    finally:
        # Always disconnect and persist the log, even if the run was interrupted mid-way.
        ad.disconnect()

        provisioner.log("\n" + "=" * 60)
        provisioner.log("SYNC COMPLETE")
        provisioner.log("=" * 60)
        provisioner.log(f"Successful: {success_count}")
        provisioner.log(f"Failed/Warnings: {fail_count}")
        provisioner.log(f"Skipped: {skipped_count}")
        provisioner.log(f"Total processed: {total_input}")

        end_time = datetime.now()
        elapsed = end_time - start_time
        provisioner.log("\n" + "=" * 60)
        provisioner.log(f"Script completed at: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
        provisioner.log(f"Total elapsed time: {elapsed}")
        provisioner.log("=" * 60)

        provisioner.save_log()


if __name__ == "__main__":
    main()
