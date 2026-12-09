#!/usr/bin/env python3
"""
Genesys Cloud Simple Agent Provisioning Script
Model-Based Agent Cloning

This script provisions agents from a CSV file by cloning settings from a model agent:
- User accounts with Division, Title, Department, Manager from AD
- Roles cloned from Model agent (Agent_Transfer always scoped to ALL divisions)
- Phone (WebRTC or WebRTC - offshore based on division)
- DID assignment (except for Foundever divisions)
- ACD Skills cloned from Model agent
- Auto-Answer setting cloned from Model agent
- Group memberships cloned from Model agent
- Work Team memberships cloned from Model agent

CSV Format:
    Division,RACF,Model

Where:
    - Division: Target division for the new agent
    - RACF: The new user's SamAccountName (AD login)
    - Model: SamAccountName of the agent to use as a pattern

Requirements:
    - PureCloudPlatformClientV2 SDK
    - pandas
    - python-dotenv
    - ldap3 (for Active Directory lookups)
    - Valid Genesys Cloud OAuth credentials with appropriate permissions

Environment Variables for AD:
    - AD_SERVER: LDAP server
    - AD_BASE_DN: Base DN for searches
    - AD_USER: Service account username
    - AD_PASSWORD: Service account password
"""

import os
import sys
import re
import time
import urllib.parse
import pandas as pd
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from datetime import datetime
from ldap3 import Server, Connection, ALL, SUBTREE
from pathlib import Path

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

# Divisions that use offshore WebRTC and don't get DIDs
FOUNDEVER_DIVISIONS = ['Foundever Dental', 'Foundever Retail', 'Foundever Group DI']

# Divisions where skills are always set to level 0
ZERO_SKILL_DIVISIONS = [
    'Foundever Retail', 'Foundever Dental', 'Foundever Group DI',
    'GLIC Dental', 'GLIC Retail', 'GLIC Group DI',
    'NSC'
]

# Output directory for logs
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'output', 'simple-agent-creation')
os.makedirs(OUTPUT_DIR, exist_ok=True)

# Log file
timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
LOG_FILE = os.path.join(OUTPUT_DIR, f"simple_agent_log_{timestamp}.txt")


class ADLookup:
    """Handles Active Directory user lookups via LDAP using the ldap3 library."""
    
    def __init__(self):
        self._cache = {}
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
                print("[AD] Error: Missing AD environment variables")
                return False
            
            self._base_dn = ad_base_dn
            self._server = Server(ad_server, get_info=ALL)
            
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
            except:
                pass
            self._connection = None
    
    @staticmethod
    def _strip_middle_initial(name):
        """Remove middle initial from a name."""
        if not name:
            return ''
        cleaned = re.sub(r'\s+[A-Za-z]\.?\s+', ' ', name)
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        return cleaned
    
    def _search_user(self, filter_str, attributes=None):
        """Execute an LDAP search and return the first matching entry."""
        if not self._connection:
            return None
        
        if attributes is None:
            attributes = [
                'sAMAccountName', 'mail', 'givenName', 'sn', 'displayName',
                'telephoneNumber', 'department', 'title', 'manager'
            ]
        
        try:
            self._connection.search(
                search_base=self._base_dn,
                search_filter=filter_str,
                search_scope=SUBTREE,
                attributes=attributes
            )
            
            if self._connection.entries:
                return self._connection.entries[0]
            return None
            
        except Exception as e:
            print(f"[AD] LDAP search error: {e}")
            return None
    
    def _entry_to_dict(self, entry):
        """Convert an LDAP entry to a user info dictionary."""
        if not entry:
            return None
        
        def get_attr(attr_name):
            try:
                val = entry[attr_name].value
                return val if val else None
            except:
                return None
        
        given = get_attr('givenName') or ''
        surname = get_attr('sn') or ''
        full_name = f"{given} {surname}".strip()
        
        if not full_name:
            display_name = get_attr('displayName') or ''
            full_name = self._strip_middle_initial(display_name)
        
        return {
            'name': full_name,
            'samaccountname': get_attr('sAMAccountName'),
            'email': get_attr('mail'),
            'department': get_attr('department'),
            'title': get_attr('title'),
            'phone': get_attr('telephoneNumber'),
            'manager_dn': get_attr('manager'),
        }
    
    def _lookup_manager_by_dn(self, manager_dn):
        """Look up a manager by their Distinguished Name."""
        if not manager_dn or not self._connection:
            return None
        
        cache_key = f"dn:{manager_dn}"
        if cache_key in self._cache:
            return self._cache[cache_key]
        
        try:
            self._connection.search(
                search_base=manager_dn,
                search_filter='(objectClass=person)',
                search_scope=SUBTREE,
                attributes=['sAMAccountName', 'mail', 'givenName', 'sn', 'displayName']
            )
            
            if self._connection.entries:
                entry = self._connection.entries[0]
                def get_attr(attr_name):
                    try:
                        val = entry[attr_name].value
                        return val if val else None
                    except:
                        return None
                
                given = get_attr('givenName') or ''
                surname = get_attr('sn') or ''
                manager_name = f"{given} {surname}".strip()
                if not manager_name:
                    manager_name = self._strip_middle_initial(get_attr('displayName') or '')
                
                result = {
                    'name': manager_name,
                    'email': get_attr('mail'),
                    'samaccountname': get_attr('sAMAccountName')
                }
                self._cache[cache_key] = result
                return result
            else:
                self._cache[cache_key] = None
                return None
                
        except Exception as e:
            print(f"[AD] Error looking up manager by DN: {e}")
            self._cache[cache_key] = None
            return None
    
    def lookup_user_by_samaccountname(self, samaccountname):
        """Look up a user in AD by their SamAccountName."""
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
            if result.get('manager_dn'):
                manager_info = self._lookup_manager_by_dn(result['manager_dn'])
                if manager_info:
                    result['manager_name'] = manager_info.get('name')
                    result['manager_email'] = manager_info.get('email')
                else:
                    result['manager_name'] = None
                    result['manager_email'] = None
            else:
                result['manager_name'] = None
                result['manager_email'] = None
            
            self._cache[cache_key] = result
            print(f"[AD] Found user: {result['name']} ({result['samaccountname']}) - {result['email']}")
        else:
            print(f"[AD] User not found for SamAccountName: {samaccountname}")
            self._cache[cache_key] = None
        
        return result


class SimpleProvisioner:
    """Handles all Genesys Cloud provisioning operations for simple agents."""
    
    def __init__(self):
        self.api_client = None
        self.users_api = None
        self.routing_api = None
        self.groups_api = None
        self.auth_api = None
        self.telephony_api = None
        self.teams_api = None
        self.stations_api = None
        
        self._divisions_cache = {}
        self._phone_base_cache = {}
        self._sites_cache = {}
        
        self.log_entries = []
        self.provisioned_agents = []
    
    def log(self, message, level="INFO"):
        """Log a message to console and file."""
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        log_line = f"[{timestamp}] [{level}] {message}"
        print(log_line)
        self.log_entries.append(log_line)
    
    def save_log(self):
        """Save log entries to file."""
        with open(LOG_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(self.log_entries))
        print(f"\nLog saved to: {LOG_FILE}")
    
    def authenticate(self):
        """Authenticate with Genesys Cloud."""
        try:
            self.log("Authenticating with Genesys Cloud...")
            PureCloudPlatformClientV2.configuration.host = API_HOST
            self.api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
                CLIENT_ID, CLIENT_SECRET
            )
            
            self.users_api = PureCloudPlatformClientV2.UsersApi(self.api_client)
            self.routing_api = PureCloudPlatformClientV2.RoutingApi(self.api_client)
            self.groups_api = PureCloudPlatformClientV2.GroupsApi(self.api_client)
            self.auth_api = PureCloudPlatformClientV2.AuthorizationApi(self.api_client)
            self.telephony_api = PureCloudPlatformClientV2.TelephonyProvidersEdgeApi(self.api_client)
            self.teams_api = PureCloudPlatformClientV2.TeamsApi(self.api_client)
            self.stations_api = PureCloudPlatformClientV2.StationsApi(self.api_client)
            
            self.log("Authentication successful.")
            return True
        except ApiException as e:
            self.log(f"Authentication failed: {e}", "ERROR")
            return False
    
    def get_division_by_name(self, division_name):
        """Get division by name, with caching."""
        if division_name in self._divisions_cache:
            return self._divisions_cache[division_name]
        
        try:
            divisions = self.auth_api.get_authorization_divisions(name=division_name)
            if divisions.entities:
                for div in divisions.entities:
                    if div.name.lower() == division_name.lower():
                        self._divisions_cache[division_name] = div
                        return div
            self.log(f"Division '{division_name}' not found.", "ERROR")
            return None
        except ApiException as e:
            self.log(f"Error retrieving division '{division_name}': {e}", "ERROR")
            return None
    
    def get_all_divisions(self):
        """Get all divisions in the org."""
        all_divisions = []
        page = 1
        while True:
            divisions = self.auth_api.get_authorization_divisions(page_size=100, page_number=page)
            all_divisions.extend(divisions.entities or [])
            if not divisions.entities or len(divisions.entities) < 100:
                break
            page += 1
            if page > 10:
                break
        return all_divisions
    
    def get_site_by_name(self, site_name):
        """Get site by name, with caching."""
        if site_name in self._sites_cache:
            return self._sites_cache[site_name]
        
        try:
            sites = self.telephony_api.get_telephony_providers_edges_sites()
            for site in sites.entities or []:
                if site.name.lower() == site_name.lower():
                    self._sites_cache[site_name] = site
                    return site
            
            page = 2
            while hasattr(sites, 'page_count') and sites.page_count and page <= sites.page_count:
                sites = self.telephony_api.get_telephony_providers_edges_sites(page_number=page)
                for site in sites.entities or []:
                    if site.name.lower() == site_name.lower():
                        self._sites_cache[site_name] = site
                        return site
                page += 1
            
            self.log(f"Site '{site_name}' not found.", "ERROR")
            return None
        except ApiException as e:
            self.log(f"Error retrieving site '{site_name}': {e}", "ERROR")
            return None
    
    def get_phone_base_settings(self, template_name):
        """Get phone base settings by name."""
        if template_name in self._phone_base_cache:
            return self._phone_base_cache[template_name]
        
        try:
            phone_bases = self.telephony_api.get_telephony_providers_edges_phonebasesettings()
            for pb in phone_bases.entities or []:
                if pb.name.lower() == template_name.lower():
                    self._phone_base_cache[template_name] = pb
                    return pb
            
            page = 2
            while phone_bases.page_count and page <= phone_bases.page_count:
                phone_bases = self.telephony_api.get_telephony_providers_edges_phonebasesettings(page_number=page)
                for pb in phone_bases.entities or []:
                    if pb.name.lower() == template_name.lower():
                        self._phone_base_cache[template_name] = pb
                        return pb
                page += 1
            
            self.log(f"Phone base settings '{template_name}' not found.", "ERROR")
            return None
        except ApiException as e:
            self.log(f"Error retrieving phone base settings: {e}", "ERROR")
            return None
    
    def find_user_by_email(self, email):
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
            result = self.users_api.post_users_search(search_criteria)
            if result.results and len(result.results) > 0:
                return result.results[0]
            return None
        except ApiException as e:
            self.log(f"Error searching for user '{email}': {e}", "ERROR")
            return None
    
    def find_deleted_user_by_email(self, email):
        """Find a deleted user by email address."""
        try:
            page = 1
            total_scanned = 0
            while page <= 50:
                deleted_users = self.users_api.get_users(state='deleted', page_number=page, page_size=100)
                if not deleted_users.entities:
                    break
                
                for user in deleted_users.entities:
                    total_scanned += 1
                    if user.email and user.email.lower() == email.lower():
                        self.log(f"  Found deleted user: {user.name} ({user.email}) after scanning {total_scanned} deleted users")
                        return user
                
                if len(deleted_users.entities) < 100:
                    break
                page += 1
            
            return None
        except ApiException as e:
            self.log(f"Error searching for deleted users: {e}", "WARNING")
            return None
    
    def restore_deleted_user(self, user):
        """Restore a deleted user to active state."""
        try:
            state_body = {'state': 'active'}
            self.users_api.put_user_state(user.id, state_body)
            self.log(f"  Restored deleted user to active state")
            return True
        except ApiException as e:
            self.log(f"Error restoring user: {e}", "ERROR")
            return False
    
    def create_user(self, name, email, division):
        """Create a new user in Genesys Cloud."""
        try:
            user_body = {
                "name": name,
                "email": email,
                "divisionId": division.id
            }
            
            user = self.users_api.post_users(user_body)
            self.log(f"Created user: {name} ({email}) - ID: {user.id}")
            return user
        except ApiException as e:
            self.log(f"Error creating user '{email}': {e}", "ERROR")
            return None
    
    def clear_user_roles(self, user):
        """Remove all roles from a user."""
        try:
            roles = self.auth_api.get_authorization_subject(user.id)
            if not roles.grants:
                self.log(f"  User {user.name} has no roles to remove")
                return True
            
            removed_count = 0
            for grant in roles.grants:
                try:
                    self.auth_api.delete_authorization_subject_division_role(
                        subject_id=user.id,
                        division_id=grant.division.id,
                        role_id=grant.role.id
                    )
                    removed_count += 1
                except:
                    pass
            
            self.log(f"  Removed {removed_count} role assignments from {user.name}")
            return True
        except ApiException as e:
            self.log(f"Error clearing user roles: {e}", "WARNING")
            return False
    
    def clear_user_skills(self, user):
        """Remove all routing skills from a user."""
        try:
            skills = self.users_api.get_user_routingskills(user.id)
            if not skills.entities:
                self.log(f"  User {user.name} has no skills to remove")
                return True
            
            removed_count = 0
            for skill in skills.entities:
                try:
                    self.users_api.delete_user_routingskill(user.id, skill.id)
                    removed_count += 1
                except:
                    pass
            
            self.log(f"  Removed {removed_count} skills from {user.name}")
            return True
        except ApiException as e:
            self.log(f"Error clearing user skills: {e}", "WARNING")
            return False
    
    def clear_user_groups(self, user):
        """Remove user from all groups."""
        try:
            removed_count = 0
            
            # Use expand to get groups directly - much faster
            user_with_groups = self.users_api.get_user(user.id, expand=['groups'])
            
            if user_with_groups.groups:
                for group in user_with_groups.groups:
                    try:
                        self.groups_api.delete_group_members(group.id, ids=user.id)
                        removed_count += 1
                    except:
                        pass
            
            if removed_count == 0:
                self.log(f"  User {user.name} was not in any groups")
            else:
                self.log(f"  Removed {user.name} from {removed_count} groups")
            return True
        except ApiException as e:
            self.log(f"Error clearing user groups: {e}", "WARNING")
            return False
    
    def move_user_to_division(self, user, division):
        """Move a user to a different division."""
        try:
            self.auth_api.post_authorization_division_object(
                division_id=division.id,
                object_type='USER',
                body=[user.id]
            )
            self.log(f"  Moved {user.name} to division '{division.name}'")
            return True
        except ApiException as e:
            self.log(f"Error moving user to division: {e}", "WARNING")
            return False
    
    def set_user_details(self, user, title=None, department=None):
        """Set the user's Title and Department fields."""
        try:
            current_user = self.users_api.get_user(user.id)
            
            update_body = {'version': current_user.version}
            
            if title:
                update_body['title'] = title
                self.log(f"  Setting Title: {title}")
            
            if department:
                update_body['department'] = department
                self.log(f"  Setting Department: {department}")
            
            if 'title' in update_body or 'department' in update_body:
                self.users_api.patch_user(user.id, update_body)
            return True
        except ApiException as e:
            self.log(f"Error setting user details: {e}", "WARNING")
            return False
    
    def set_user_manager(self, user, manager_email):
        """Set the user's manager."""
        if not manager_email:
            return True
        
        try:
            search_criteria = {
                "query": [
                    {
                        "fields": ["email"],
                        "value": manager_email,
                        "type": "EXACT"
                    }
                ]
            }
            manager_search = self.users_api.post_users_search(search_criteria)
            
            if not manager_search.results or len(manager_search.results) == 0:
                self.log(f"  Manager '{manager_email}' not found in Genesys Cloud - skipping manager assignment", "WARNING")
                return False
            
            manager = manager_search.results[0]
            current_user = self.users_api.get_user(user.id)
            
            update_body = {
                'version': current_user.version,
                'manager': manager.id
            }
            
            self.users_api.patch_user(user.id, update_body)
            self.log(f"  Set manager to: {manager.name} ({manager_email})")
            return True
        except ApiException as e:
            self.log(f"Error setting user manager: {e}", "WARNING")
            return False
    
    def get_model_user_roles(self, model_user):
        """Get all role/division assignments for the model user."""
        roles = []
        try:
            auth_subject = self.auth_api.get_authorization_subject(model_user.id)
            if auth_subject.grants:
                for grant in auth_subject.grants:
                    roles.append({
                        'role_id': grant.role.id,
                        'role_name': grant.role.name,
                        'division_id': grant.division.id,
                        'division_name': grant.division.name
                    })
            self.log(f"  Model user has {len(roles)} role assignments")
        except ApiException as e:
            self.log(f"Error getting model user roles: {e}", "WARNING")
        return roles
    
    def clone_roles_to_user(self, user, model_roles, is_agent=True):
        """Clone roles from model to new user.
        
        When is_agent=True, applies agent-specific exceptions:
        - Agent_Transfer is scoped to ALL divisions
        - Secure Pause Role is skipped
        
        When is_agent=False, clones all roles as-is with no exceptions.
        """
        all_divisions = None
        assigned_count = 0
        processed_all_div_roles = set()  # Track roles already assigned to all divisions
        
        for role_info in model_roles:
            role_name = role_info['role_name']
            role_id = role_info['role_id']
            division_id = role_info['division_id']
            division_name = role_info['division_name']
            
            if is_agent:
                # EXCEPTION 2: Skip 'Secure Pause Role'
                if 'secure pause' in role_name.lower():
                    self.log(f"  Skipping role '{role_name}' (excluded)")
                    continue
                
                # EXCEPTION 1: Agent_Transfer always scoped to ALL divisions
                if 'agent transfer' in role_name.lower() or 'agent_transfer' in role_name.lower():
                    # Skip if we already assigned this role to all divisions
                    if role_id in processed_all_div_roles:
                        continue
                    processed_all_div_roles.add(role_id)
                    
                    if all_divisions is None:
                        all_divisions = self.get_all_divisions()
                    
                    for div in all_divisions:
                        try:
                            self.auth_api.post_authorization_subject_division_role(
                                subject_id=user.id,
                                division_id=div.id,
                                role_id=role_id,
                                subject_type='PC_USER'
                            )
                            assigned_count += 1
                        except ApiException as e:
                            if "already exists" not in str(e).lower() and "409" not in str(e):
                                pass
                    
                    self.log(f"  Assigned role '{role_name}' to ALL divisions ({len(all_divisions)})")
                    continue
            
            # Normal role assignment
            try:
                self.auth_api.post_authorization_subject_division_role(
                    subject_id=user.id,
                    division_id=division_id,
                    role_id=role_id,
                    subject_type='PC_USER'
                )
                assigned_count += 1
                self.log(f"  Assigned role '{role_name}' in division '{division_name}'")
            except ApiException as e:
                if "already exists" in str(e).lower() or "409" in str(e):
                    self.log(f"  Role '{role_name}' already assigned in '{division_name}'")
                else:
                    self.log(f"  Error assigning role '{role_name}': {e}", "WARNING")
        
        return assigned_count
    
    def create_phone(self, phone_name, user, site, phone_base):
        """Create a WebRTC phone for the user and set as default station."""
        try:
            # Check if phone already exists
            phones = self.telephony_api.get_telephony_providers_edges_phones(name=phone_name)
            if phones.entities and len(phones.entities) > 0:
                for phone in phones.entities:
                    if phone.name.lower() == phone_name.lower():
                        self.log(f"Phone '{phone_name}' already exists - ID: {phone.id}")
                        # Try to set as default station
                        self._set_default_station(phone, user)
                        return phone
            
            # Get line base settings from the phone base
            line_base_id = None
            try:
                full_phone_base = self.telephony_api.get_telephony_providers_edges_phonebasesetting(phone_base.id)
                if hasattr(full_phone_base, 'lines') and full_phone_base.lines:
                    line_base_obj = full_phone_base.lines[0]
                    if hasattr(line_base_obj, 'line_base_settings') and line_base_obj.line_base_settings:
                        line_base_id = line_base_obj.line_base_settings.id
                    elif hasattr(line_base_obj, 'id'):
                        line_base_id = line_base_obj.id
            except Exception as e:
                self.log(f"Could not get line base settings: {e}", "WARNING")
            
            # Create new phone with lines
            phone_body = {
                "name": phone_name,
                "state": "active",
                "site": {"id": site.id},
                "phoneBaseSettings": {"id": phone_base.id},
                "webRtcUser": {"id": user.id},
                "lines": [
                    {
                        "name": f"{phone_name} - Line 1",
                        "lineBaseSettings": {"id": line_base_id} if line_base_id else None
                    }
                ]
            }
            
            # Remove lineBaseSettings if we couldn't find it
            if not line_base_id:
                phone_body["lines"][0].pop("lineBaseSettings", None)
            
            phone = self.telephony_api.post_telephony_providers_edges_phones(phone_body)
            self.log(f"Created phone: {phone_name} - ID: {phone.id}")
            
            # Brief delay for phone creation to propagate
            time.sleep(1)
            
            # Set as default station
            self._set_default_station(phone, user)
            
            return phone
        except ApiException as e:
            self.log(f"Error creating phone '{phone_name}': {e}", "ERROR")
            return None
    
    def _set_default_station(self, phone, user):
        """Set the phone as default station for user."""
        for attempt in range(5):
            try:
                stations = self.stations_api.get_stations(name=phone.name)
                if stations.entities:
                    for station in stations.entities:
                        if station.name.lower() == phone.name.lower():
                            self.users_api.put_user_station_defaultstation_station_id(
                                user_id=user.id,
                                station_id=station.id
                            )
                            self.log(f"  Set {phone.name} as default station")
                            return True
            except ApiException as e:
                self.log(f"  Error setting default station (attempt {attempt+1}): {e}", "WARNING")
                if attempt < 4:
                    time.sleep(2)
                continue
            
            if attempt < 4:
                time.sleep(2)
            else:
                self.log(f"  Could not find station for phone {phone.name} after 5 attempts", "WARNING")
                return False
        
        return False
    
    def find_available_did(self, prefix):
        """Find an unassigned DID starting with the given prefix."""
        prefix_normalized = prefix.replace('-', '').replace(' ', '').replace('+', '')
        
        page = 1
        while page <= 100:
            try:
                dids = self.telephony_api.get_telephony_providers_edges_didpools_dids(
                    type='ASSIGNED_AND_UNASSIGNED',
                    page_number=page,
                    page_size=100
                )
                
                if not dids.entities:
                    break
                
                for did in dids.entities:
                    owner = getattr(did, 'owner', None)
                    owner_id = getattr(owner, 'id', None) if owner else None
                    if owner_id:
                        continue

                    raw_number = (
                        getattr(did, 'phone_number', None)
                        or getattr(did, 'did', None)
                        or getattr(did, 'number', None)
                    )

                    if not raw_number and hasattr(did, 'to_dict'):
                        did_dict = did.to_dict() or {}
                        raw_number = (
                            did_dict.get('phone_number')
                            or did_dict.get('did')
                            or did_dict.get('number')
                        )

                    if not raw_number:
                        continue

                    phone_number = str(raw_number).replace('+', '').replace('-', '').replace(' ', '')
                    if phone_number.startswith(prefix_normalized):
                        self.log(f"  Found available DID: {raw_number}")
                        return str(raw_number)
                
                if len(dids.entities) < 100:
                    break
                page += 1
                
            except ApiException:
                break
            except Exception as e:
                self.log(f"  Error reading DID pool entry: {e}", "WARNING")
                break
        
        self.log(f"  Warning: No unassigned DID found with prefix {prefix}", "WARNING")
        return None
    
    def set_user_work_phone(self, user, phone_number):
        """Set the user's Work Phone."""
        try:
            current_user = self.users_api.get_user(user.id, expand=['addresses'])
            
            addresses = []
            for addr in (current_user.addresses or []):
                if hasattr(addr, 'type') and addr.type == 'WORK' and hasattr(addr, 'media_type') and addr.media_type == 'PHONE':
                    continue
                addresses.append(addr.to_dict() if hasattr(addr, 'to_dict') else addr)
            
            # Format phone number
            digits = ''.join(filter(str.isdigit, phone_number))
            if len(digits) == 11 and digits.startswith('1'):
                formatted = f"+1 {digits[1:4]}-{digits[4:7]}-{digits[7:11]}"
            elif len(digits) == 10:
                formatted = f"+1 {digits[0:3]}-{digits[3:6]}-{digits[6:10]}"
            else:
                formatted = phone_number
            
            addresses.append({
                'type': 'WORK',
                'mediaType': 'PHONE',
                'address': formatted,
                'display': formatted
            })
            
            update_body = {
                'version': current_user.version,
                'addresses': addresses
            }
            self.users_api.patch_user(user.id, update_body)
            self.log(f"  Set Work Phone: {formatted}")
            return True
        except ApiException as e:
            self.log(f"Error setting work phone: {e}", "WARNING")
            return False
    
    def get_model_user_skills(self, model_user):
        """Get all skills for the model user."""
        skills = []
        try:
            user_skills = self.users_api.get_user_routingskills(model_user.id, page_size=100)
            for skill in (user_skills.entities or []):
                skills.append({
                    'id': skill.id,
                    'name': skill.name,
                    'proficiency': skill.proficiency
                })
            self.log(f"  Model user has {len(skills)} skills")
        except ApiException as e:
            self.log(f"Error getting model user skills: {e}", "WARNING")
        return skills
    
    def clone_skills_to_user(self, user, model_skills, division_name):
        """Clone skills from model to new user."""
        use_zero = (division_name or '').strip().lower() in {
            d.lower() for d in ZERO_SKILL_DIVISIONS
        }
        assigned_count = 0
        
        for skill_info in model_skills:
            try:
                proficiency = 0.0 if use_zero else skill_info['proficiency']
                
                skill_assignment = {
                    "id": skill_info['id'],
                    "proficiency": proficiency
                }
                
                self.users_api.post_user_routingskills(user.id, skill_assignment)
                assigned_count += 1
                self.log(f"  Assigned skill '{skill_info['name']}' at level {proficiency}")
            except ApiException as e:
                if "already has skill" in str(e).lower():
                    self.log(f"  Skill '{skill_info['name']}' already assigned")
                else:
                    self.log(f"  Error assigning skill '{skill_info['name']}': {e}", "WARNING")
        
        return assigned_count
    
    def get_model_user_auto_answer(self, model_user):
        """Get auto-answer setting for the model user."""
        try:
            # Get user with routing status expanded
            user_details = self.users_api.get_user(model_user.id, expand=['routingStatus'])
            # Check for auto-answer in the user's routing settings
            # Auto-answer is typically in station settings, but we'll check routing status
            return getattr(user_details, 'acd_auto_answer', False)
        except ApiException as e:
            self.log(f"Error getting model user auto-answer: {e}", "WARNING")
            return False
    
    def set_user_auto_answer(self, user, auto_answer):
        """Set auto-answer for the user."""
        try:
            current_user = self.users_api.get_user(user.id)
            update_body = {
                'version': current_user.version,
                'acdAutoAnswer': auto_answer
            }
            self.users_api.patch_user(user.id, update_body)
            self.log(f"  Set Auto-Answer: {auto_answer}")
            return True
        except ApiException as e:
            self.log(f"Error setting auto-answer: {e}", "WARNING")
            return False
    
    def get_model_user_groups(self, model_user):
        """Get all groups the model user is a member of."""
        groups = []
        
        try:
            # Use expand to get groups directly - much faster than iterating all groups
            user_with_groups = self.users_api.get_user(model_user.id, expand=['groups'])
            
            if user_with_groups.groups:
                for group in user_with_groups.groups:
                    groups.append({
                        'id': group.id,
                        'name': group.name if hasattr(group, 'name') else None
                    })
            
            self.log(f"  Model user is in {len(groups)} groups")
            return groups
        except ApiException as e:
            self.log(f"Error getting model user groups via expand: {e}", "WARNING")
            # Fall back to slow method if expand fails
            return self._get_user_groups_slow(model_user)
    
    def _get_user_groups_slow(self, user):
        """Fallback: Get groups by iterating all groups (slow)."""
        groups = []
        page = 1
        
        while True:
            try:
                all_groups = self.groups_api.get_groups(page_number=page, page_size=100)
                if not all_groups.entities:
                    break
                
                for group in all_groups.entities:
                    try:
                        members = self.groups_api.get_group_members(group.id, page_size=200)
                        is_member = any(m.id == user.id for m in (members.entities or []))
                        if is_member:
                            groups.append({
                                'id': group.id,
                                'name': group.name
                            })
                    except:
                        pass
                
                if len(all_groups.entities) < 100:
                    break
                page += 1
                if page > 50:
                    break
            except ApiException as e:
                self.log(f"Error getting groups: {e}", "WARNING")
                break
        
        self.log(f"  User is in {len(groups)} groups (slow method)")
        return groups
    
    def add_user_to_groups(self, user, groups):
        """Add user to specified groups."""
        added_count = 0
        
        for group_info in groups:
            try:
                current_group = self.groups_api.get_group(group_info['id'])
                
                member_body = {
                    "memberIds": [user.id],
                    "version": current_group.version
                }
                
                self.groups_api.post_group_members(group_info['id'], member_body)
                added_count += 1
                self.log(f"  Added to group '{group_info['name']}'")
            except ApiException as e:
                if "already" in str(e).lower():
                    self.log(f"  Already in group '{group_info['name']}'")
                else:
                    self.log(f"  Error adding to group '{group_info['name']}': {e}", "WARNING")
        
        return added_count
    
    def get_model_user_work_teams(self, model_user):
        """Get all work teams the model user is a member of."""
        teams = []
        after_cursor = None
        iterations = 0
        
        while iterations < 20:
            try:
                if after_cursor:
                    all_teams = self.teams_api.get_teams(page_size=100, after=after_cursor)
                else:
                    all_teams = self.teams_api.get_teams(page_size=100)
            except ApiException as e:
                self.log(f"Error getting work teams: {e}", "WARNING")
                break
            
            if not all_teams.entities:
                break
            
            for team in all_teams.entities:
                try:
                    members = self.teams_api.get_team_members(team.id, page_size=200)
                    is_member = any(m.id == model_user.id for m in (members.entities or []))
                    if is_member:
                        teams.append({
                            'id': team.id,
                            'name': team.name
                        })
                except:
                    pass
            
            # Check for next page cursor
            if hasattr(all_teams, 'next_uri') and all_teams.next_uri:
                # Extract cursor from next_uri
                parsed = urllib.parse.urlparse(all_teams.next_uri)
                params = urllib.parse.parse_qs(parsed.query)
                after_cursor = params.get('after', [None])[0]
                if not after_cursor:
                    break
            else:
                break
            
            iterations += 1
        
        self.log(f"  Model user is in {len(teams)} work teams")
        return teams
    
    def add_user_to_work_teams(self, user, teams):
        """Add user to specified work teams."""
        added_count = 0
        
        for team_info in teams:
            try:
                member_body = {
                    "memberIds": [user.id]
                }
                
                self.teams_api.post_team_members(team_info['id'], member_body)
                added_count += 1
                self.log(f"  Added to work team '{team_info['name']}'")
            except ApiException as e:
                if "already" in str(e).lower() or "409" in str(e):
                    self.log(f"  Already in work team '{team_info['name']}'")
                else:
                    self.log(f"  Error adding to work team '{team_info['name']}': {e}", "WARNING")
        
        return added_count
    
    def provision_agent(self, row, model_user, model_roles, model_skills, model_auto_answer, model_groups, model_teams):
        """Provision a single agent based on the model."""
        self.log("=" * 60)
        self.log(f"Provisioning agent: {row['Name']}")
        self.log("=" * 60)
        
        division = self.get_division_by_name(row['Division'])
        if not division:
            self.log(f"Division '{row['Division']}' not found", "ERROR")
            return False, None
        
        action = None
        user = None
        
        # Check if user already exists (active)
        existing_user = self.find_user_by_email(row['Email'])
        if existing_user:
            self.log(f"  Active user found: {existing_user.name} ({existing_user.email})")
            action = 'Overwrite Existing'
            user = existing_user
            
            # Clear existing settings
            self.clear_user_roles(user)
            self.clear_user_skills(user)
            self.clear_user_groups(user)
            self.move_user_to_division(user, division)
        else:
            # Check for deleted user
            self.log(f"  Checking for deleted user with email: {row['Email']}")
            deleted_user = self.find_deleted_user_by_email(row['Email'])
            
            if deleted_user:
                self.log(f"Found deleted user '{row['Email']}'. Restoring...")
                if self.restore_deleted_user(deleted_user):
                    time.sleep(2)
                    
                    # Search for restored user
                    for attempt in range(5):
                        self.log(f"  Searching for restored user (attempt {attempt+1}/5)...")
                        user = self.find_user_by_email(row['Email'])
                        if user:
                            break
                        time.sleep(1)
                    
                    if user:
                        self.clear_user_roles(user)
                        self.clear_user_skills(user)
                        self.clear_user_groups(user)
                        self.move_user_to_division(user, division)
                        action = 'Restore from Delete'
                        self.log(f"Restored user: {user.name} ({user.email})")
                    else:
                        self.log(f"Could not find restored user", "ERROR")
                        return False, None
                else:
                    return False, None
            else:
                # Create new user
                user = self.create_user(row['Name'], row['Email'], division)
                if not user:
                    return False, None
                action = 'New build'
        
        # Set user details
        self.set_user_details(user, title=row.get('_title'), department=row.get('_department'))
        self.set_user_manager(user, row.get('_manager_email'))
        
        # Detect agent vs non-agent model based on whether any roles start with "Agent"
        is_agent = any(r['role_name'].lower().startswith('agent') for r in model_roles)
        
        if is_agent:
            # --- Agent provisioning path ---
            # Determine phone base settings and site
            is_foundever = row['Division'] in FOUNDEVER_DIVISIONS
            phone_base_name = 'WebRTC - offshore' if is_foundever else 'WebRTC'
            site_name = 'Non-US' if is_foundever else 'Bethlehem'
            
            # Get site and phone base
            site = self.get_site_by_name(site_name)
            phone_base = self.get_phone_base_settings(phone_base_name)
            
            if site and phone_base:
                phone_name = f"{row['Stub']}_WebRTC"
                self.create_phone(phone_name, user, site, phone_base)
            else:
                self.log(f"Could not create phone - site or phone base not found", "WARNING")
            
            # Assign DID (except for Foundever divisions)
            if not is_foundever:
                available_did = self.find_available_did('1484510')
                if not available_did:
                    available_did = self.find_available_did('1484742')
                if available_did:
                    self.set_user_work_phone(user, available_did)
            
            # Clone roles from model (with agent exceptions)
            self.log(f"Cloning roles from model...")
            self.clone_roles_to_user(user, model_roles, is_agent=True)
            
            # Clone skills from model
            self.log(f"Cloning skills from model...")
            self.clone_skills_to_user(user, model_skills, row['Division'])
            
            # Set auto-answer
            self.set_user_auto_answer(user, model_auto_answer)
            
            # Add to groups
            self.log(f"Adding to groups...")
            self.add_user_to_groups(user, model_groups)
            
            # Add to work teams
            self.log(f"Adding to work teams...")
            self.add_user_to_work_teams(user, model_teams)
        else:
            # --- Non-agent provisioning path ---
            # No phone, DID, skills, auto-answer, or work teams
            self.log(f"Non-agent model detected (no 'Agent' roles) - skipping phone, DID, skills, auto-answer, work teams")
            
            # Clone all roles as-is (no agent exceptions)
            self.log(f"Cloning roles from model...")
            self.clone_roles_to_user(user, model_roles, is_agent=False)
            
            # Add to groups
            self.log(f"Adding to groups...")
            self.add_user_to_groups(user, model_groups)
        
        self.log(f"Completed provisioning for: {row['Name']}")
        
        return True, action
    
    def generate_readme(self, output_dir, model_infos, agents):
        """Generate README file for the batch."""
        readme_timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        output_file = os.path.join(output_dir, f"README_{timestamp}.txt")
        
        content = f"""Simple Agent Provisioning Summary
==================================
Generated: {readme_timestamp}

MODEL AGENT(S)
--------------
"""
        
        for model_racf, model_info in model_infos.items():
            content += f"""
{model_info['name']}
  Email: {model_info['email']}
  RACF:  {model_racf}
"""
        
        content += """
PROVISIONED AGENTS
------------------
"""
        
        for agent in agents:
            content += f"""
{agent['name']}
  Email:    {agent['email']}
  RACF:     {agent['racf']}
  Division: {agent['division']}
  Model:    {agent['model']}
  Action:   {agent['action']}
"""
        
        content += f"""
==================================
Total Agents: {len(agents)}
"""
        
        with open(output_file, 'w', encoding='utf-8') as f:
            f.write(content)
        
        self.log(f"Generated README: {output_file}")
        return output_file


def main():
    """Main entry point."""
    args = sys.argv[1:]
    if len(args) != 1:
        print("Usage: python simple_agents.py <csv_file | -batch>")
        print("\nCSV Format:")
        print("  Division,RACF,Model")
        print("\nWhere:")
        print("  - Division: Target division for the new agent")
        print("  - RACF: The new user's SamAccountName (AD login)")
        print("  - Model: SamAccountName of the agent to use as a pattern")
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
    print(f"Input file: {csv_file}")
    
    # Read CSV
    try:
        df = pd.read_csv(csv_file, index_col=False)
        required_columns = ['Division', 'RACF', 'Model']
        
        missing_columns = [col for col in required_columns if col not in df.columns]
        if missing_columns:
            print(f"Error: Missing required columns: {missing_columns}")
            print(f"Found columns: {list(df.columns)}")
            sys.exit(1)
        
        print(f"Loaded {len(df)} agents from CSV file")
    except Exception as e:
        print(f"Error reading CSV file: {e}")
        sys.exit(1)
    
    # Connect to AD
    print("\nConnecting to Active Directory...")
    ad = ADLookup()
    if not ad.connect():
        print("ERROR: Could not connect to Active Directory")
        sys.exit(1)
    
    # Add columns for AD data
    df['Name'] = ''
    df['Email'] = ''
    df['Stub'] = ''
    df['_title'] = ''
    df['_department'] = ''
    df['_manager_email'] = ''
    
    # Look up all agents in AD
    print("\nLooking up agents in Active Directory...")
    ad_errors = []
    
    for idx, row in df.iterrows():
        racf = str(row['RACF']).strip()
        
        user_info = ad.lookup_user_by_samaccountname(racf)
        if not user_info:
            ad_errors.append(f"Row {idx+2}: Could not find RACF '{racf}' in Active Directory")
            continue
        
        df.at[idx, 'Name'] = user_info['name']
        df.at[idx, 'Email'] = user_info['email']
        
        email = user_info['email'] or ''
        stub = email.split('@')[0] if '@' in email else email
        df.at[idx, 'Stub'] = stub
        
        df.at[idx, '_title'] = user_info.get('title') or ''
        df.at[idx, '_department'] = user_info.get('department') or ''
        df.at[idx, '_manager_email'] = user_info.get('manager_email') or ''
    
    # Get unique models and look them up in AD
    unique_models = df['Model'].dropna().str.strip().unique().tolist()
    print(f"\nLooking up {len(unique_models)} unique Model agent(s) in AD...")
    
    model_ad_cache = {}
    for model_racf in unique_models:
        model_ad_info = ad.lookup_user_by_samaccountname(model_racf)
        if not model_ad_info:
            print(f"ERROR: Model agent '{model_racf}' not found in Active Directory")
            ad.disconnect()
            sys.exit(1)
        model_ad_cache[model_racf] = model_ad_info
    
    ad.disconnect()
    
    if ad_errors:
        print("\nAD lookup errors:")
        for err in ad_errors:
            print(f"  - {err}")
        print("\nAborting due to AD lookup failures.")
        sys.exit(1)
    
    # Initialize provisioner
    provisioner = SimpleProvisioner()
    
    if not provisioner.authenticate():
        sys.exit(1)
    
    # Look up all model users in Genesys and cache their settings
    print(f"\nLocating Model agent(s) in Genesys Cloud and collecting settings...")
    model_genesys_cache = {}
    
    for model_racf, model_ad_info in model_ad_cache.items():
        provisioner.log(f"\nProcessing Model: {model_racf}")
        
        model_user = provisioner.find_user_by_email(model_ad_info['email'])
        if not model_user:
            provisioner.log(f"Model agent '{model_ad_info['email']}' not found in Genesys Cloud", "ERROR")
            sys.exit(1)
        
        provisioner.log(f"  Found: {model_user.name} ({model_user.email})")
        
        # Get model user's settings
        model_roles = provisioner.get_model_user_roles(model_user)
        model_skills = provisioner.get_model_user_skills(model_user)
        model_auto_answer = provisioner.get_model_user_auto_answer(model_user)
        model_groups = provisioner.get_model_user_groups(model_user)
        model_teams = provisioner.get_model_user_work_teams(model_user)
        
        model_genesys_cache[model_racf] = {
            'user': model_user,
            'ad_info': model_ad_info,
            'roles': model_roles,
            'skills': model_skills,
            'auto_answer': model_auto_answer,
            'groups': model_groups,
            'teams': model_teams
        }
    
    # Check for existing active users and prompt
    print("\n" + "=" * 80)
    print("PRE-FLIGHT CHECK")
    print("=" * 80)
    
    existing_active = []
    for idx, row in df.iterrows():
        existing = provisioner.find_user_by_email(row['Email'])
        if existing:
            existing_active.append(row['Name'])
            print(f"  WARNING: {row['Name']} ({row['Email']}) already exists as ACTIVE")
    
    if existing_active:
        print(f"\n{len(existing_active)} agent(s) already exist and will be COMPLETELY REWORKED.")
        print("Their roles, skills, and group memberships will be cleared and rebuilt.")
        confirmation = input("\nType 'YES!' to proceed, or anything else to abort: ")
        if confirmation != 'YES!':
            print("Aborted by user.")
            sys.exit(0)
    
    # Display provisioning plan
    print("\n" + "=" * 80)
    print("PROVISIONING PLAN")
    print("=" * 80)
    
    for model_racf, cache in model_genesys_cache.items():
        model_user = cache['user']
        is_agent_model = any(r['role_name'].lower().startswith('agent') for r in cache['roles'])
        print(f"\nModel: {model_user.name} ({model_racf}) [{'Agent' if is_agent_model else 'Non-Agent'}]")
        print(f"  Roles: {len(cache['roles'])}")
        if is_agent_model:
            print(f"  Skills: {len(cache['skills'])}")
            print(f"  Groups: {len(cache['groups'])}")
            print(f"  Work Teams: {len(cache['teams'])}")
            print(f"  Auto-Answer: {cache['auto_answer']}")
        else:
            print(f"  Groups: {len(cache['groups'])}")
            print(f"  (Non-agent: skipping phone, DID, skills, auto-answer, work teams)")
    
    print("\nAgents to provision:")
    for idx, row in df.iterrows():
        print(f"\n{row['Name']} ({row['RACF']})")
        print(f"  Division: {row['Division']}")
        print(f"  Email:    {row['Email']}")
        print(f"  Model:    {row['Model']}")
    print("\n" + "=" * 80)
    
    # Process each agent
    success_count = 0
    fail_count = 0
    provisioned_agents = []
    
    for index, row in df.iterrows():
        try:
            model_racf = str(row['Model']).strip()
            cache = model_genesys_cache[model_racf]
            
            success, action = provisioner.provision_agent(
                row, cache['user'], cache['roles'], cache['skills'],
                cache['auto_answer'], cache['groups'], cache['teams']
            )
            
            if success:
                success_count += 1
                provisioned_agents.append({
                    'name': row['Name'],
                    'email': row['Email'],
                    'racf': row['RACF'],
                    'division': row['Division'],
                    'model': model_racf,
                    'action': action
                })
            else:
                fail_count += 1
        except Exception as e:
            provisioner.log(f"Unexpected error provisioning {row['Name']}: {e}", "ERROR")
            fail_count += 1
    
    # Summary
    provisioner.log("\n" + "=" * 60)
    provisioner.log("PROVISIONING COMPLETE")
    provisioner.log("=" * 60)
    provisioner.log(f"Successful: {success_count}")
    provisioner.log(f"Failed: {fail_count}")
    provisioner.log(f"Total: {len(df)}")
    
    # Generate README
    if provisioned_agents:
        model_infos = {}
        for model_racf, cache in model_genesys_cache.items():
            model_infos[model_racf] = {
                'name': cache['user'].name,
                'email': cache['ad_info']['email']
            }
        provisioner.generate_readme(OUTPUT_DIR, model_infos, provisioned_agents)
    
    # Log elapsed time
    end_time = datetime.now()
    elapsed = end_time - start_time
    provisioner.log("\n" + "=" * 60)
    provisioner.log(f"Script completed at: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
    provisioner.log(f"Total elapsed time: {elapsed}")
    provisioner.log("=" * 60)
    
    provisioner.save_log()


if __name__ == "__main__":
    main()
