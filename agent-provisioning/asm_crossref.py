#!/usr/bin/env python3
"""
ASM + AASM Cross-Reference Report

Generates an XLSX listing every user in the ASM and AASM divisions with their
skills, mailbox group, desk partners, and other group memberships.

Output columns:
    A  DIVISION                - Division name (ASM or AASM)
    B  Name                    - Display name
    C  Email                   - Email address
    D  RACF ID                 - SamAccountName from Active Directory
    E  Leader                  - Manager name from Active Directory
    F  Auto-Answer             - YES if ACD auto-answer is enabled, otherwise NO
    G  Skills                  - skill1:prof,skill2:prof (bulk-import format)
    H  Mailbox group           - <DIVISION>_{SamAccountName}_Group
    I  Other Access to Mailbox - Other members of the mailbox group (comma-separated)
    J  Other Group Membership  - All other groups the user belongs to (comma-separated)
"""

import os
import sys
from datetime import datetime

import openpyxl
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from PureCloudPlatformClientV2.rest import ApiException

from complex_agents import ADLookup, GenesysProvisioner


OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "output",
    "asm-aasm-crossref",
)
os.makedirs(OUTPUT_DIR, exist_ok=True)

TARGET_DIVISIONS = ["ASM", "AASM"]


def get_division_users(provisioner, division_id):
    """Return all active users in the given division via search."""
    users = []
    page = 1
    while True:
        search_body = {
            "query": [
                {
                    "fields": ["divisionId"],
                    "value": division_id,
                    "type": "EXACT",
                }
            ],
            "sortOrder": "ASC",
            "sortBy": "name",
            "pageSize": 100,
            "pageNumber": page,
        }
        try:
            result = provisioner.users_api.post_users_search(search_body)
        except ApiException as e:
            print(f"Error searching users in division: {e}")
            break

        if not result.results:
            break

        users.extend(result.results)

        if len(result.results) < 100:
            break
        page += 1

    return users


def get_user_skills(provisioner, user_id):
    """Return list of (skill_name, proficiency) for a user."""
    skills = []
    try:
        result = provisioner.users_api.get_user_routingskills(user_id, page_size=100)
        for s in result.entities or []:
            skills.append((s.name, s.proficiency))
    except ApiException as e:
        print(f"  Warning: Could not fetch skills for {user_id}: {e}")
    return skills


def build_group_cache(provisioner):
    """Fetch all groups and their members into a local cache.

    Returns:
        groups_by_id   - {group_id: {'name': str, 'member_ids': [str]}}
        groups_by_name - {group_name_lower: group_id}
    """
    groups_by_id = {}
    groups_by_name = {}
    page = 1

    print("Building group cache...")
    while True:
        try:
            groups = provisioner.groups_api.get_groups(page_number=page, page_size=100)
        except ApiException as e:
            print(f"Error fetching groups page {page}: {e}")
            break

        if not groups.entities:
            break

        for g in groups.entities:
            groups_by_id[g.id] = {"name": g.name, "member_ids": []}
            groups_by_name[g.name.lower()] = g.id

        if len(groups.entities) < 100:
            break
        page += 1

    print(f"  Cached {len(groups_by_id)} groups. Fetching members...")

    for gid, ginfo in groups_by_id.items():
        member_page = 1
        while True:
            try:
                members = provisioner.groups_api.get_group_members(
                    gid, page_size=100, page_number=member_page
                )
            except ApiException as e:
                print(f"  Warning: Could not fetch members for group '{ginfo['name']}': {e}")
                break

            if not members.entities:
                break

            ginfo["member_ids"].extend([m.id for m in members.entities])

            if len(members.entities) < 100:
                break
            member_page += 1

    print("  Group cache complete.")
    return groups_by_id, groups_by_name


def format_skills(skill_list):
    """Format skill list as skill1:prof,skill2:prof (no spaces)."""
    parts = []
    for name, prof in sorted(skill_list, key=lambda x: x[0].lower()):
        prof_int = int(prof) if prof == int(prof) else prof
        parts.append(f"{name}:{prof_int}")
    return ",".join(parts)


def resolve_mailbox_group_id(groups_by_id, groups_by_name, division_name, samaccountname):
    """Resolve a user's mailbox group id across division-specific naming variants.

    Preferred pattern:
        <DIVISION>_<samaccountname>_Group

    Fallbacks handle legacy/non-uniform patterns while still requiring both:
        - group name starts with the division prefix
        - group name contains the RACF id and includes "group"
    """
    if not samaccountname:
        return None, ""

    division_prefix = f"{division_name}_".lower()
    sam_lower = samaccountname.lower()

    # Fast exact lookup for the standard pattern.
    expected_name = f"{division_name}_{samaccountname}_Group"
    expected_id = groups_by_name.get(expected_name.lower())
    if expected_id:
        return expected_id, groups_by_id[expected_id]["name"]

    # Fallback: tolerate division-specific mailbox naming differences.
    # Pass 1: strict to the current division prefix.
    def collect_candidates(allowed_prefixes):
        matches = []
        for gid, ginfo in groups_by_id.items():
            gname_lower = ginfo["name"].lower()
            if not any(gname_lower.startswith(pfx) for pfx in allowed_prefixes):
                continue
            if sam_lower not in gname_lower:
                continue
            if "group" not in gname_lower:
                continue
            matches.append((gid, ginfo["name"]))
        return matches

    candidates = collect_candidates([division_prefix])

    # Pass 2: if none found, allow known mailbox prefixes across divisions.
    if not candidates:
        candidates = collect_candidates(["asm_", "aasm_"])

    if not candidates:
        return None, expected_name

    # Prefer candidates that explicitly end in '_group'.
    ending_candidates = [c for c in candidates if c[1].lower().endswith("_group")]
    if len(ending_candidates) == 1:
        return ending_candidates[0]
    if len(ending_candidates) > 1:
        candidates = ending_candidates

    # Prefer groups that match the requested division prefix when tied.
    same_division_candidates = [
        c for c in candidates if c[1].lower().startswith(division_prefix)
    ]
    if same_division_candidates:
        candidates = same_division_candidates

    # Deterministic fallback when more than one match exists.
    candidates.sort(key=lambda x: x[1].lower())
    return candidates[0]


def get_users_for_divisions(provisioner, division_names):
    """Return users from all requested divisions tagged with division name."""
    users_with_division = []
    for division_name in division_names:
        division = provisioner.get_division_by_name(division_name)
        if not division:
            print(f"WARNING: Could not find {division_name} division in Genesys Cloud.")
            continue

        print(f"{division_name} division ID: {division.id}")
        division_users = get_division_users(provisioner, division.id)
        print(f"Found {len(division_users)} users in {division_name} division.")

        for user in division_users:
            users_with_division.append((division_name, user))

    return users_with_division


def main():
    start_time = datetime.now()
    print("ASM + AASM Cross-Reference Report")
    print(f"Started: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")

    # --- Genesys authentication ---
    provisioner = GenesysProvisioner()
    if not provisioner.authenticate():
        print("ERROR: Genesys authentication failed.")
        sys.exit(1)

    # --- Get users in target divisions ---
    users_with_division = get_users_for_divisions(provisioner, TARGET_DIVISIONS)
    print(f"Total users across {', '.join(TARGET_DIVISIONS)}: {len(users_with_division)}")
    if not users_with_division:
        print("Nothing to report.")
        sys.exit(0)

    # --- Connect to AD ---
    ad = ADLookup()
    if not ad.connect():
        print("ERROR: Could not connect to Active Directory.")
        sys.exit(1)

    # --- Build group cache (one pass) ---
    groups_by_id, groups_by_name = build_group_cache(provisioner)

    # Build reverse index: user_id -> [group_ids]
    user_groups = {}
    for gid, ginfo in groups_by_id.items():
        for mid in ginfo["member_ids"]:
            user_groups.setdefault(mid, []).append(gid)

    # --- Collect data per user ---
    rows = []
    for i, (division_name, user) in enumerate(users_with_division, 1):
        print(f"  [{i}/{len(users_with_division)}] {division_name} - {user.name} ({user.email})")

        # AD lookup by email
        ad_info = ad.lookup_user_by_email(user.email)
        samaccountname = ad_info.get("samaccountname", "") if ad_info else ""
        manager_name = ad_info.get("manager_name", "") if ad_info else ""

        auto_answer = getattr(user, "acd_auto_answer", None)
        if auto_answer is None:
            try:
                auto_answer = provisioner.users_api.get_user(user.id).acd_auto_answer
            except ApiException as e:
                print(f"  Warning: Could not fetch auto-answer for {user.id}: {e}")
        auto_answer_str = "YES" if auto_answer else "NO"

        # Skills
        skill_list = get_user_skills(provisioner, user.id)
        skills_str = format_skills(skill_list)

        # Mailbox group
        mailbox_gid, mailbox_group_name = resolve_mailbox_group_id(
            groups_by_id, groups_by_name, division_name, samaccountname
        )

        # Desk partners (members of mailbox group other than this user)
        desk_partners = ""
        if mailbox_gid and mailbox_gid in groups_by_id:
            partner_ids = [
                mid for mid in groups_by_id[mailbox_gid]["member_ids"] if mid != user.id
            ]
            # Resolve partner names from the user list or cache
            partner_names = []
            for pid in partner_ids:
                # Try to find among fetched users first
                found = next((u.name for _, u in users_with_division if u.id == pid), None)
                if not found:
                    try:
                        partner_user = provisioner.users_api.get_user(pid)
                        found = partner_user.name
                    except ApiException:
                        found = pid
                partner_names.append(found)
            desk_partners = ", ".join(sorted(partner_names))

        # Other groups (asm groups only, minus the mailbox group)
        other_groups = []
        for gid in user_groups.get(user.id, []):
            if gid == mailbox_gid:
                continue
            gname = groups_by_id[gid]["name"]
            gname_lower = gname.lower()
            if gname_lower.startswith("aasm") or gname_lower.startswith("asm"):
                other_groups.append(gname)
        other_groups_str = ", ".join(sorted(other_groups))

        rows.append(
            {
                "DIVISION": division_name,
                "Name": user.name,
                "Email": user.email,
                "RACF ID": samaccountname or "",
                "Leader": manager_name or "",
                "Auto-Answer": auto_answer_str,
                "Skills": skills_str,
                "Mailbox group": mailbox_group_name,
                "Other Access to Mailbox": desk_partners,
                "Other Group Membership": other_groups_str,
            }
        )

    ad.disconnect()

    # --- Write XLSX ---
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = os.path.join(OUTPUT_DIR, f"ASM_AASM_CrossRef_{timestamp}.xlsx")

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "ASM AASM Cross-Reference"

    headers = [
        "DIVISION",
        "Name",
        "Email",
        "RACF ID",
        "Leader",
        "Auto-Answer",
        "Skills",
        "Mailbox group",
        "Other Access to Mailbox",
        "Other Group Membership",
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    # Collect all leader names for red-highlight matching in column I
    all_leaders = {r["Leader"] for r in rows if r["Leader"]}
    red_font = InlineFont(color="FF0000")
    default_font = InlineFont()

    for row_data in rows:
        ws.append([row_data[h] for h in headers])

        # Apply red formatting to names in column I that match a Leader
        mailbox_col = headers.index("Other Access to Mailbox") + 1
        cell = ws.cell(row=ws.max_row, column=mailbox_col)
        raw = row_data["Other Access to Mailbox"]
        if raw and all_leaders:
            names = [n.strip() for n in raw.split(",")]
            has_leader = any(n in all_leaders for n in names)
            if has_leader:
                parts = []
                for j, name in enumerate(names):
                    prefix = ", " if j > 0 else ""
                    if name in all_leaders:
                        if prefix:
                            parts.append(TextBlock(default_font, prefix))
                        parts.append(TextBlock(red_font, name))
                    else:
                        parts.append(TextBlock(default_font, prefix + name))
                cell.value = CellRichText(*parts)

    # Freeze top row and add auto-filters
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}1"

    # Auto-size columns
    for col in ws.columns:
        max_len = 0
        col_letter = col[0].column_letter
        for cell in col:
            if cell.value:
                max_len = max(max_len, len(str(cell.value)))
        ws.column_dimensions[col_letter].width = min(max_len + 2, 60)

    wb.save(output_file)

    end_time = datetime.now()
    elapsed = end_time - start_time
    print(f"\nReport saved to: {output_file}")
    print(f"Rows: {len(rows)}")
    print(f"Elapsed: {elapsed}")


if __name__ == "__main__":
    main()
