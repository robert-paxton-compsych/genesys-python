#!/usr/bin/env python3
"""
Genesys Cloud User Termination Script

This script terminates/deletes a user from Genesys Cloud, first recording
all relevant configuration into a recipe CSV for potential restoration.

Usage:
    python terminate_user.py <email_address>
    python terminate_user.py --dry-run <email_address>
    python terminate_user.py --file terminate.txt
    python terminate_user.py --dry-run --file terminate.txt

Modules:
    - Transcriber: Records all user configuration to a recipe CSV
    - Deleter: Removes user and associated objects (groups, skills, SXGs,
               queues, data table rows) for complex divisions

Requirements:
    - PureCloudPlatformClientV2 SDK
    - python-dotenv
    - ldap3 (for Active Directory lookups)
"""

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import sys
import os
import csv
import re
import urllib.parse
from datetime import datetime
from pathlib import Path
from ldap3 import Server, Connection, ALL, SUBTREE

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

# Output directory
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'output', 'recipes')
os.makedirs(OUTPUT_DIR, exist_ok=True)

# Divisions that require complex object transcription
COMPLEX_DIVISIONS = ['ASM', 'AASM', 'IM Claims', 'Executive Benefits']

print(f"Using Genesys Cloud environment: {env.upper()}")


# =============================================================================
# Active Directory Lookup
# =============================================================================

class ADLookup:
    """Handles Active Directory user lookups via LDAP."""

    def __init__(self):
        self._connection = None
        self._server = None
        self._base_dn = None

    def connect(self):
        """Connect to Active Directory via LDAP."""
        try:
            ad_server = os.environ.get('AD_SERVER')
            ad_base_dn = os.environ.get('AD_BASE_DN')
            ad_user = os.environ.get('AD_USER')
            ad_password = os.environ.get('AD_PASSWORD')

            if not all([ad_server, ad_base_dn, ad_user, ad_password]):
                print("[AD] Missing required AD environment variables:")
                print("     AD_SERVER, AD_BASE_DN, AD_USER, AD_PASSWORD")
                return False

            self._base_dn = ad_base_dn
            self._server = Server(ad_server, get_info=ALL)

            # Convert DOMAIN\user to UPN format if needed
            if '\\' in ad_user:
                parts = ad_user.split('\\')
                username_part = parts[1]
                domain_suffix = '.'.join([dc.split('=')[1] for dc in ad_base_dn.split(',') if dc.upper().startswith('DC=')])
                ad_user = f"{username_part}@{domain_suffix}"

            self._connection = Connection(
                self._server,
                user=ad_user,
                password=ad_password,
                auto_bind=True
            )

            print(f"[AD] Connected to {ad_server}")
            return True

        except Exception as e:
            print(f"[AD] Error connecting to Active Directory: {e}")
            return False

    def disconnect(self):
        """Disconnect from Active Directory."""
        if self._connection:
            try:
                self._connection.unbind()
            except Exception:
                pass
            self._connection = None

    def lookup_user_by_email(self, email):
        """Look up a user in AD by email, returning SamAccountName or None."""
        if not email or not self._connection:
            return None

        email = email.strip().lower()
        try:
            filter_str = f"(&(objectClass=user)(mail={email}))"
            self._connection.search(
                search_base=self._base_dn,
                search_filter=filter_str,
                search_scope=SUBTREE,
                attributes=['sAMAccountName']
            )

            if self._connection.entries:
                entry = self._connection.entries[0]
                samaccountname = getattr(entry, 'sAMAccountName', None)
                if samaccountname and hasattr(samaccountname, 'value'):
                    return samaccountname.value
            return None

        except Exception as e:
            print(f"[AD] Error looking up email {email}: {e}")
            return None


# =============================================================================
# Transcriber Module
# =============================================================================

class Transcriber:
    """Records all user configuration from Genesys Cloud into a recipe CSV."""

    def __init__(self):
        self.api_client = None
        self.users_api = None
        self.routing_api = None
        self.groups_api = None
        self.auth_api = None
        self.architect_api = None
        self.teams_api = None
        self.telephony_api = None
        self.stations_api = None

    def authenticate(self):
        """Authenticate with Genesys Cloud."""
        try:
            PureCloudPlatformClientV2.configuration.host = API_HOST
            self.api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
                CLIENT_ID, CLIENT_SECRET
            )

            self.users_api = PureCloudPlatformClientV2.UsersApi(self.api_client)
            self.routing_api = PureCloudPlatformClientV2.RoutingApi(self.api_client)
            self.groups_api = PureCloudPlatformClientV2.GroupsApi(self.api_client)
            self.auth_api = PureCloudPlatformClientV2.AuthorizationApi(self.api_client)
            self.architect_api = PureCloudPlatformClientV2.ArchitectApi(self.api_client)
            self.teams_api = PureCloudPlatformClientV2.TeamsApi(self.api_client)
            self.telephony_api = PureCloudPlatformClientV2.TelephonyProvidersEdgeApi(self.api_client)
            self.stations_api = PureCloudPlatformClientV2.StationsApi(self.api_client)

            print("Authenticated with Genesys Cloud.")
            return True
        except ApiException as e:
            print(f"Authentication failed: {e}")
            return False

    def find_user_by_email(self, email):
        """Find an active user by email address. Returns user object or None."""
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
            result = self.users_api.post_users_search(search_criteria)
            if result.results and len(result.results) > 0:
                user = result.results[0]
                # Verify user is active
                if hasattr(user, 'state') and user.state and user.state.lower() != 'active':
                    print(f"ERROR: User '{email}' exists but is not Active (state: {user.state})")
                    return None
                return user
            return None
        except ApiException as e:
            print(f"Error searching for user: {e}")
            return None

    def get_user_roles_formatted(self, user_id):
        """Get user roles in format: RoleName: [Div1; Div2],RoleName2: [Div3]"""
        try:
            subject = self.auth_api.get_authorization_subject(user_id)
            role_divisions = {}
            for grant in getattr(subject, 'grants', []):
                role_name = getattr(grant.role, 'name', '') if grant.role else ''
                div_name = getattr(grant.division, 'name', '') if grant.division else ''
                div_name = div_name or 'All Divisions'
                if role_name:
                    role_divisions.setdefault(role_name, []).append(div_name)

            roles_info = [f"{role}: [{'; '.join(divs)}]" for role, divs in role_divisions.items()]
            return ",".join(roles_info)
        except ApiException as e:
            print(f"Error getting roles: {e}")
            return ''

    def get_user_skills_formatted(self, user_id):
        """Get user skills in format: SkillName:Level,SkillName2:Level"""
        try:
            skills_response = self.users_api.get_user_routingskills(user_id)
            if hasattr(skills_response, 'entities') and skills_response.entities:
                return ','.join(
                    f"{getattr(skill, 'name', '')}:{int(getattr(skill, 'proficiency', 0))}"
                    for skill in skills_response.entities
                )
            return ''
        except ApiException as e:
            print(f"Error getting skills: {e}")
            return ''

    def get_user_auto_answer(self, user_id):
        """Get whether auto-answer is enabled for Voice channel."""
        try:
            user_details = self.users_api.get_user(user_id)
            auto_answer = getattr(user_details, 'acd_auto_answer', False)
            return 'yes' if auto_answer else 'no'
        except ApiException as e:
            print(f"Error getting auto-answer: {e}")
            return 'no'

    def get_user_phone_info(self, user_id):
        """Get user's assigned phone (default station name)."""
        try:
            user_station = self.users_api.get_user_station(user_id)
            if hasattr(user_station, 'default_station') and user_station.default_station:
                return user_station.default_station.name or ''
            return ''
        except ApiException:
            return ''

    def get_user_work_phones(self, user_id):
        """Get user's Work Phone and Work Phone 2."""
        phone1 = ''
        phone2 = ''
        try:
            current_user = self.users_api.get_user(user_id, expand=['addresses'])
            for addr in (current_user.addresses or []):
                if hasattr(addr, 'media_type') and addr.media_type == 'PHONE':
                    if hasattr(addr, 'type') and addr.type == 'WORK' and not phone1:
                        phone1 = getattr(addr, 'address', '') or ''
                    elif hasattr(addr, 'type') and addr.type == 'WORK2' and not phone2:
                        phone2 = getattr(addr, 'address', '') or ''
        except ApiException as e:
            print(f"Error getting work phones: {e}")
        return phone1, phone2

    def get_user_work_team(self, user_id):
        """Get the work team the user belongs to."""
        after_cursor = None
        iterations = 0

        while iterations < 20:
            try:
                if after_cursor:
                    all_teams = self.teams_api.get_teams(page_size=100, after=after_cursor)
                else:
                    all_teams = self.teams_api.get_teams(page_size=100)
            except ApiException:
                break

            if not all_teams.entities:
                break

            for team in all_teams.entities:
                try:
                    # Paginate through all team members using cursor-based pagination
                    member_cursor = None
                    found = False
                    while not found:
                        if member_cursor:
                            members = self.teams_api.get_team_members(team.id, page_size=100, after=member_cursor)
                        else:
                            members = self.teams_api.get_team_members(team.id, page_size=100)
                        if not members.entities:
                            break
                        if any(m.id == user_id for m in members.entities):
                            found = True
                            break
                        # Get next cursor from next_uri
                        if hasattr(members, 'next_uri') and members.next_uri:
                            parsed = urllib.parse.urlparse(members.next_uri)
                            params = urllib.parse.parse_qs(parsed.query)
                            member_cursor = params.get('after', [None])[0]
                            if not member_cursor:
                                break
                        else:
                            break
                    if found:
                        return team.name
                except Exception:
                    pass

            # Check for next page cursor
            if hasattr(all_teams, 'next_uri') and all_teams.next_uri:
                parsed = urllib.parse.urlparse(all_teams.next_uri)
                params = urllib.parse.parse_qs(parsed.query)
                after_cursor = params.get('after', [None])[0]
                if not after_cursor:
                    break
            else:
                break
            iterations += 1

        return ''

    def get_user_groups(self, user_id, samaccountname):
        """Get all group memberships, excluding groups whose name contains the SamAccountName."""
        groups = []
        try:
            user_with_groups = self.users_api.get_user(user_id, expand=['groups'])
            if user_with_groups.groups:
                for group in user_with_groups.groups:
                    group_name = getattr(group, 'name', '') or ''
                    # If name not populated from expand, fetch full group details
                    if not group_name and hasattr(group, 'id') and group.id:
                        try:
                            full_group = self.groups_api.get_group(group.id)
                            group_name = full_group.name or ''
                        except ApiException:
                            group_name = ''
                    # Exclude groups containing the SamAccountName
                    if samaccountname and samaccountname.lower() in group_name.lower():
                        continue
                    if group_name:
                        groups.append(group_name)
        except ApiException as e:
            print(f"Error getting groups: {e}")
        return ','.join(groups)

    def get_data_table_rows(self, table_name):
        """Get all rows from a data table with correct column ordering.
        Returns tuple of (rows, columns) where columns is the ordered list of column names."""
        try:
            # Find the table
            page = 1
            table = None
            while True:
                tables = self.architect_api.get_flows_datatables(page_number=page, page_size=100)
                for t in tables.entities or []:
                    if t.name == table_name:
                        table = t
                        break
                if table:
                    break
                if not tables.entities or len(tables.entities) < 100:
                    break
                page += 1
                if page > 10:
                    break

            if not table:
                print(f"  Data table '{table_name}' not found.")
                return [], []

            # Get schema to determine correct column order
            columns = []
            full_table = self.architect_api.get_flows_datatable(table.id, expand='schema')
            if full_table.schema and hasattr(full_table.schema, 'properties') and full_table.schema.properties:
                col_order = []
                for col_name, col_def in full_table.schema.properties.items():
                    if col_name.startswith('_'):
                        continue
                    display_order = 999
                    if isinstance(col_def, dict):
                        display_order = col_def.get('displayOrder', 999)
                    elif hasattr(col_def, 'get'):
                        display_order = col_def.get('displayOrder', 999)
                    else:
                        display_order = getattr(col_def, 'displayOrder', 999) if hasattr(col_def, 'displayOrder') else 999
                    col_order.append((display_order, col_name))
                col_order.sort(key=lambda x: x[0])
                columns = [col_name for _, col_name in col_order]

            # Get all rows
            all_rows = []
            page = 1
            while True:
                rows = self.architect_api.get_flows_datatable_rows(
                    datatable_id=table.id,
                    page_number=page,
                    page_size=500,
                    showbrief=False
                )
                if rows.entities:
                    all_rows.extend(rows.entities)
                if not rows.entities or len(rows.entities) < 500:
                    break
                page += 1
                if page > 100:
                    break

            return all_rows, columns
        except ApiException as e:
            print(f"  Error reading data table '{table_name}': {e}")
            return [], []

    def _row_to_csv(self, row, columns):
        """Convert a row dict to a comma-delimited string using correct column order."""
        if columns:
            values = [str(row.get(col, '')) for col in columns]
        else:
            values = [str(v) for k, v in row.items() if not k.startswith('_')]
        return ','.join(values)

    def find_row_by_key_contains(self, rows, columns, search_value):
        """Find a row where the key (first column) contains search_value.
        Returns the row as a comma-delimited string (CSV writer handles quoting)."""
        for row in rows:
            key = str(row.get('key', ''))
            if search_value.lower() in key.lower():
                return self._row_to_csv(row, columns)
        return ''

    def find_rows_by_key_contains(self, rows, columns, search_value):
        """Find all rows where the key (first column) contains search_value.
        Returns list of (key, csv_string) tuples."""
        results = []
        for row in rows:
            key = str(row.get('key', ''))
            if search_value.lower() in key.lower():
                results.append((key, self._row_to_csv(row, columns)))
        return results

    def find_transfer_row(self, rows, columns, search_value):
        """Find a row in GLIC_Transfers where the CallType column contains search_value.
        Returns the row as a comma-delimited string (CSV writer handles quoting)."""
        for row in rows:
            # Search by column name 'CallType' (case-insensitive key match)
            calltype_val = ''
            for k, v in row.items():
                if k.lower() == 'calltype':
                    calltype_val = str(v)
                    break
            if calltype_val and search_value.lower() in calltype_val.lower():
                return self._row_to_csv(row, columns)
        return ''

    def get_skill_expression_groups_containing(self, name_fragment):
        """Find all skill expression groups whose name contains name_fragment."""
        matching = []
        try:
            try:
                skill_groups = self.routing_api.get_routing_skillgroups(name=name_fragment)
                for sg in skill_groups.entities or []:
                    if name_fragment.lower() in sg.name.lower():
                        matching.append(sg.name)
            except TypeError:
                # If name parameter not supported, get all and filter
                page = 1
                while True:
                    skill_groups = self.routing_api.get_routing_skillgroups(page_number=page, page_size=100)
                    for sg in skill_groups.entities or []:
                        if name_fragment.lower() in sg.name.lower():
                            matching.append(sg.name)
                    if not skill_groups.entities or len(skill_groups.entities) < 100:
                        break
                    page += 1
                    if page > 20:
                        break
        except ApiException as e:
            print(f"  Error searching skill expression groups: {e}")
        return matching

    def get_group_extension(self, group_name):
        """Get the extension of a group by name."""
        try:
            # Search for the group
            page = 1
            while True:
                groups = self.groups_api.get_groups(page_number=page, page_size=100)
                for group in groups.entities or []:
                    if group.name.lower() == group_name.lower():
                        if group.addresses:
                            for addr in group.addresses:
                                if addr.extension:
                                    return str(addr.extension)
                        return ''
                if not groups.entities or len(groups.entities) < 100:
                    break
                page += 1
                if page > 50:
                    break
            return ''
        except ApiException as e:
            print(f"  Error getting group extension: {e}")
            return ''

    def transcribe(self, email, samaccountname):
        """Transcribe all user config into a recipe CSV. Returns the filepath."""
        # Find user
        user = self.find_user_by_email(email)
        if not user:
            print(f"ERROR: User '{email}' not found or not Active in Genesys Cloud.")
            return None

        print(f"Found user: {user.name} (ID: {user.id})")

        # Derive emailbase
        emailbase = email.split('@')[0] if '@' in email else email
        racf = samaccountname.upper() if samaccountname else ''

        # Get division
        division = ''
        if hasattr(user, 'division') and user.division:
            division = user.division.name or ''

        # Get phone numbers
        phone1, phone2 = self.get_user_work_phones(user.id)

        # Get roles and skills
        print("  Retrieving roles...")
        roles_str = self.get_user_roles_formatted(user.id)
        print("  Retrieving skills...")
        skills_str = self.get_user_skills_formatted(user.id)

        # Get auto-answer
        auto_answer = self.get_user_auto_answer(user.id)

        # Get assigned phone
        print("  Retrieving phone/station info...")
        phone_name = self.get_user_phone_info(user.id)

        # Get work team
        print("  Retrieving work team...")
        work_team = self.get_user_work_team(user.id)

        # Get groups (excluding those containing SamAccountName)
        print("  Retrieving group memberships...")
        groups_str = self.get_user_groups(user.id, samaccountname)

        # Build recipe rows
        recipe = [
            ('email', email),
            ('emailbase', emailbase),
            ('name', user.name),
            ('racf', racf),
            ('division', division),
            ('phone1', phone1),
            ('phone2', phone2),
            ('roles', roles_str),
            ('skills', skills_str),
            ('autoanswer', auto_answer),
            ('phone', phone_name),
            ('workteam', work_team),
            ('groups', groups_str),
        ]

        # Complex division-specific transcription
        if division in COMPLEX_DIVISIONS:
            print(f"  Division '{division}' requires complex transcription...")
            complex_rows = self._transcribe_complex(user, division, emailbase, racf, skills_str)
            recipe.extend(complex_rows)

        # Write recipe CSV
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"recipe-{email}-{timestamp}.csv"
        filepath = os.path.join(OUTPUT_DIR, filename)

        with open(filepath, 'w', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            writer.writerow(['object', 'value'])
            for obj, val in recipe:
                writer.writerow([obj, val])

        print(f"\nRecipe written to: {filepath}")
        return filepath

    def _transcribe_complex(self, user, division, emailbase, racf, skills_str):
        """Transcribe complex division-specific objects."""
        rows = []

        # Determine cskill
        cskill = self._find_cskill(division, emailbase, racf, skills_str)
        rows.append(('cskill', cskill))

        # Determine csxg
        csxg = self._find_csxg(division, emailbase, racf, cskill)
        rows.append(('csxg', csxg))

        # Determine cgroup
        cgroup = self._find_cgroup(division, emailbase, racf)
        rows.append(('cgroup', cgroup))

        # Determine cgroupext
        cgroupext = ''
        if cgroup:
            cgroupext = self.get_group_extension(cgroup)
        rows.append(('cgroupext', cgroupext))

        # Determine cqueue
        cqueue = self._find_cqueue(division, emailbase, cskill)
        rows.append(('cqueue', cqueue))

        # Data table lookups
        print("  Reading data tables...")
        search_key = racf if division in ('AASM', 'ASM') else emailbase

        # cdt-calltype
        cdt_calltype = self._find_cdt_calltype(division, search_key)
        rows.append(('cdt-calltype', cdt_calltype))

        # cdt-target1 and cdt-target2
        cdt_target1, cdt_target2 = self._find_cdt_targets(division, search_key, racf)
        rows.append(('cdt-target1', cdt_target1))
        rows.append(('cdt-target2', cdt_target2))

        # cdt-tom
        cdt_tom = self._find_cdt_tom(racf)
        rows.append(('cdt-tom', cdt_tom))

        # cdt-transfers
        cdt_transfers = self._find_cdt_transfers(division, search_key)
        rows.append(('cdt-transfers', cdt_transfers))

        return rows

    def _find_cskill(self, division, emailbase, racf, skills_str):
        """Find the cskill value based on division rules."""
        skills_list = skills_str.split(',') if skills_str else []

        if division in ('AASM', 'ASM'):
            # Skill ending in one or more numerals
            for skill_entry in skills_list:
                skill_name = skill_entry.split(':')[0] if ':' in skill_entry else skill_entry
                if re.search(r'\d+$', skill_name):
                    return skill_name
        elif division in ('Executive Benefits', 'IM Claims'):
            # Skill containing the emailbase
            for skill_entry in skills_list:
                skill_name = skill_entry.split(':')[0] if ':' in skill_entry else skill_entry
                if emailbase.lower() in skill_name.lower():
                    return skill_name
        return ''

    def _find_csxg(self, division, emailbase, racf, cskill):
        """Find the csxg value based on division rules."""
        if division == 'AASM':
            # All skill expression groups whose name contains cskill
            if cskill:
                matches = self.get_skill_expression_groups_containing(cskill)
                return ','.join(matches) if matches else ''
            return ''
        elif division == 'ASM':
            # Same value as cskill
            return cskill
        elif division == 'Executive Benefits':
            return f'GEB_SXG_{emailbase}'
        elif division == 'IM Claims':
            return f'IMClaims_{emailbase}'
        return ''

    def _find_cgroup(self, division, emailbase, racf):
        """Find the cgroup value based on division rules."""
        if division in ('AASM', 'ASM'):
            return f'AASM_{racf}_Group'
        elif division == 'Executive Benefits':
            return f'GEB_{emailbase}'
        elif division == 'IM Claims':
            return f'IMClaims_{emailbase}'
        return ''

    def _find_cqueue(self, division, emailbase, cskill):
        """Find the cqueue value based on division rules."""
        if division in ('AASM', 'ASM'):
            return cskill
        elif division == 'Executive Benefits':
            return f'GEB_Q_{emailbase}'
        elif division == 'IM Claims':
            return f'IMClaims_{emailbase}'
        return ''

    def _find_cdt_calltype(self, division, search_key):
        """Find the cdt-calltype row from the appropriate data table."""
        if division in ('AASM', 'ASM'):
            table_name = 'GLIC_Group_CallTypes'
        elif division == 'Executive Benefits':
            table_name = 'GLIC_Others_CallTypes'
        elif division == 'IM Claims':
            table_name = 'GLIC_BK_CallTypes'
        else:
            return ''

        rows, columns = self.get_data_table_rows(table_name)
        return self.find_row_by_key_contains(rows, columns, search_key)

    def _find_cdt_targets(self, division, search_key, racf):
        """Find cdt-target1 and cdt-target2 from the appropriate Targets table."""
        if division in ('AASM', 'ASM'):
            table_name = 'GLIC_Group_Targets_v1'
        elif division in ('Executive Benefits', 'IM Claims'):
            table_name = 'GLIC_BK_Targets_v1'
        else:
            return '', ''

        rows, columns = self.get_data_table_rows(table_name)
        matching = self.find_rows_by_key_contains(rows, columns, search_key)

        target1 = ''
        target2 = ''

        if division in ('AASM', 'ASM'):
            # Row ending with racf -> target1; row starting with racf -> target2
            for key, csv_str in matching:
                if key.lower().endswith(racf.lower()):
                    target1 = csv_str
                elif key.lower().startswith(racf.lower()):
                    target2 = csv_str
        elif division in ('Executive Benefits', 'IM Claims'):
            # Row NOT ending in _VM -> target1; row ending in _VM -> target2
            for key, csv_str in matching:
                if key.upper().endswith('_VM'):
                    target2 = csv_str
                else:
                    target1 = csv_str

        return target1, target2

    def _find_cdt_tom(self, racf):
        """Find the cdt-tom row from GLIC_TOM_Agent_Info containing racf."""
        if not racf:
            return ''
        rows, columns = self.get_data_table_rows('GLIC_TOM_Agent_Info')
        return self.find_row_by_key_contains(rows, columns, racf)

    def _find_cdt_transfers(self, division, search_key):
        """Find the cdt-transfers row from GLIC_Transfers."""
        rows, columns = self.get_data_table_rows('GLIC_Transfers')
        return self.find_transfer_row(rows, columns, search_key)


# =============================================================================
# Deleter Module
# =============================================================================

class Deleter:
    """Handles the deletion/termination of a Genesys Cloud user and associated objects."""

    def __init__(self, transcriber, dry_run=False):
        self.transcriber = transcriber
        self.dry_run = dry_run
        # Reuse the transcriber's authenticated API instances
        self.users_api = transcriber.users_api
        self.routing_api = transcriber.routing_api
        self.groups_api = transcriber.groups_api
        self.auth_api = transcriber.auth_api
        self.architect_api = transcriber.architect_api
        self.teams_api = transcriber.teams_api
        self.telephony_api = transcriber.telephony_api

    def _log(self, message):
        prefix = "[DRY RUN] " if self.dry_run else ""
        print(f"  {prefix}{message}")

    def delete(self, email, recipe_path):
        """Execute the full deletion workflow using the recipe CSV."""
        print(f"\n[Deleter] {'DRY RUN - no changes will be made' if self.dry_run else 'Executing deletion'}...")
        print(f"  Recipe: {recipe_path}")

        # Parse recipe CSV
        recipe = self._parse_recipe(recipe_path)
        if not recipe:
            print("ERROR: Could not parse recipe CSV.")
            return False

        division = recipe.get('division', '')
        user_id = self._get_user_id(email)
        if not user_id:
            print(f"ERROR: User '{email}' not found in Genesys Cloud.")
            return False

        # Steps 2-7: Common deletion steps for all agents
        self._step2_unassign_phones(user_id)
        self._step3_remove_from_groups(user_id)
        self._step4_remove_from_work_team(user_id)
        self._step5_unassign_skills(user_id)
        self._step6_unassign_roles(user_id)
        self._step7_delete_user(user_id, email)

        # Steps 8-15: Complex agent cleanup
        if division in COMPLEX_DIVISIONS:
            print(f"\n  Complex agent cleanup for division: {division}")
            self._step8_delete_group(recipe.get('cgroup', ''))
            self._step9_delete_skill(recipe.get('cskill', ''))
            self._step10_delete_sxgs(recipe.get('csxg', ''))
            self._step11_delete_queue(recipe.get('cqueue', ''))
            self._step12_delete_tom_row(recipe.get('cdt-tom', ''))
            self._step13_delete_transfers_row(recipe.get('cdt-transfers', ''))
            self._step14_delete_calltypes_row(division, recipe.get('cdt-calltype', ''))
            self._step15_delete_targets_rows(division, recipe.get('cdt-target1', ''), recipe.get('cdt-target2', ''))

        print("\n  Deletion complete." if not self.dry_run else "\n  Dry run complete. No changes were made.")
        return True

    def _parse_recipe(self, recipe_path):
        """Parse the recipe CSV into a dict."""
        recipe = {}
        try:
            with open(recipe_path, 'r', encoding='utf-8') as f:
                reader = csv.reader(f)
                next(reader)  # Skip header
                for row in reader:
                    if len(row) >= 2:
                        recipe[row[0]] = row[1]
        except Exception as e:
            print(f"  Error reading recipe: {e}")
            return None
        return recipe

    def _get_user_id(self, email):
        """Get the user ID from email."""
        try:
            search_criteria = {
                "query": [{"fields": ["email"], "value": email, "type": "EXACT"}]
            }
            result = self.users_api.post_users_search(search_criteria)
            if result.results and len(result.results) > 0:
                return result.results[0].id
            return None
        except ApiException as e:
            print(f"  Error finding user: {e}")
            return None

    def _step2_unassign_phones(self, user_id):
        """Unassign Work Phone and Work Phone 2 from user."""
        self._log("Step 2: Unassigning phone numbers...")
        if self.dry_run:
            return
        try:
            current_user = self.users_api.get_user(user_id, expand=['addresses'])
            # Keep only non-WORK phone addresses
            addresses = []
            for addr in (current_user.addresses or []):
                if hasattr(addr, 'type') and addr.type in ('WORK', 'WORK2'):
                    continue
                addresses.append({
                    'address': addr.address,
                    'display': getattr(addr, 'display', ''),
                    'mediaType': addr.media_type,
                    'type': addr.type,
                    'countryCode': getattr(addr, 'country_code', ''),
                    'extension': getattr(addr, 'extension', '')
                })
            update_body = {
                'version': current_user.version,
                'addresses': addresses
            }
            self.users_api.patch_user(user_id, update_body)
            self._log("  Phone numbers cleared.")
        except ApiException as e:
            self._log(f"  Warning: Could not clear phone numbers: {e}")

    def _step3_remove_from_groups(self, user_id):
        """Remove user from all groups."""
        self._log("Step 3: Removing from all groups...")
        if self.dry_run:
            return
        try:
            user_with_groups = self.users_api.get_user(user_id, expand=['groups'])
            if not user_with_groups.groups:
                self._log("  User is not in any groups.")
                return
            for group in user_with_groups.groups:
                try:
                    # Remove from owners if applicable
                    current_group = self.groups_api.get_group(group.id)
                    if hasattr(current_group, 'owners') and current_group.owners:
                        owner_ids = [o.id for o in current_group.owners if o.id != user_id]
                        if len(owner_ids) < len(current_group.owners):
                            group_update = {
                                "name": current_group.name,
                                "version": current_group.version,
                                "ownerIds": owner_ids
                            }
                            self.groups_api.put_group(group.id, body=group_update)
                            current_group = self.groups_api.get_group(group.id)

                    # Remove from members
                    self.groups_api.delete_group_members(group.id, ids=user_id)
                    group_name = getattr(group, 'name', '') or group.id
                    self._log(f"  Removed from group: {group_name}")
                except ApiException as e:
                    self._log(f"  Warning: Could not remove from group {group.id}: {e}")
        except ApiException as e:
            self._log(f"  Warning: Could not retrieve groups: {e}")

    def _step4_remove_from_work_team(self, user_id):
        """Remove user from any work team."""
        self._log("Step 4: Removing from work teams...")
        if self.dry_run:
            return
        try:
            after_cursor = None
            iterations = 0
            while iterations < 20:
                if after_cursor:
                    all_teams = self.teams_api.get_teams(page_size=100, after=after_cursor)
                else:
                    all_teams = self.teams_api.get_teams(page_size=100)
                if not all_teams.entities:
                    break
                for team in all_teams.entities:
                    try:
                        member_cursor = None
                        found = False
                        while not found:
                            if member_cursor:
                                members = self.teams_api.get_team_members(team.id, page_size=100, after=member_cursor)
                            else:
                                members = self.teams_api.get_team_members(team.id, page_size=100)
                            if not members.entities:
                                break
                            if any(m.id == user_id for m in members.entities):
                                found = True
                                break
                            if hasattr(members, 'next_uri') and members.next_uri:
                                parsed = urllib.parse.urlparse(members.next_uri)
                                params = urllib.parse.parse_qs(parsed.query)
                                member_cursor = params.get('after', [None])[0]
                                if not member_cursor:
                                    break
                            else:
                                break
                        if found:
                            self.teams_api.delete_team_members(team.id, id=user_id)
                            self._log(f"  Removed from work team: {team.name}")
                    except ApiException as e:
                        self._log(f"  Warning: Could not process team {team.name}: {e}")
                    except Exception:
                        pass

                if hasattr(all_teams, 'next_uri') and all_teams.next_uri:
                    parsed = urllib.parse.urlparse(all_teams.next_uri)
                    params = urllib.parse.parse_qs(parsed.query)
                    after_cursor = params.get('after', [None])[0]
                    if not after_cursor:
                        break
                else:
                    break
                iterations += 1
        except ApiException as e:
            self._log(f"  Warning: Could not retrieve work teams: {e}")

    def _step5_unassign_skills(self, user_id):
        """Remove all routing skills from user."""
        self._log("Step 5: Unassigning all skills...")
        if self.dry_run:
            return
        try:
            skills = self.users_api.get_user_routingskills(user_id)
            if not skills.entities:
                self._log("  No skills to remove.")
                return
            for skill in skills.entities:
                try:
                    self.users_api.delete_user_routingskill(user_id, skill.id)
                except ApiException as e:
                    self._log(f"  Warning: Could not remove skill '{skill.name}': {e}")
            self._log(f"  Removed {len(skills.entities)} skills.")
        except ApiException as e:
            self._log(f"  Warning: Could not retrieve skills: {e}")

    def _step6_unassign_roles(self, user_id):
        """Remove all roles from user."""
        self._log("Step 6: Unassigning all roles...")
        if self.dry_run:
            return
        try:
            subject = self.auth_api.get_authorization_subject(user_id)
            if not subject.grants:
                self._log("  No roles to remove.")
                return
            removed = 0
            for grant in subject.grants:
                try:
                    role_id = grant.role.id if grant.role else None
                    division_id = grant.division.id if grant.division else None
                    if role_id and division_id:
                        self.auth_api.delete_authorization_subject_division_role(
                            subject_id=user_id,
                            division_id=division_id,
                            role_id=role_id
                        )
                        removed += 1
                except ApiException:
                    pass
            self._log(f"  Removed {removed} role assignments.")
        except ApiException as e:
            self._log(f"  Warning: Could not retrieve roles: {e}")

    def _step7_delete_user(self, user_id, email):
        """Delete (terminate) the user."""
        self._log(f"Step 7: Deleting user {email}...")
        if self.dry_run:
            return
        try:
            self.users_api.delete_user(user_id)
            self._log("  User deleted.")
        except ApiException as e:
            self._log(f"  ERROR deleting user: {e}")

    # =========================================================================
    # Complex agent steps (8-15)
    # =========================================================================

    def _step8_delete_group(self, group_name):
        """Delete the group listed under cgroup."""
        if not group_name:
            return
        self._log(f"Step 8: Deleting group '{group_name}'...")
        if self.dry_run:
            return
        try:
            group = self._find_group_by_name(group_name)
            if group:
                self.groups_api.delete_group(group.id)
                self._log(f"  Group deleted.")
            else:
                self._log(f"  Group '{group_name}' not found (may already be deleted).")
        except ApiException as e:
            self._log(f"  Warning: Could not delete group: {e}")

    def _step9_delete_skill(self, skill_name):
        """Delete the skill listed under cskill."""
        if not skill_name:
            return
        self._log(f"Step 9: Deleting skill '{skill_name}'...")
        if self.dry_run:
            return
        try:
            skill = self._find_skill_by_name(skill_name)
            if skill:
                self.routing_api.delete_routing_skill(skill.id)
                self._log(f"  Skill deleted.")
            else:
                self._log(f"  Skill '{skill_name}' not found (may already be deleted).")
        except ApiException as e:
            self._log(f"  Warning: Could not delete skill: {e}")

    def _step10_delete_sxgs(self, csxg_value):
        """Delete skill expression groups listed under csxg."""
        if not csxg_value:
            return
        sxg_names = [s.strip() for s in csxg_value.split(',') if s.strip()]
        self._log(f"Step 10: Deleting {len(sxg_names)} skill expression group(s)...")
        if self.dry_run:
            return
        for sxg_name in sxg_names:
            try:
                sxg = self._find_sxg_by_name(sxg_name)
                if sxg:
                    self.routing_api.delete_routing_skillgroup(sxg.id)
                    self._log(f"  Deleted SXG: {sxg_name}")
                else:
                    self._log(f"  SXG '{sxg_name}' not found.")
            except ApiException as e:
                self._log(f"  Warning: Could not delete SXG '{sxg_name}': {e}")

    def _step11_delete_queue(self, queue_name):
        """Delete the queue listed under cqueue."""
        if not queue_name:
            return
        self._log(f"Step 11: Deleting queue '{queue_name}'...")
        if self.dry_run:
            return
        try:
            queue = self._find_queue_by_name(queue_name)
            if queue:
                self.routing_api.delete_routing_queue(queue.id, force_delete=True)
                self._log(f"  Queue deleted.")
            else:
                self._log(f"  Queue '{queue_name}' not found (may already be deleted).")
        except ApiException as e:
            self._log(f"  Warning: Could not delete queue: {e}")

    def _step12_delete_tom_row(self, cdt_tom_value):
        """Delete the row from GLIC_TOM_Agent_Info corresponding to cdt-tom."""
        if not cdt_tom_value:
            return
        # The key is the first value in the comma-delimited string
        row_key = cdt_tom_value.split(',')[0].strip()
        if not row_key:
            return
        self._log(f"Step 12: Deleting row '{row_key}' from GLIC_TOM_Agent_Info...")
        if self.dry_run:
            return
        self._delete_datatable_row('GLIC_TOM_Agent_Info', row_key)

    def _step13_delete_transfers_row(self, cdt_transfers_value):
        """Delete the row from GLIC_Transfers corresponding to cdt-transfers."""
        if not cdt_transfers_value:
            return
        row_key = cdt_transfers_value.split(',')[0].strip()
        if not row_key:
            return
        self._log(f"Step 13: Deleting row '{row_key}' from GLIC_Transfers...")
        if self.dry_run:
            return
        self._delete_datatable_row('GLIC_Transfers', row_key)

    def _step14_delete_calltypes_row(self, division, cdt_calltype_value):
        """Delete the row from the appropriate CallTypes table."""
        if not cdt_calltype_value:
            return
        row_key = cdt_calltype_value.split(',')[0].strip()
        if not row_key:
            return

        if division in ('ASM', 'AASM'):
            table_name = 'GLIC_Group_CallTypes'
        elif division == 'IM Claims':
            table_name = 'GLIC_BK_CallTypes'
        elif division == 'Executive Benefits':
            table_name = 'GLIC_Others_CallTypes'
        else:
            return

        self._log(f"Step 14: Deleting row '{row_key}' from {table_name}...")
        if self.dry_run:
            return
        self._delete_datatable_row(table_name, row_key)

    def _step15_delete_targets_rows(self, division, cdt_target1_value, cdt_target2_value):
        """Delete target rows from the appropriate Targets table."""
        if division in ('ASM', 'AASM'):
            table_name = 'GLIC_Group_Targets_v1'
        elif division == 'IM Claims':
            table_name = 'GLIC_BK_Targets_v1'
        elif division == 'Executive Benefits':
            table_name = 'GLIC_Others_Targets_v1'
        else:
            return

        keys_to_delete = []
        if cdt_target1_value:
            key1 = cdt_target1_value.split(',')[0].strip()
            if key1:
                keys_to_delete.append(key1)
        if cdt_target2_value:
            key2 = cdt_target2_value.split(',')[0].strip()
            if key2:
                keys_to_delete.append(key2)

        if not keys_to_delete:
            return

        self._log(f"Step 15: Deleting {len(keys_to_delete)} row(s) from {table_name}...")
        if self.dry_run:
            return
        for row_key in keys_to_delete:
            self._delete_datatable_row(table_name, row_key)

    # =========================================================================
    # Helper methods
    # =========================================================================

    def _find_group_by_name(self, group_name):
        """Find a group by exact name."""
        page = 1
        while True:
            groups = self.groups_api.get_groups(page_number=page, page_size=100)
            for group in groups.entities or []:
                if group.name.lower() == group_name.lower():
                    return group
            if not groups.entities or len(groups.entities) < 100:
                break
            page += 1
            if page > 50:
                break
        return None

    def _find_skill_by_name(self, skill_name):
        """Find a skill by exact name."""
        try:
            skills = self.routing_api.get_routing_skills(name=skill_name)
            if skills.entities:
                for skill in skills.entities:
                    if skill.name.lower() == skill_name.lower():
                        return skill
        except ApiException:
            pass
        return None

    def _find_sxg_by_name(self, sxg_name):
        """Find a skill expression group by exact name."""
        try:
            try:
                skill_groups = self.routing_api.get_routing_skillgroups(name=sxg_name)
                for sg in skill_groups.entities or []:
                    if sg.name.lower() == sxg_name.lower():
                        return sg
            except TypeError:
                page = 1
                while True:
                    skill_groups = self.routing_api.get_routing_skillgroups(page_number=page, page_size=100)
                    for sg in skill_groups.entities or []:
                        if sg.name.lower() == sxg_name.lower():
                            return sg
                    if not skill_groups.entities or len(skill_groups.entities) < 100:
                        break
                    page += 1
                    if page > 20:
                        break
        except ApiException:
            pass
        return None

    def _find_queue_by_name(self, queue_name):
        """Find a queue by exact name."""
        try:
            queues = self.routing_api.get_routing_queues(name=queue_name)
            if queues.entities:
                for queue in queues.entities:
                    if queue.name.lower() == queue_name.lower():
                        return queue
        except ApiException:
            pass
        return None

    def _get_datatable_id(self, table_name):
        """Get data table ID by name."""
        try:
            page = 1
            while True:
                tables = self.architect_api.get_flows_datatables(page_number=page, page_size=100)
                for table in tables.entities or []:
                    if table.name == table_name:
                        return table.id
                if not tables.entities or len(tables.entities) < 100:
                    break
                page += 1
                if page > 10:
                    break
        except ApiException:
            pass
        return None

    def _delete_datatable_row(self, table_name, row_key):
        """Delete a single row from a data table by key."""
        try:
            table_id = self._get_datatable_id(table_name)
            if not table_id:
                self._log(f"  Data table '{table_name}' not found.")
                return
            self.architect_api.delete_flows_datatable_row(table_id, row_key)
            self._log(f"  Deleted row '{row_key}' from {table_name}.")
        except ApiException as e:
            if '404' in str(e):
                self._log(f"  Row '{row_key}' not found in {table_name} (may already be deleted).")
            else:
                self._log(f"  Warning: Could not delete row '{row_key}' from {table_name}: {e}")


# =============================================================================
# Main
# =============================================================================

def process_single_user(email, dry_run, ad=None, transcriber=None):
    """Process termination for a single user. Returns True on success, False on failure."""
    print(f"\nProcessing termination for: {email}")
    print("-" * 60)

    # AD Lookup
    own_ad = ad is None
    if own_ad:
        ad = ADLookup()
        if not ad.connect():
            print("ERROR: Could not connect to Active Directory.")
            return False

    samaccountname = ad.lookup_user_by_email(email)

    if own_ad:
        ad.disconnect()

    if not samaccountname:
        print(f"ERROR: No Active Directory user found with email '{email}'. Skipping.")
        return False

    print(f"  SamAccountName: {samaccountname}")

    # Transcriber
    own_transcriber = transcriber is None
    if own_transcriber:
        transcriber = Transcriber()
        if not transcriber.authenticate():
            return False

    recipe_path = transcriber.transcribe(email, samaccountname)
    if not recipe_path:
        print(f"ERROR: Transcription failed for '{email}'. Skipping.")
        return False

    # Deleter
    deleter = Deleter(transcriber, dry_run=dry_run)
    deleter.delete(email, recipe_path)
    return True


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description='Genesys Cloud User Termination Script',
        usage='python terminate_user.py [--dry-run] <email_address | --file path | -batch>'
    )
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument('email', nargs='?', help='Email address of the user to terminate')
    group.add_argument('--file', '-f', help='Path to a text file with one email address per line')
    parser.add_argument('--batch', '-batch', action='store_true',
                        help='Use default input file: input/terminate_user.txt')
    parser.add_argument('--dry-run', action='store_true',
                        help='Perform a dry run (transcribe only, no deletions)')

    args = parser.parse_args()
    dry_run = args.dry_run

    if args.batch and (args.file or args.email):
        print("ERROR: -batch cannot be combined with email or --file.")
        sys.exit(1)
    if not args.batch and not args.file and not args.email:
        parser.print_help()
        sys.exit(1)

    # Build list of emails
    if args.batch:
        file_path = get_default_input_file(__file__, "txt")
        if not os.path.isfile(file_path):
            print(f"ERROR: File '{file_path}' not found.")
            sys.exit(1)
        with open(file_path, 'r', encoding='utf-8') as f:
            emails = [line.strip().lower() for line in f if line.strip()]
        if not emails:
            print("ERROR: File is empty.")
            sys.exit(1)
        print(f"Batch mode: {len(emails)} user(s) to process from {file_path}")
    elif args.file:
        file_path = args.file
        if not os.path.isfile(file_path):
            print(f"ERROR: File '{file_path}' not found.")
            sys.exit(1)
        with open(file_path, 'r', encoding='utf-8') as f:
            emails = [line.strip().lower() for line in f if line.strip()]
        if not emails:
            print("ERROR: File is empty.")
            sys.exit(1)
        print(f"Batch mode: {len(emails)} user(s) to process from {file_path}")
    else:
        email = args.email.strip().lower()
        if '@' not in email or '.' not in email.split('@')[1]:
            print(f"ERROR: '{email}' does not appear to be a valid email address.")
            sys.exit(1)
        emails = [email]

    if dry_run:
        print("*** DRY RUN MODE - no changes will be made ***")
    print("=" * 60)

    # Connect to AD and authenticate once for batch efficiency
    ad = ADLookup()
    if not ad.connect():
        print("ERROR: Could not connect to Active Directory. Aborting.")
        sys.exit(1)

    transcriber = Transcriber()
    if not transcriber.authenticate():
        ad.disconnect()
        sys.exit(1)

    # Process each user
    success_count = 0
    fail_count = 0
    for email in emails:
        if '@' not in email or '.' not in email.split('@')[1]:
            print(f"\nERROR: '{email}' is not a valid email address. Skipping.")
            fail_count += 1
            continue
        if process_single_user(email, dry_run, ad=ad, transcriber=transcriber):
            success_count += 1
        else:
            fail_count += 1

    ad.disconnect()

    print("\n" + "=" * 60)
    if len(emails) > 1:
        print(f"Batch complete: {success_count} succeeded, {fail_count} failed out of {len(emails)} total.")
    else:
        print("Done.")


if __name__ == '__main__':
    main()
