#!/usr/bin/env python3
"""
Genesys Cloud Agent Conversion Script
for ASM, AASM, IM Claims, and Executive Benefits Divisions

This script converts existing Genesys Cloud users based on CSV input.
It does NOT create or restore users.

CSV Format:
    Division,RACF,Flag

Rules enforced:
- Supported divisions TO CONVERT TO: ASM, AASM, IM Claims, Executive Benefits
- Users may be converted from any division, and the script will CHANGE existing users to new regions/divisions.
- Flag required only for AASM.
- IM Claims may optionally include a 10-digit phone override in Flag (e.g., 4845551234).
- Executive Benefits and ASM require Flag to be empty.
- User must already exist and be active in Genesys Cloud
- If user is missing or deleted, script errors and tells operator to use complex_agents.py
- Existing Work Phone (WORK) is preserved and never reassigned
- Exception: IM Claims phone override in Flag will be assigned to Work Phone (WORK)
- Existing user phone/station association is left alone
- User is moved to target division
- Existing roles/skills/groups are cleared and reassigned per division rules
- Department/Title/Manager are updated from AD
- Skill/SXG/Group/Queue objects are built per division rules
- AASM conversion from ASM/AASM captures prior objects in README cleanup notes
- Auto-answer is forced OFF
- Optional dry-run mode performs validation/lookups only and skips Genesys writes
"""

import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
from PureCloudPlatformClientV2.rest import ApiException

from complex_agents import (
    ADLookup,
    DIVISION_CONFIG,
    PHONE_LOCATION_NAME,
    PHONE_TEMPLATE_NAME,
    GenesysProvisioner,
    is_valid_10_digit_phone,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_default_input_file

ensure_repo_root_on_path(__file__)


OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "output",
    "agent-conversion",
)
os.makedirs(OUTPUT_DIR, exist_ok=True)

timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
LOG_FILE = os.path.join(OUTPUT_DIR, f"agent_conversion_log_{timestamp}.txt")


class GenesysConversionProvisioner(GenesysProvisioner):
    """Handles conversion of existing Genesys Cloud users."""

    def __init__(self, dry_run=False):
        super().__init__()
        self.dry_run = dry_run
        self.conversion_records = []

    def save_log(self):
        """Save conversion log to conversion output folder."""
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(self.log_entries))
        print(f"\nLog saved to: {LOG_FILE}")

    def find_active_user_by_email(self, email):
        """Find an active Genesys Cloud user by email."""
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
            self.log(f"Error searching active user by email '{email}': {e}", "ERROR")
            return None

    def get_existing_user_or_error(self, row):
        """Return active user, or log a conversion-only error and return None."""
        email = row["Email"]
        racf = row["RACF"]

        active_user = self.find_active_user_by_email(email)
        if active_user:
            return active_user

        deleted_user = self.find_deleted_user_by_email(email)
        if deleted_user:
            self.log(
                f"User '{email}' (RACF: {racf}) is deleted. "
                f"Use complex_agents.py for provisioning/restoration, not convert_agents.py.",
                "ERROR",
            )
            return None

        self.log(
            f"User '{email}' (RACF: {racf}) does not exist in Genesys Cloud. "
            f"Use complex_agents.py for new provisioning.",
            "ERROR",
        )
        return None

    def set_user_manager(self, user, manager_email):
        """Set the user's manager using the same approach as simple_agents.py."""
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
            if not manager_search.results:
                self.log(
                    f"  Manager '{manager_email}' not found in Genesys Cloud - skipping manager assignment",
                    "WARNING",
                )
                return False

            manager = manager_search.results[0]
            current_user = self.users_api.get_user(user.id)

            update_body = {
                "version": current_user.version,
                "manager": manager.id,
            }

            self.users_api.patch_user(user.id, update_body)
            self.log(f"  Set manager to: {manager.name} ({manager_email})")
            return True
        except ApiException as e:
            self.log(f"Error setting user manager: {e}", "WARNING")
            return False

    def collect_skill_numbers(self, prefix, fixed_width=None):
        """Collect existing numeric suffixes for skills with the given prefix."""
        numbers = set()
        page = 1
        while True:
            try:
                skills = self.routing_api.get_routing_skills(page_number=page, page_size=100)
            except ApiException as e:
                self.log(f"Error scanning skills for prefix '{prefix}': {e}", "ERROR")
                break

            if not skills.entities:
                break

            for skill in skills.entities:
                name = skill.name
                if not name.startswith(prefix):
                    continue
                suffix = name[len(prefix):]
                if not suffix.isdigit():
                    continue
                if fixed_width is not None and len(suffix) != fixed_width:
                    continue
                numbers.add(int(suffix))

            if len(skills.entities) < 100:
                break
            page += 1

        return numbers

    def _get_user_address_map(self, user_id):
        """Return user addresses keyed by type."""
        address_map = {}
        try:
            full_user = self.users_api.get_user(user_id, expand=["addresses"])
            for addr in full_user.addresses or []:
                if getattr(addr, "type", None):
                    address_map[addr.type] = addr
        except ApiException as e:
            self.log(f"Warning: Could not fetch addresses: {e}", "WARNING")
        return address_map

    def _find_any_phone_for_user(self, user_id):
        """Find any phone assigned to this user as webRtcUser."""
        # Most reliable path: server-side filter by webRtcUser.id
        page = 1
        while page <= 100:
            try:
                phones = self.telephony_api.get_telephony_providers_edges_phones(
                    web_rtc_user_id=user_id,
                    page_number=page,
                    page_size=100,
                )
                entities = phones.entities or []
                if entities:
                    return entities[0]

                if not entities or len(entities) < 100:
                    break
                page += 1
            except ApiException as e:
                self.log(f"Warning: Could not inspect phones for user: {e}", "WARNING")
                return None
        return None

    def _capture_prior_objects(self, user, target_division_name):
        """Capture pre-conversion objects for AASM cleanup documentation."""
        prior = {
            "prior_division": "",
            "prior_skills": [],
            "prior_groups": [],
        }

        try:
            full_user = self.users_api.get_user(user.id, expand=["groups"])
            if getattr(full_user, "division", None) and getattr(full_user.division, "name", None):
                prior["prior_division"] = full_user.division.name

            if full_user.groups:
                prior["prior_groups"] = sorted([g.name for g in full_user.groups if getattr(g, "name", None)])
        except ApiException as e:
            self.log(f"Warning: Could not capture prior groups/division: {e}", "WARNING")

        try:
            skills = self.users_api.get_user_routingskills(user.id)
            prior["prior_skills"] = sorted([s.name for s in (skills.entities or []) if getattr(s, "name", None)])
        except ApiException as e:
            self.log(f"Warning: Could not capture prior skills: {e}", "WARNING")

        include_cleanup = (
            target_division_name == "AASM"
            and prior["prior_division"] in ("ASM", "AASM")
            and (prior["prior_skills"] or prior["prior_groups"])
        )
        prior["include_cleanup"] = include_cleanup

        return prior

    def disable_auto_answer(self, user):
        """Turn off ACD auto-answer for the user."""
        try:
            current_user = self.users_api.get_user(user.id)
            if getattr(current_user, "acd_auto_answer", None) is False:
                self.log("  Auto-answer already OFF")
                return True

            update_body = {
                "version": current_user.version,
                "acdAutoAnswer": False,
            }
            self.users_api.patch_user(user.id, update_body)
            self.log("  Turned auto-answer OFF")
            return True
        except ApiException as e:
            self.log(f"Warning: Could not turn off auto-answer: {e}", "WARNING")
            return False

    def get_skillgroup_by_name(self, skill_group_name):
        """Find a skill expression group by exact name."""
        try:
            try:
                skill_groups = self.routing_api.get_routing_skillgroups(name=skill_group_name)
                for sg in skill_groups.entities or []:
                    if sg.name.lower() == skill_group_name.lower():
                        return sg
            except TypeError:
                pass

            page = 1
            while True:
                try:
                    skill_groups = self.routing_api.get_routing_skillgroups(pageNumber=page, pageSize=100)
                except TypeError:
                    try:
                        skill_groups = self.routing_api.get_routing_skillgroups(page_number=page, page_size=100)
                    except TypeError:
                        # Older/newer SDK signatures may not expose pagination params.
                        # In that case, do a single unpaged fetch and filter client-side.
                        skill_groups = self.routing_api.get_routing_skillgroups()

                if not skill_groups.entities:
                    break

                for sg in skill_groups.entities:
                    if sg.name.lower() == skill_group_name.lower():
                        return sg

                if len(skill_groups.entities) < 100:
                    break

                if not hasattr(skill_groups, "page_count"):
                    break

                page += 1

            return None
        except ApiException as e:
            self.log(f"Error looking up skill group '{skill_group_name}': {e}", "WARNING")
            return None

    def get_queue_by_name(self, queue_name):
        """Find a queue by exact name."""
        try:
            queues = self.routing_api.get_routing_queues(name=queue_name)
            for queue in queues.entities or []:
                if queue.name.lower() == queue_name.lower():
                    return queue
            return None
        except ApiException as e:
            self.log(f"Error looking up queue '{queue_name}': {e}", "WARNING")
            return None

    # =========================================================================
    # Idempotency verification helpers
    # =========================================================================

    def _user_has_skill_at_level(self, user, skill_name, proficiency):
        """Return True if user already has the named skill at the given proficiency."""
        try:
            skills = self.users_api.get_user_routingskills(user.id)
            for s in skills.entities or []:
                if getattr(s, "name", "").lower() == skill_name.lower():
                    current = getattr(s, "proficiency", None)
                    if current is not None and float(current) == float(proficiency):
                        return True
            return False
        except ApiException:
            return False

    def _sxg_has_correct_condition(self, sxg_name, skill_name, min_proficiency=1):
        """Return the SXG object if it exists with the expected skill condition, else None."""
        sxg = self.get_skillgroup_by_name(sxg_name)
        if not sxg:
            return None
        try:
            detail = self.routing_api.get_routing_skillgroup(sxg.id)
            for cond in getattr(detail, "skill_conditions", []) or []:
                for rc in getattr(cond, "routing_skill_conditions", []) or []:
                    name = getattr(rc, "routing_skill", "")
                    prof = getattr(rc, "proficiency", None)
                    if name.lower() == skill_name.lower() and int(prof or 0) == int(min_proficiency):
                        return sxg
        except (ApiException, Exception):
            pass
        return None

    def _queue_has_correct_sxg(self, queue_name, sxg):
        """Return the queue object if it exists with the expected SXG membership, else None."""
        queue = self.get_queue_by_name(queue_name)
        if not queue:
            return None
        if not sxg:
            return queue
        try:
            members = getattr(queue, "member_groups", None) or []
            for mg in members:
                if getattr(mg, "id", None) == sxg.id:
                    return queue
        except Exception:
            pass
        return None

    def _group_has_user_and_extension(self, group_name, user):
        """Return (group, extension) if user is already owner/member with calls enabled."""
        group = self.get_group_by_name(group_name)
        if not group:
            return None, ""
        try:
            current = self.groups_api.get_group(group.id)
            # Check extension
            ext = ""
            if current.calls_enabled and current.addresses:
                for addr in current.addresses:
                    if addr.extension:
                        ext = str(addr.extension)
                        break
            if not ext:
                return None, ""
            # Check membership
            members = self.groups_api.get_group_members(group.id, page_size=200)
            is_member = any(m.id == user.id for m in (members.entities or []))
            if not is_member:
                return None, ""
            return group, ext
        except (ApiException, Exception):
            return None, ""

    def _user_has_work_phone2(self, user_id):
        """Return the WORK2 address value if set, else empty string."""
        addresses = self._get_user_address_map(user_id)
        work2 = addresses.get("WORK2")
        if work2 and getattr(work2, "address", None):
            return work2.address
        return ""

    def _data_table_row_matches(self, table_name, row_data):
        """Return True if the row already exists in the table with matching values."""
        table = self.get_data_table_by_name(table_name)
        if not table:
            return False
        row_key = str(row_data.get("key", ""))
        if not row_key:
            return False
        try:
            existing = self.architect_api.get_flows_datatable_row(
                datatable_id=table.id,
                row_id=row_key,
                showbrief=False,
            )
            if not existing:
                return False
            for col, expected in row_data.items():
                if col == "key":
                    continue
                actual = existing.get(col, None) if isinstance(existing, dict) else getattr(existing, col, None)
                if actual is None:
                    actual = ""
                if str(actual) != str(expected):
                    return False
            return True
        except ApiException:
            return False

    def convert_agent(self, row):
        """Convert a single existing user to target division config."""
        self.log("=" * 60)
        self.log(f"Converting agent: {row['Name']}")
        self.log("=" * 60)

        division = self.get_division_by_name(row["Division"])
        if not division:
            self.log(f"Skipping agent - division not found: {row['Division']}", "ERROR")
            return False

        user = self.get_existing_user_or_error(row)
        if not user:
            self.log("Skipping remaining steps - user must exist and be active", "ERROR")
            return False

        prior_objects = self._capture_prior_objects(user, row["Division"])

        title = row.get("_title", "")
        department = row.get("_department", "")
        manager_email = row.get("_manager_email", "")

        if self.dry_run:
            division_config = DIVISION_CONFIG.get(row["Division"], {})
            role_type = row.get("Role", "").strip() or "Agent"

            self.log("DRY-RUN: No Genesys writes will be performed for this user.")
            self.log(f"  Would clear existing roles/skills/groups for {row['Name']}")
            self.log(f"  Would move user to division: {row['Division']}")

            title = row.get("_title", "")
            department = row.get("_department", "")
            manager_email = row.get("_manager_email", "")
            if title or department:
                self.log(f"  Would update profile fields: title='{title}' department='{department}'")
            if manager_email:
                self.log(f"  Would set manager to: {manager_email}")
            self.log("  Would force auto-answer OFF")

            existing_phone = self._find_any_phone_for_user(user.id)
            if existing_phone:
                self.log(f"  Existing phone/station association found ({existing_phone.name}) - would leave as-is")
            else:
                self.log(f"  No existing associated phone found - would create phone '{row['Phone']}' if needed")

            addresses = self._get_user_address_map(user.id)
            has_work_phone = bool(addresses.get("WORK") and getattr(addresses.get("WORK"), "address", None))
            work_phone_override = str(row.get("_work_phone_override", "")).strip()
            if row["Division"] == "IM Claims" and work_phone_override:
                self.log(f"  IM Claims override provided - would set Work Phone to: {work_phone_override}")
                work2_current = self._user_has_work_phone2(user.id)
                if work2_current:
                    self.log(f"  Work Phone 2 already set ({work2_current}) - would keep existing WORK2")
                else:
                    self.log("  Would assign available DID with prefix 1484510 to Work Phone 2")
            elif has_work_phone:
                self.log("  Existing Work Phone found - would not reassign")
            else:
                self.log("  No Work Phone found - would assign available DID with prefix 1484510")

            skill_existing = self.get_skill_by_name(row["Skill"])
            if skill_existing:
                self.log(f"  Skill exists: {row['Skill']} (would assign at level 5)")
                skill_obj = skill_existing
            else:
                self.log(f"  Skill missing: {row['Skill']} (would create and assign at level 5)")
                skill_obj = SimpleNamespace(id="DRYRUN-SKILL", name=row["Skill"])

            group_extension = ""
            if not division_config.get("skip_group"):
                group_existing = self.get_group_by_name(row["Group"])
                if group_existing:
                    self.log(f"  Group exists: {row['Group']} (would add owner/member and ensure calls/extension)")
                    try:
                        current_group = self.groups_api.get_group(group_existing.id)
                        if current_group.addresses:
                            for addr in current_group.addresses:
                                if addr.extension:
                                    group_extension = str(addr.extension)
                                    break
                    except ApiException:
                        pass
                else:
                    self.log(f"  Group missing: {row['Group']} (would create/add owner/member/enable calls)")

            if row.get("_extra_skills") is not None and isinstance(row.get("_extra_skills"), (list, tuple)):
                for skill_name, proficiency in row.get("_extra_skills"):
                    if self.get_skill_by_name(skill_name):
                        self.log(f"  Extra skill exists: {skill_name} (would assign at {float(proficiency)})")
                    else:
                        self.log(f"  Extra skill missing: {skill_name} (would skip, same as live mode)", "WARNING")

            if row.get("_extra_groups") is not None and isinstance(row.get("_extra_groups"), (list, tuple)):
                for group_name in row.get("_extra_groups"):
                    if self.get_group_by_name(group_name):
                        self.log(f"  Extra group exists: {group_name} (would add membership)")
                    else:
                        self.log(f"  Extra group missing: {group_name} (would skip, same as live mode)", "WARNING")

            flag = row.get("_flag", "")
            if flag and division_config.get("flag_prefix_skill_mapping"):
                flag_prefix = flag.split("_")[0] if "_" in flag else ""
                prefix_skill_name = division_config["flag_prefix_skill_mapping"].get(flag_prefix)
                if prefix_skill_name:
                    if self.get_skill_by_name(prefix_skill_name):
                        self.log(f"  Flag-prefix skill exists: {prefix_skill_name} (would assign at level 5)")
                    else:
                        self.log(f"  Flag-prefix skill missing: {prefix_skill_name} (would skip, same as live mode)", "WARNING")

            sxg_existing = self.get_skillgroup_by_name(row["SXG"])
            if sxg_existing:
                self.log(f"  SXG exists: {row['SXG']} (would update membership rule to {skill_obj.name} >= 1)")
            else:
                self.log(f"  SXG missing: {row['SXG']} (would create with membership rule {skill_obj.name} >= 1)")

            queue_existing = self.get_queue_by_name(row["Queue"])
            if queue_existing:
                self.log(f"  Queue exists: {row['Queue']} (would keep existing queue)")
            else:
                self.log(f"  Queue missing: {row['Queue']} (would create with SXG membership)")

            self.log(f"  Would assign roles by division rules for role type: {role_type}")
            if row.get("_work_team"):
                self.log(f"  Would add to work team: {row.get('_work_team')}")

            self.log(f"Completed dry-run conversion plan for: {row['Name']}")

            if role_type == "Agent":
                self.provisioned_agents.append(
                    {
                        "name": row["Name"],
                        "email": row["Email"],
                        "racf": row.get("RACF", ""),
                        "samaccountname": row.get("AD_SamAccountName", ""),
                        "stub": row.get("Stub", ""),
                        "skill": row["Skill"],
                        "group": row["Group"],
                        "sxg": row["SXG"],
                        "queue": row["Queue"],
                        "division": row["Division"],
                        "flag": row.get("_flag", ""),
                        "original_did": row.get("_ad_phone", ""),
                        "has_ad_phone": bool(row.get("_ad_phone", "").strip()),
                        "genesys_did": "",
                        "group_extension": group_extension,
                        "prior_division": prior_objects.get("prior_division", ""),
                        "prior_skills": prior_objects.get("prior_skills", []),
                        "prior_groups": prior_objects.get("prior_groups", []),
                        "include_cleanup": prior_objects.get("include_cleanup", False),
                    }
                )

            return True

        self.clear_user_roles(user)
        self.clear_user_skills(user)
        self.clear_user_groups(user)
        self.move_user_to_division(user, division)

        if title or department:
            self.set_user_details(user, title=title if title else None, department=department if department else None)

        if manager_email:
            self.set_user_manager(user, manager_email)

        self.disable_auto_answer(user)

        existing_phone = self._find_any_phone_for_user(user.id)
        if existing_phone:
            self.log(f"  Existing phone/station association found ({existing_phone.name}). Leaving as-is.")
        else:
            site = self.get_site_by_name(PHONE_LOCATION_NAME)
            phone_base = self.get_phone_base_settings(PHONE_TEMPLATE_NAME)
            if site and phone_base:
                self.create_phone(row["Phone"], user, division, site, phone_base)
            else:
                self.log("Skipping phone creation - site or template not found", "WARNING")

        # --- Skill ---
        skill = None
        if self._user_has_skill_at_level(user, row["Skill"], 5.0):
            self.log(f"  Skill '{row['Skill']}' already assigned at level 5.0 - skipping")
            skill = self.get_skill_by_name(row["Skill"])
        else:
            skill = self.create_skill(row["Skill"], division)
            if skill:
                self.assign_skill_to_user(user, skill, proficiency=5.0)

        # --- Group ---
        group = None
        division_config = DIVISION_CONFIG.get(row["Division"], {})
        if not division_config.get("skip_group"):
            existing_group, existing_ext = self._group_has_user_and_extension(row["Group"], user)
            if existing_group and existing_ext:
                self.log(f"  Group '{row['Group']}' already configured (ext {existing_ext})")
                group = existing_group
                # Ensure voicemail is enabled even if group already exists
                current = self.groups_api.get_group(group.id)
                if not getattr(current, 'voicemail_enabled', False):
                    self._enable_group_voicemail(group)
                else:
                    self.log(f"  Voicemail already enabled - skipping")
            else:
                group = self.create_group(row["Group"], division)
                if group:
                    self.add_user_to_group(group, user, as_owner=True)

                    current_group = self.groups_api.get_group(group.id)
                    has_extension = False
                    if current_group.calls_enabled and current_group.addresses:
                        for addr in current_group.addresses:
                            if addr.extension:
                                has_extension = True
                                break

                    if not has_extension:
                        group_extension = self.find_available_extension(start_range=8000, end_range=9999)
                        if group_extension:
                            self.enable_group_calls_with_extension(group, group_extension, enable_voicemail=True)
                        else:
                            self.log("Could not assign extension to group", "WARNING")
        else:
            self.log(f"  Skipping group creation (skip_group is set for {row['Division']})")

        # --- Work Phone 2 ---
        addresses = self._get_user_address_map(user.id)
        has_work_phone = bool(addresses.get("WORK") and getattr(addresses.get("WORK"), "address", None))

        work_phone = None
        work_phone2 = row.get("_ad_phone", "")
        division_name = row["Division"]
        work_phone_override = str(row.get("_work_phone_override", "")).strip()

        if division_name == "AASM":
            work_phone2 = ""

        existing_work2 = self._user_has_work_phone2(user.id)
        if division_name == "IM Claims" and work_phone_override:
            work_phone = work_phone_override
            if existing_work2:
                self.log(f"  Work Phone 2 already set ({existing_work2}) - keeping existing WORK2")
                work_phone2 = ""
            else:
                available_did = self.find_available_did("1484510")
                if available_did:
                    work_phone2 = available_did
                    self.log(f"  IM Claims override set as Work Phone. Assigning DID to Work Phone 2: {work_phone2}")
                else:
                    self.log(
                        "  IM Claims override set as Work Phone. No available DID for Work Phone 2 (484-510 prefix)",
                        "WARNING",
                    )
                    work_phone2 = ""
        elif existing_work2:
            self.log(f"  Work Phone 2 already set ({existing_work2}) - skipping DID assignment")
            work_phone2 = ""
        else:
            available_did = self.find_available_did("1484510")
            if has_work_phone:
                if available_did:
                    work_phone2 = available_did
                    self.log(f"  Existing Work Phone found. Assigning DID as Work Phone 2: {work_phone2}")
                else:
                    self.log("  Existing Work Phone found. No available DID for Work Phone 2 (484-510 prefix)", "WARNING")
            else:
                if available_did:
                    work_phone = available_did
                    self.log(f"  Assigning new DID to Work Phone: {work_phone}")
                else:
                    self.log("No available DID found for Work Phone (484-510 prefix)", "WARNING")

        if work_phone or work_phone2:
            self.set_user_phone_numbers(user, work_phone=work_phone, work_phone2=work_phone2 if work_phone2 else None)

        role_type = row.get("Role", "").strip()
        if role_type:
            self.assign_roles_by_type(user, role_type, division, division_name=division_name)

        work_team = row.get("_work_team")
        if work_team:
            self.add_user_to_work_team(user, work_team)

        extra_skills = row.get("_extra_skills")
        if extra_skills is not None and isinstance(extra_skills, (list, tuple)):
            for skill_name, proficiency in extra_skills:
                extra_skill = self.get_skill_by_name(skill_name)
                if extra_skill:
                    self.assign_skill_to_user(user, extra_skill, proficiency=float(proficiency))
                else:
                    self.log(f"Extra skill '{skill_name}' not found - skipping", "WARNING")

        extra_groups = row.get("_extra_groups")
        if extra_groups is not None and isinstance(extra_groups, (list, tuple)):
            for group_name in extra_groups:
                extra_group = self.get_group_by_name(group_name)
                if extra_group:
                    self.add_user_to_group(extra_group, user, as_owner=False)
                else:
                    self.log(f"Extra group '{group_name}' not found - skipping", "WARNING")

        flag = row.get("_flag", "")
        if flag and division_config.get("flag_prefix_skill_mapping"):
            flag_prefix = flag.split("_")[0] if "_" in flag else ""
            prefix_skill_mapping = division_config["flag_prefix_skill_mapping"]
            if flag_prefix in prefix_skill_mapping:
                prefix_skill_name = prefix_skill_mapping[flag_prefix]
                prefix_skill = self.get_skill_by_name(prefix_skill_name)
                if prefix_skill:
                    self.assign_skill_to_user(user, prefix_skill, proficiency=5.0)
                else:
                    self.log(f"Flag prefix skill '{prefix_skill_name}' not found - skipping", "WARNING")

        # --- SXG ---
        sxg = None
        if skill:
            existing_sxg = self._sxg_has_correct_condition(row["SXG"], skill.name, min_proficiency=1)
            if existing_sxg:
                self.log(f"  SXG '{row['SXG']}' already configured ({skill.name} >= 1) - skipping")
                sxg = existing_sxg
            else:
                sxg = self.create_skill_expression_group(row["SXG"], skill, min_proficiency=1.0, division=division)

        # --- Queue ---
        acw_mode = division_config.get("acw_mode", "OPTIONAL")
        acw_timeout = division_config.get("acw_timeout_seconds")
        existing_queue = self._queue_has_correct_sxg(row["Queue"], sxg)
        if existing_queue:
            self.log(f"  Queue '{row['Queue']}' already configured with correct SXG - skipping")
        else:
            self.create_queue(row["Queue"], division, sxg, acw_mode=acw_mode, acw_timeout_seconds=acw_timeout)

        self.log(f"Completed conversion for: {row['Name']}")

        if role_type == "Agent":
            group_extension = ""
            if group:
                current_group = self.groups_api.get_group(group.id)
                if current_group.addresses:
                    for addr in current_group.addresses:
                        if addr.extension:
                            group_extension = str(addr.extension)
                            break

            self.provisioned_agents.append(
                {
                    "name": row["Name"],
                    "email": row["Email"],
                    "racf": row.get("RACF", ""),
                    "samaccountname": row.get("AD_SamAccountName", ""),
                    "stub": row.get("Stub", ""),
                    "skill": row["Skill"],
                    "group": row["Group"],
                    "sxg": row["SXG"],
                    "queue": row["Queue"],
                    "division": row["Division"],
                    "flag": row.get("_flag", ""),
                    "original_did": row.get("_ad_phone", ""),
                    "has_ad_phone": bool(row.get("_ad_phone", "").strip()),
                    "genesys_did": work_phone or "",
                    "group_extension": group_extension,
                    "prior_division": prior_objects.get("prior_division", ""),
                    "prior_skills": prior_objects.get("prior_skills", []),
                    "prior_groups": prior_objects.get("prior_groups", []),
                    "include_cleanup": prior_objects.get("include_cleanup", False),
                }
            )

        return True

    def generate_conversion_readme_files(self, output_dir, calltypes_table=None, targets_table=None):
        """Generate conversion README files for each converted agent."""
        if not self.provisioned_agents:
            return []

        files_created = []

        for agent in self.provisioned_agents:
            name = agent["name"]
            filename = f"README - Conversion - {name}.txt"
            output_file = os.path.join(output_dir, filename)

            samaccountname = agent.get("samaccountname", "")
            sam_line = f"\nAD Login (SamAccountName): {samaccountname}" if samaccountname else ""

            calltypes_line = calltypes_table if calltypes_table else "(not configured for this division)"
            targets_line = targets_table if targets_table else "(not configured for this division)"

            prior_cleanup_section = ""
            if agent.get("include_cleanup"):
                prior_division = agent.get("prior_division", "")
                prior_skills = agent.get("prior_skills", [])
                prior_groups = agent.get("prior_groups", [])

                skill_lines = "\n".join([f"- {s}" for s in prior_skills]) if prior_skills else "- (none captured)"
                group_lines = "\n".join([f"- {g}" for g in prior_groups]) if prior_groups else "- (none captured)"

                prior_cleanup_section = f"""
AASM CLEANUP ITEMS (PRIOR OBJECTS)
----------------------------------
Agent was previously in division: {prior_division}

Prior skills to review/remove if no longer needed:
{skill_lines}

Prior groups to review/remove if no longer needed:
{group_lines}
"""

            readme_timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            content = f"""Agent Conversion Details
========================
Generated: {readme_timestamp}

Name: {agent['name']}
Email: {agent['email']}{sam_line}
Target Division: {agent['division']}

Genesys Cloud Objects Built/Validated
-------------------------------------
Skill: {agent['skill']}
Group: {agent['group']}
SXG:   {agent['sxg']}
Queue: {agent['queue']}

Phone Notes
-----------
Work Phone reassignment: skipped if existing WORK phone was present.
Phone/station association: existing association left unchanged when found.
New DID assigned during conversion (if needed): {agent['genesys_did'] or '(none)'}
Group extension: {agent['group_extension'] or '(none)'}

Data Tables Updated
-------------------
CallTypes Table: {calltypes_line}
Targets Table:   {targets_line}

{prior_cleanup_section}
Manual Validation
-----------------
- Confirm user is in the target division.
- Confirm auto-answer is OFF.
- Confirm role set is correct for the target division.
- Confirm skill assignment(s), SXG membership rule, group membership, and queue setup.
"""

            with open(output_file, "w", encoding="utf-8") as f:
                f.write(content)

            files_created.append(output_file)
            self.log(f"Generated conversion README: {filename}")

        return files_created

    def update_transfers_table(self, table_name, output_dir):
        """Add a GLIC_Transfers row per agent using division transfers_row_config."""
        if not self.provisioned_agents:
            return

        self.backup_data_table(table_name, output_dir)

        rows_added = 0
        rows_skipped = 0
        for agent in self.provisioned_agents:
            division = agent["division"]
            div_config = DIVISION_CONFIG.get(division, {})
            transfers_config = div_config.get("transfers_row_config")
            if not transfers_config:
                continue

            group_ext = agent.get("group_extension", "")
            stub = agent.get("stub", "")
            if not group_ext or not stub:
                self.log(
                    f"  Skipping GLIC_Transfers for {agent['name']} - missing group_extension or stub",
                    "WARNING",
                )
                continue

            calltype = transfers_config["calltype_prefix"]
            lob = transfers_config["lob"]

            row_data = {
                "key": f"1610199{group_ext}",
                "LOB": lob,
                "CallType": f"{calltype}_{stub}",
            }

            if self._data_table_row_matches(table_name, row_data):
                self.log(f"  GLIC_Transfers row already correct for {agent['name']} - skipping")
                rows_skipped += 1
                continue

            if self.add_row_to_data_table(table_name, row_data):
                rows_added += 1

        self.log(f"Updated Transfers table '{table_name}': {rows_added} added, {rows_skipped} already correct")


def main():
    """Main entry point for conversion flow."""
    args = sys.argv[1:]
    dry_run = "--dry-run" in args
    args = [a for a in args if a != "--dry-run"]

    if len(args) != 1:
        print("Usage: python convert_agents.py [--dry-run] <csv_file | -batch>")
        print("\nCSV Format:")
        print("  Division,RACF,Flag")
        print("\nValid Divisions: Executive Benefits, IM Claims, ASM, AASM")
        print("\nFlag Rules:")
        print("  - Must be empty for: Executive Benefits, ASM")
        print("  - Optional for IM Claims: 10-digit phone number (e.g., 4845551234)")
        print("  - Must be set for AASM")
        print("\nOptions:")
        print("  --dry-run   Validate/look up and print planned changes only; do not modify Genesys")
        sys.exit(1)

    if args[0] in ("-batch", "--batch"):
        csv_file = get_default_input_file(__file__, "csv")
    else:
        csv_file = args[0]
    if not os.path.exists(csv_file):
        print(f"Error: CSV file not found: {csv_file}")
        sys.exit(1)

    start_time = datetime.now()
    print(f"\nScript started at: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Mode: {'DRY-RUN' if dry_run else 'LIVE'}")
    print(f"Input file: {csv_file}")

    try:
        df = pd.read_csv(csv_file, index_col=False)
        required_columns = ["Division", "RACF"]
        missing_columns = [col for col in required_columns if col not in df.columns]
        if missing_columns:
            print(f"Error: Missing required columns: {missing_columns}")
            print(f"Found columns: {list(df.columns)}")
            sys.exit(1)

        if "Flag" not in df.columns:
            df["Flag"] = ""

        print(f"Loaded {len(df)} agents from CSV file")
    except Exception as e:
        print(f"Error reading CSV file: {e}")
        sys.exit(1)

    allowed_divisions = ["ASM", "AASM", "Executive Benefits", "IM Claims"]
    unique_divisions = df["Division"].dropna().astype(str).str.strip().unique().tolist()

    invalid_divisions = [d for d in unique_divisions if d not in allowed_divisions]
    if invalid_divisions:
        print(f"\nError: Supported divisions are only: {allowed_divisions}")
        print(f"Invalid division(s) found: {invalid_divisions}")
        sys.exit(1)

    if len(unique_divisions) > 1:
        print("\nError: All agents in the CSV must be in the same division.")
        print(f"Found multiple divisions: {unique_divisions}")
        sys.exit(1)

    print("\nValidating CSV data...")
    errors = []
    for idx, row in df.iterrows():
        row_num = int(idx) + 2
        division = str(row["Division"]).strip()
        flag = str(row.get("Flag", "")).strip()
        flag_is_empty = not flag or flag.lower() == "nan"

        if division not in DIVISION_CONFIG:
            errors.append(f"Row {row_num}: Invalid division '{division}'. Valid: {list(DIVISION_CONFIG.keys())}")
            continue

        config = DIVISION_CONFIG[division]
        if division == "IM Claims":
            if not flag_is_empty and not is_valid_10_digit_phone(flag):
                errors.append(
                    f"Row {row_num}: IM Claims Flag must be a 10-digit phone number (e.g., 4845551234), got '{flag}'"
                )
        elif config["requires_flag"] and flag_is_empty:
            errors.append(f"Row {row_num}: Division '{division}' requires Flag to be set")
        elif not config["requires_flag"] and not flag_is_empty:
            errors.append(f"Row {row_num}: Division '{division}' requires Flag to be empty (got '{flag}')")

        if not flag_is_empty and "valid_flags" in config:
            valid_flags = config["valid_flags"]
            if flag not in valid_flags:
                errors.append(
                    f"Row {row_num}: Invalid flag '{flag}' for division '{division}'. "
                    f"Valid flags: {valid_flags}"
                )

    if errors:
        print("\nValidation errors:")
        for err in errors:
            print(f"  - {err}")
        sys.exit(1)

    print("  Validation passed!")

    print("\nLooking up users in Active Directory...")
    ad = ADLookup()
    if not ad.connect():
        print("ERROR: Could not connect to Active Directory")
        sys.exit(1)

    df["Name"] = ""
    df["Email"] = ""
    df["Stub"] = ""
    df["Phone"] = ""
    df["Skill"] = ""
    df["Group"] = ""
    df["SXG"] = ""
    df["Queue"] = ""
    df["Role"] = "Agent"
    df["AD_SamAccountName"] = ""
    df["_work_team"] = ""
    df["_extra_skills"] = None
    df["_extra_groups"] = None
    df["_title"] = ""
    df["_department"] = ""
    df["_manager_name"] = ""
    df["_manager_email"] = ""
    df["_ad_phone"] = ""
    df["_flag"] = ""
    df["_work_phone_override"] = ""

    ad_errors = []
    for idx, row in df.iterrows():
        row_num = int(idx) + 2
        racf = str(row["RACF"]).strip()
        division = str(row["Division"]).strip()

        user_info = ad.lookup_user_by_samaccountname(racf)
        if not user_info:
            ad_errors.append(f"Row {row_num}: Could not find RACF '{racf}' in Active Directory")
            continue

        df.at[idx, "Name"] = user_info.get("name") or racf
        df.at[idx, "Email"] = user_info.get("email") or ""
        df.at[idx, "AD_SamAccountName"] = user_info.get("samaccountname") or racf

        email = user_info.get("email") or ""
        stub = email.split("@")[0] if "@" in email else racf
        df.at[idx, "Stub"] = stub

        prefix = DIVISION_CONFIG[division]["prefix"]
        div_config = DIVISION_CONFIG[division]
        flag = str(row.get("Flag", "")).strip()
        if flag.lower() == "nan":
            flag = ""

        if division == "IM Claims" and flag:
            df.at[idx, "_work_phone_override"] = flag

        df.at[idx, "Phone"] = f"{stub}_WebRTC"

        if div_config.get("use_flag_based_skill") and flag:
            df.at[idx, "Skill"] = "__FLAG_BASED__"
            df.at[idx, "SXG"] = "__FLAG_BASED__"
            df.at[idx, "Queue"] = "__FLAG_BASED__"
            df.at[idx, "Group"] = f"{prefix}_{racf}_Group"
            df.at[idx, "_flag"] = flag
        elif div_config.get("use_numbered_skill"):
            df.at[idx, "Skill"] = "__NUMBERED__"
            df.at[idx, "SXG"] = "__NUMBERED__"
            df.at[idx, "Queue"] = "__NUMBERED__"
            df.at[idx, "Group"] = f"{prefix}_{racf}_Group"
        else:
            df.at[idx, "Skill"] = f"{prefix}_{stub}"
            df.at[idx, "Group"] = f"{prefix}_{stub}"
            df.at[idx, "SXG"] = f"{prefix}_SXG_{stub}"
            df.at[idx, "Queue"] = f"{prefix}_Q_{stub}"

        work_team = div_config.get("work_team")
        if work_team:
            df.at[idx, "_work_team"] = work_team

        if division == "ASM":
            manager_name = user_info.get("manager_name") or ""
            if manager_name:
                name_parts = manager_name.strip().split()
                if name_parts:
                    manager_last_name = name_parts[-1]
                    df.at[idx, "_work_team"] = f"ASM_Team_{manager_last_name}"

        extra_skills = div_config.get("extra_skills")
        if extra_skills:
            df.at[idx, "_extra_skills"] = extra_skills

        extra_groups = div_config.get("extra_groups")
        if extra_groups:
            df.at[idx, "_extra_groups"] = extra_groups

        df.at[idx, "_title"] = user_info.get("title") or ""
        df.at[idx, "_department"] = user_info.get("department") or ""
        df.at[idx, "_manager_name"] = user_info.get("manager_name") or ""
        df.at[idx, "_manager_email"] = user_info.get("manager_email") or ""
        df.at[idx, "_ad_phone"] = user_info.get("phone") or ""

        if not df.at[idx, "Email"]:
            ad_errors.append(f"Row {row_num}: AD user '{racf}' has no email; cannot locate existing Genesys user")

    ad.disconnect()

    if ad_errors:
        print("\nAD lookup errors:")
        for err in ad_errors:
            print(f"  - {err}")
        print("\nAborting due to AD lookup failures.")
        sys.exit(1)

    provisioner = GenesysConversionProvisioner(dry_run=dry_run)

    if not provisioner.authenticate():
        sys.exit(1)

    numbered_reserved = {}
    flag_reserved = {}

    for idx, row in df.iterrows():
        if row["Skill"] == "__NUMBERED__":
            division = row["Division"]
            div_config = DIVISION_CONFIG[division]
            skill_prefix = div_config.get("skill_number_prefix", "AASM_")

            reserved_for_prefix = numbered_reserved.setdefault(skill_prefix, set())
            assigned = provisioner.find_next_numbered_skill(skill_prefix, reserved_for_prefix)

            if assigned:
                df.at[idx, "Skill"] = assigned
                df.at[idx, "SXG"] = assigned
                df.at[idx, "Queue"] = assigned
                assigned_num = int(assigned[len(skill_prefix):])
                reserved_for_prefix.add(assigned_num)
                provisioner.log(f"Assigned numbered skill {assigned} to {row['Name']}")
            else:
                provisioner.log(f"Could not assign numbered skill for {row['Name']} - no slots available", "ERROR")
                df.at[idx, "Skill"] = "__FAILED__"
                df.at[idx, "SXG"] = "__FAILED__"
                df.at[idx, "Queue"] = "__FAILED__"

    for idx, row in df.iterrows():
        if row["Skill"] == "__FLAG_BASED__":
            flag = row.get("_flag", "")
            if not flag:
                provisioner.log(f"Could not assign flag-based skill for {row['Name']} - no flag value", "ERROR")
                df.at[idx, "Skill"] = "__FAILED__"
                df.at[idx, "SXG"] = "__FAILED__"
                df.at[idx, "Queue"] = "__FAILED__"
                continue

            prefix = f"{flag}_AASM"
            reserved_for_flag = flag_reserved.setdefault(prefix, set())
            assigned = provisioner.find_next_flag_based_skill(flag, reserved_for_flag)

            if assigned:
                df.at[idx, "Skill"] = assigned
                df.at[idx, "SXG"] = assigned
                df.at[idx, "Queue"] = assigned
                assigned_num = int(assigned[len(prefix):])
                reserved_for_flag.add(assigned_num)
                provisioner.log(f"Assigned flag-based skill {assigned} to {row['Name']}")
            else:
                provisioner.log(
                    f"Could not assign flag-based skill for {row['Name']} (flag={flag}) - no slots available",
                    "ERROR",
                )
                df.at[idx, "Skill"] = "__FAILED__"
                df.at[idx, "SXG"] = "__FAILED__"
                df.at[idx, "Queue"] = "__FAILED__"

    print("\n" + "=" * 80)
    print("CONVERSION PLAN")
    print("=" * 80)
    for _, row in df.iterrows():
        print(f"\n{row['Name']} ({row['RACF']})")
        print(f"  Target Division: {row['Division']}")
        if row.get("_flag"):
            print(f"  Flag:            {row['_flag']}")
        print(f"  Email:           {row['Email']}")
        print(f"  AD Phone:        {row['_ad_phone']}")
        print(f"  Phone Name:      {row['Phone']}")
        print(f"  Skill:           {row['Skill']}")
        print(f"  Group:           {row['Group']}")
        print(f"  SXG:             {row['SXG']}")
        print(f"  Queue:           {row['Queue']}")
    print("\n" + "=" * 80)

    success_count = 0
    fail_count = 0

    for _, row in df.iterrows():
        if row["Skill"] == "__FAILED__":
            provisioner.log(f"Skipping {row['Name']} - skill assignment failed", "ERROR")
            fail_count += 1
            continue

        try:
            if provisioner.convert_agent(row):
                success_count += 1
            else:
                fail_count += 1
        except Exception as e:
            provisioner.log(f"Unexpected error converting {row['Name']}: {e}", "ERROR")
            fail_count += 1

    provisioner.log("\n" + "=" * 60)
    provisioner.log("CONVERSION COMPLETE")
    provisioner.log("=" * 60)
    provisioner.log(f"Successful: {success_count}")
    provisioner.log(f"Failed: {fail_count}")
    provisioner.log(f"Total: {len(df)}")

    if provisioner.provisioned_agents:
        if provisioner.dry_run:
            provisioner.log("\n" + "=" * 60)
            provisioner.log("DRY-RUN COMPLETE")
            provisioner.log("=" * 60)
            provisioner.log("Skipped data table updates and README generation because --dry-run was used")
        else:
            provisioner.log("\n" + "=" * 60)
            provisioner.log("UPDATING DATA TABLES")
            provisioner.log("=" * 60)

            first_division = provisioner.provisioned_agents[0]["division"]
            division_config = DIVISION_CONFIG.get(first_division, {})

            calltypes_table = division_config.get("calltypes_table")
            targets_table = division_config.get("targets_table")

            if calltypes_table:
                provisioner.update_calltypes_table(calltypes_table, OUTPUT_DIR)
            else:
                provisioner.log(f"No CallTypes table configured for division '{first_division}'", "WARNING")

            if targets_table:
                provisioner.update_targets_table(targets_table, OUTPUT_DIR)
            else:
                provisioner.log(f"No Targets table configured for division '{first_division}'", "WARNING")

            agent_info_table = division_config.get("agent_info_table")
            if agent_info_table:
                provisioner.update_agent_info_table(agent_info_table, OUTPUT_DIR)

            transfers_table = division_config.get("transfers_table")
            if transfers_table:
                provisioner.update_transfers_table(transfers_table, OUTPUT_DIR)

            provisioner.generate_calltypes_import(OUTPUT_DIR)
            provisioner.generate_targets_import(OUTPUT_DIR)
            if agent_info_table:
                provisioner.generate_agent_info_import(OUTPUT_DIR)

            provisioner.log("\n" + "=" * 60)
            provisioner.log("GENERATING CONVERSION README FILES")
            provisioner.log("=" * 60)
            provisioner.generate_conversion_readme_files(OUTPUT_DIR, calltypes_table, targets_table)

    end_time = datetime.now()
    elapsed = end_time - start_time
    provisioner.log("\n" + "=" * 60)
    provisioner.log(f"Script completed at: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
    provisioner.log(f"Total elapsed time: {elapsed}")
    provisioner.log("=" * 60)

    provisioner.save_log()


if __name__ == "__main__":
    main()
