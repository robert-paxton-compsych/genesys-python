#!/usr/bin/env python3
"""
Genesys Cloud Complex Agent Provisioning Script
for ASM, AASM, IM Claims, and Executive Benefits Divisions

This script provisions agents from a CSV file, creating:
- User accounts with Work Phone and Work Phone 2 contact info
- WebRTC phones (Bethlehem location)
- Skills (assigned at level 5)
- Groups (user as Admin + User, calls enabled with extension)
- Skill Expression Groups (membership: skill level >= 1)
- Queues (with SXG membership)

CSV Format:
    Division,RACF,Flag

Where:
    - Division: One of 'Executive Benefits', 'IM Claims', 'ASM', 'AASM'
    - RACF: The user's SamAccountName (AD login). Name, email, phone, title,
            department, and manager are looked up from AD.
    - Flag:
        - Executive Benefits / ASM: must be empty
        - IM Claims: optional 10-digit phone override (e.g., 4845551234)
        - AASM: must be a valid AASM flag value

AD Lookup Values:
    - Name: Built from givenName + surname (middle initials stripped)
    - Email: emailAddress (mail attribute)
    - Work Phone 2: telephoneNumber (Main phone from AD)
    - Title: title
    - Department: department
    - Manager: manager (resolved to email for Genesys lookup)

Derived Values (except for AASM or ASM):
    - Phone: {stub}_WebRTC
    - Skill: {PREFIX}_{stub}        (e.g., GEB_kevin_louis)
    - Group: {PREFIX}_{stub}        (e.g., GEB_kevin_louis)
    - SXG:   {PREFIX}_SXG_{stub}    (e.g., GEB_SXG_kevin_louis)
    - Queue: {PREFIX}_Q_{stub}      (e.g., GEB_Q_kevin_louis)

Division Prefixes:
    - Executive Benefits -> GEB
    - IM Claims -> IMClaims
    - ASM -> ASM
    - AASM -> AASM

Requirements:
    - PureCloudPlatformClientV2 SDK
    - pandas
    - python-dotenv
    - ldap3 (for Active Directory lookups)
    - Valid Genesys Cloud OAuth credentials with appropriate permissions

Environment Variables for AD:
    - AD_SERVER: LDAP server (e.g., ldap://dc.glic.com or ldaps://dc.glic.com:636)
    - AD_BASE_DN: Base DN for searches (e.g., DC=glic,DC=com)
    - AD_USER: Service account username (e.g., GLIC\\svc_account or svc_account@glic.com)
    - AD_PASSWORD: Service account password
"""

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import pandas as pd
import sys
import os
import json
import time
import re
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

# Location and phone template names (adjust as needed)
PHONE_LOCATION_NAME = "Remote - NA"
PHONE_TEMPLATE_NAME = "WebRTC"  # May need to adjust to exact template name

# =============================================================================
# DIVISION CONFIGURATION
# =============================================================================
# This dictionary defines all division-specific settings in one place.
# When adding a new division or modifying existing settings, update this config.
#
# Each division has:
#   - prefix: Used to build object names (Skill, Group, SXG, Queue)
#   - requires_flag: Whether the Flag column must be non-empty in the CSV
#   - calltypes_table: Name of the CallTypes data table (or None if not configured)
#   - targets_table: Name of the Targets data table (or None if not configured)
#   - work_team: Optional work team to add the user to
#   - targets_row_config: Division-specific values for the Targets table main row
#       - profile_treatment: The profile_treatment column value
#       - message: The message column value (empty string for null)
#       - overflow_target: The overflow_target value (use '{skill}' as placeholder)
#       - target_unstaffed_overflow: The target_unstaffed_overflow value
#       - target_unstaffed_check: Boolean for target_unstaffed_check column
# =============================================================================
DIVISION_CONFIG = {
    'Executive Benefits': {
        'prefix': 'GEB',
        'requires_flag': False,
        'calltypes_table': 'GLIC_Others_CallTypes',
        'targets_table': 'GLIC_Others_Targets_v1',
        'transfers_table': 'GLIC_Transfers',
        'transfers_row_config': {
            'lob': 'EB_EnrollSupport',
            'calltype_prefix': 'GEB',
        },
        'targets_row_config': {
            'profile_treatment': 'Enrollment_Support',
            'message': 'enrollsupport_xfer_msg',
            'overflow_target': 'ExecutiveBenefits_VM',
            'target_unstaffed_overflow': 'ExecutiveBenefits_VM',
            'target_unstaffed_check': True,
        },
    },
    'IM Claims': {
        'prefix': 'IMClaims',
        'requires_flag': False,
        'calltypes_table': 'GLIC_BK_CallTypes',
        'targets_table': 'GLIC_BK_Targets_v1',
        'transfers_table': 'GLIC_Transfers',
        'transfers_row_config': {
            'lob': 'IM_ClaimsDI_VM',
            'calltype_prefix': 'IMClaims',
        },
        'work_team': 'No Recording - IM DI Claims',
        'extra_skills': [  # Additional skills to assign at level 0
            ('CLM_Intake', 0),
            ('CLM_DI_Claims', 0),
        ],
        'extra_groups': [  # Additional groups to add the agent to
            'CLM_Unstaffed_Group',
        ],
        'targets_row_config': {
            'profile_treatment': 'Broker_AASM',
            'message': '',
            'overflow_target': '{skill}_VM',  # {skill} will be replaced with actual skill name
            'target_unstaffed_overflow': '',
            'target_unstaffed_check': False,
        },
    },
    'ASM': {
        'prefix': 'AASM',  # ASM uses AASM prefix for naming
        'requires_flag': False,
        'calltypes_table': 'GLIC_Group_CallTypes',
        'targets_table': 'GLIC_Group_Targets_v1',
        'transfers_table': 'GLIC_Transfers',
        'transfers_row_config': {
            'lob': 'GRP_Admin',
            'calltype_prefix': 'AASM',
        },
        'agent_info_table': 'GLIC_TOM_Agent_Info',  # ASM-specific agent info table
        'use_numbered_skill': True,  # ASM uses numbered skills like AASM_01, AASM_02
        'skill_number_prefix': 'AASM_',  # Prefix for numbered skills
        'acw_mode': 'MANDATORY_TIMEOUT',  # Mandatory,Discretionary
        'calltypes_row_config': {
            'timezone': 'America/New_York',
            'initial_priority': 3,
            'transfer_priority': 5,
            'profile_timings_prefix': 'MF_7_830:AASM_',  # + RACF
            'exception_profile': 'Broker',
            'holiday_profile': 'ET_NSC_Holidays',
            'businesshours_flag': True,
            'holiday_flag': False,
            'exception_flag': False,
            'unstaffed_flag': False,
            'custom_attach': False,
            'holiday_target': 'Broker_Holiday',
            'closed_target': 'Broker_Closed',
            'unstaffed_target': '',
            'callback_timings': '',
        },
        'targets_row_config': {
            'use_asm_format': True,  # Flag to use ASM-specific targets format
            'target_type': 'Skill',
            'profile_treatment': 'Broker_ASM',
            'message': '0',
            'treatment': '',
            'callback_check': False,
            'ewt_check': False,
            'ewt_threshold': 0,
            'optout_check': False,
            'optout': 'Prompt:p60001|Input:1|ToOF:TRUE|Count:0',
            'offshore_target': '',
            'target_unstaffed_check': False,
            'onshore_target_pct': 0,
            'prefix': '',
            'service_levels': 0,
            'queue_sl': '',
            'target_dest_type': '',
        },
    },
    'AASM': {
        'prefix': 'AASM',
        'requires_flag': True,
        'calltypes_table': 'GLIC_Group_CallTypes',
        'targets_table': 'GLIC_Group_Targets_v1',
        'transfers_table': 'GLIC_Transfers',
        'transfers_row_config': {
            'lob': 'GRP_Admin',
            'calltype_prefix': 'AASM',
        },
        'agent_info_table': 'GLIC_TOM_Agent_Info',  # Same as ASM
        'use_flag_based_skill': True,  # AASM uses {flag}_AASM{number} pattern
        'acw_mode': 'MANDATORY_TIMEOUT',  # Mandatory, Time-boxed
        'acw_timeout_seconds': 300,  # 5 minutes
        'work_team': 'AASM',  # All AASM agents are added to this work team
        # Valid flag values and their VM mappings
        'valid_flags': [
            'MAS_DC_Car', 'MAS_FL', 'MAS_GtrAtlanta', 'MAS_PA',
            'MicroSeg_Chicago', 'MicroSeg_Denver',
            'North_Chicago', 'North_GreaterNY', 'North_GreatLakes', 'North_NEUpstate',
            'West_Heartland', 'West_NCal', 'West_SCal', 'West_TX'
        ],
        'flag_vm_mapping': {
            'MAS_DC_Car': 'Broker_VM_Opt_DC_Carolinas_DN',
            'MAS_FL': 'Broker_VM_Opt_Florida_DN',
            'MAS_GtrAtlanta': 'Broker_VM_Opt_Greater_Atlanta_DN',
            'MAS_PA': 'Broker_VM_Opt_Pennsylvania_DN',
            'MicroSeg_Chicago': 'Broker_MicroSeg_VM_Opt_DN',
            'MicroSeg_Denver': 'Broker_MicroSeg_VM_Opt_DN',
            'North_Chicago': 'Broker_VM_Opt_Greater_Chicago_DN',
            'North_GreaterNY': 'Broker_VM_Opt_Greater_New_York_DN',
            'North_GreatLakes': 'Broker_VM_Opt_Great_Lakes_DN',
            'North_NEUpstate': 'Broker_VM_Opt_New_England_DN',
            'West_Heartland': 'Broker_VM_Opt_Heartland_DN',
            'West_NCal': 'Broker_VM_Opt_No_Cal_DN',
            'West_SCal': 'Broker_VM_Opt_Pacific_SW_DN',
            'West_TX': 'Broker_VM_Opt_Texas_DN',
        },
        # Flag prefix to skill mapping (assigned at level 5)
        # e.g., MAS_DC_Car -> MAS -> Broker_VM_Opt_MAS
        'flag_prefix_skill_mapping': {
            'MAS': 'Broker_VM_Opt_MAS',
            'North': 'Broker_VM_Opt_North',
            'West': 'Broker_VM_Opt_West',
            # MicroSeg and others are not mapped (no skill assigned)
        },
        'calltypes_row_config': {
            'timezone': 'America/New_York',
            'initial_priority': 3,
            'transfer_priority': 5,
            'profile_timings_prefix': 'MF_7_830:AASM_',  # + RACF (same as ASM)
            'exception_profile': 'Broker',
            'holiday_profile': 'ET_NSC_Holidays',
            'businesshours_flag': True,
            'holiday_flag': False,
            'exception_flag': False,
            'unstaffed_flag': False,
            'custom_attach': False,
            'holiday_target': 'Broker_Holiday',
            'closed_target': 'Broker_Closed',
            'unstaffed_target': '',
            'callback_timings': '',
        },
        'targets_row_config': {
            'use_asm_format': True,  # Same format as ASM
            'target_type': 'Skill',
            'profile_treatment': 'Broker_ASM',
            'message': '0',
            'treatment': '',
            'callback_check': False,
            'ewt_check': False,
            'ewt_threshold': 0,
            'optout_check': False,
            'optout': 'Prompt:p60001|Input:1|ToOF:TRUE|Count:0',
            'offshore_target': '',
            'target_unstaffed_check': False,
            'onshore_target_pct': 0,
            'prefix': '',
            'service_levels': 0,
            'queue_sl': '',
            'target_dest_type': '',
        },
    },
}

# Output directory for logs
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'output', 'complex-agent-creation')
os.makedirs(OUTPUT_DIR, exist_ok=True)

# Log file
timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
LOG_FILE = os.path.join(OUTPUT_DIR, f"agent_provisioning_log_{timestamp}.txt")


def is_valid_10_digit_phone(phone_number):
    """Return True when phone_number is exactly 10 digits."""
    if not phone_number:
        return False
    return bool(re.fullmatch(r'\d{10}', str(phone_number).strip()))


class ADLookup:
    """Handles Active Directory user lookups via LDAP using the ldap3 library."""
    
    def __init__(self):
        self._cache = {}  # Cache lookups to avoid repeated queries
        self._connection = None
        self._server = None
        self._base_dn = None
    
    def connect(self):
        """Connect to Active Directory via LDAP."""
        try:
            # Get AD configuration from environment
            ad_server = os.environ.get('AD_SERVER')
            ad_base_dn = os.environ.get('AD_BASE_DN')
            ad_user = os.environ.get('AD_USER')
            ad_password = os.environ.get('AD_PASSWORD')
            
            if not all([ad_server, ad_base_dn, ad_user, ad_password]):
                print("[AD] Missing required AD environment variables:")
                print("     AD_SERVER, AD_BASE_DN, AD_USER, AD_PASSWORD")
                return False
            
            self._base_dn = ad_base_dn
            
            # Create server and connection
            # Use get_info=ALL to fetch schema info
            self._server = Server(ad_server, get_info=ALL)
            
            # Check username format and convert if needed
            if '\\' in ad_user:
                # DOMAIN\\username format - convert to UPN format to avoid NTLM/MD4 issues
                # Extract domain and username
                parts = ad_user.split('\\')
                domain_part = parts[0].lower()
                username_part = parts[1]
                # Try to build UPN - assumes domain matches base_dn
                # e.g., GLIC\user -> user@glic.com (from DC=glic,DC=com)
                domain_suffix = '.'.join([dc.split('=')[1] for dc in ad_base_dn.split(',') if dc.upper().startswith('DC=')])
                ad_user = f"{username_part}@{domain_suffix}"
                print(f"[AD] Converted credentials to UPN format: {ad_user}")
            
            # Use simple bind (works with UPN format user@domain.com)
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
            if "MD4" in str(e) or "hash" in str(e).lower():
                print("[AD] Note: Use UPN format for AD_USER (e.g., user@glic.com) instead of DOMAIN\\user")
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
        """
        Remove middle initial from a name.
        
        Examples:
            'John X. Smith' -> 'John Smith'
            'Mary A. Jane Doe' -> 'Mary Jane Doe'
            'Bob Smith' -> 'Bob Smith' (no change)
        """
        if not name:
            return name
        
        # Match a single letter followed by optional period, surrounded by spaces
        # Pattern: space + single letter + optional period + space
        cleaned = re.sub(r'\s+[A-Za-z]\.?\s+', ' ', name)
        # Clean up any double spaces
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
        
        # Helper to safely get attribute value
        def get_attr(attr_name):
            try:
                val = getattr(entry, attr_name, None)
                if val is not None and hasattr(val, 'value'):
                    return val.value
                return None
            except:
                return None
        
        # Build full name from givenName + sn (no middle initial)
        given = get_attr('givenName') or ''
        surname = get_attr('sn') or ''
        full_name = f"{given} {surname}".strip()
        
        # If that's empty, fall back to displayName with middle initial stripped
        if not full_name:
            display_name = get_attr('displayName') or ''
            full_name = self._strip_middle_initial(display_name)
        
        return {
            'name': full_name,
            'samaccountname': get_attr('sAMAccountName'),
            'email': get_attr('mail'),
            'userprincipalname': None,  # Not fetched
            'department': get_attr('department'),
            'title': get_attr('title'),
            'phone': get_attr('telephoneNumber'),
            'manager_dn': get_attr('manager'),  # Manager's Distinguished Name
        }
    
    def _lookup_manager_by_dn(self, manager_dn):
        """
        Look up a manager by their Distinguished Name.
        
        Args:
            manager_dn: The manager's AD Distinguished Name
        
        Returns:
            dict with manager's name and email, or None if not found.
        """
        if not manager_dn or not self._connection:
            return None
        
        # Check cache
        cache_key = f"dn:{manager_dn}"
        if cache_key in self._cache:
            return self._cache[cache_key]
        
        try:
            # Search by DN
            self._connection.search(
                search_base=manager_dn,
                search_filter='(objectClass=person)',
                search_scope=SUBTREE,
                attributes=['sAMAccountName', 'mail', 'givenName', 'sn', 'displayName']
            )
            
            if self._connection.entries:
                entry = self._connection.entries[0]
                
                # Helper to safely get attribute value
                def get_attr(attr_name):
                    try:
                        val = getattr(entry, attr_name, None)
                        if val is not None and hasattr(val, 'value'):
                            return val.value
                        return None
                    except:
                        return None
                
                # Build full name from givenName + sn
                given = get_attr('givenName') or ''
                surname = get_attr('sn') or ''
                full_name = f"{given} {surname}".strip()
                if not full_name:
                    display_name = get_attr('displayName') or ''
                    full_name = self._strip_middle_initial(display_name)
                
                manager_info = {
                    'name': full_name,
                    'email': get_attr('mail'),
                    'samaccountname': get_attr('sAMAccountName'),
                }
                self._cache[cache_key] = manager_info
                return manager_info
            else:
                self._cache[cache_key] = None
                return None
                
        except Exception as e:
            print(f"[AD] Error looking up manager by DN: {e}")
            self._cache[cache_key] = None
            return None

    def _attach_manager_details(self, result):
        """Populate manager_name and manager_email on an AD result dict."""
        if not result:
            return result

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

        return result

    def _lookup_user(self, cache_key, filter_str, lookup_label, lookup_value):
        """Shared lookup flow with cache, LDAP search, manager resolution, and logging."""
        if cache_key in self._cache:
            return self._cache[cache_key]

        print(f"[AD] Looking up {lookup_label}: {lookup_value}")
        entry = self._search_user(filter_str)
        result = self._entry_to_dict(entry)

        if result:
            self._attach_manager_details(result)
            self._cache[cache_key] = result
            print(f"[AD] Found user: {result['name']} ({result['samaccountname']}) - {result['email']}")
            if result.get('manager_name'):
                print(f"[AD]   Manager: {result['manager_name']}")
        else:
            print(f"[AD] User not found for {lookup_label}: {lookup_value}")
            self._cache[cache_key] = None

        return self._cache[cache_key]
    
    def lookup_user_by_samaccountname(self, samaccountname):
        """
        Look up a user in AD by their SamAccountName using LDAP.
        
        Args:
            samaccountname: The user's AD login name (e.g., "klouis1")
        
        Returns:
            dict with user info, or None if not found.
        """
        if not samaccountname:
            return None
        
        samaccountname = samaccountname.strip()
        cache_key = f"sam:{samaccountname.lower()}"
        
        filter_str = f"(&(objectClass=user)(sAMAccountName={samaccountname}))"
        return self._lookup_user(cache_key, filter_str, "SamAccountName", samaccountname)
    
    def lookup_user_by_email(self, email):
        """
        Look up a user in AD by their email address using LDAP.
        
        Args:
            email: The user's email address (e.g., "kevin_louis@glic.com")
        
        Returns:
            dict with user info, or None if not found.
        """
        if not email:
            return None
        
        email = email.strip().lower()
        cache_key = f"email:{email}"
        
        filter_str = f"(&(objectClass=user)(mail={email}))"
        return self._lookup_user(cache_key, filter_str, "email", email)
    
    def enrich_dataframe(self, df, email_column='Email', name_column='Name', sam_column='SamAccountName'):
        """
        Enrich a DataFrame with AD lookups.
        
        If a SamAccountName column is provided and populated, uses that to look up
        the user's full name and email. Otherwise, falls back to email lookup.
        """
        # Ensure AD_SamAccountName column exists
        if 'AD_SamAccountName' not in df.columns:
            df['AD_SamAccountName'] = ''
        
        # Check if SamAccountName column exists in DataFrame
        has_sam_column = sam_column in df.columns
        
        for idx, row in df.iterrows():
            samaccountname = str(row.get(sam_column, '')).strip() if has_sam_column else ''
            email = str(row.get(email_column, '')).strip()
            name = str(row.get(name_column, '')).strip()
            
            # Determine what needs to be looked up
            need_name = not name or name.lower() == 'nan'
            need_email = not email or email.lower() == 'nan'
            
            # If we have everything, skip
            if not need_name and not need_email:
                continue
            
            user_info = None
            
            # Try SamAccountName lookup first (more reliable)
            if samaccountname and samaccountname.lower() != 'nan':
                user_info = self.lookup_user_by_samaccountname(samaccountname)
            # Fall back to email lookup
            elif email and email.lower() != 'nan':
                user_info = self.lookup_user_by_email(email)
            
            if user_info:
                if need_name and user_info['name']:
                    df.at[idx, name_column] = user_info['name']
                if need_email and user_info['email']:
                    df.at[idx, email_column] = user_info['email']
                if user_info['samaccountname']:
                    df.at[idx, 'AD_SamAccountName'] = user_info['samaccountname']
        
        return df


class GenesysProvisioner:
    """Handles all Genesys Cloud provisioning operations."""
    
    def __init__(self):
        self.api_client = None
        self.users_api = None
        self.routing_api = None
        self.groups_api = None
        self.auth_api = None
        self.telephony_api = None
        self.locations_api = None
        self.architect_api = None
        
        # Cached lookups
        self._divisions_cache = {}
        self._locations_cache = {}
        self._phone_base_cache = {}
        self._data_tables_cache = {}
        
        self.log_entries = []
        
        # Track provisioned agents for post-processing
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
            
            # Initialize API instances
            self.users_api = PureCloudPlatformClientV2.UsersApi(self.api_client)
            self.routing_api = PureCloudPlatformClientV2.RoutingApi(self.api_client)
            self.groups_api = PureCloudPlatformClientV2.GroupsApi(self.api_client)
            self.auth_api = PureCloudPlatformClientV2.AuthorizationApi(self.api_client)
            self.telephony_api = PureCloudPlatformClientV2.TelephonyProvidersEdgeApi(self.api_client)
            self.locations_api = PureCloudPlatformClientV2.LocationsApi(self.api_client)
            self.stations_api = PureCloudPlatformClientV2.StationsApi(self.api_client)
            self.architect_api = PureCloudPlatformClientV2.ArchitectApi(self.api_client)
            self.teams_api = PureCloudPlatformClientV2.TeamsApi(self.api_client)
            
            self.log("Authentication successful.")
            return True
        except ApiException as e:
            self.log(f"Authentication failed: {e}", "ERROR")
            return False
    
    def get_division_by_name(self, division_name):
        """Get division ID by name, with caching."""
        if division_name in self._divisions_cache:
            return self._divisions_cache[division_name]
        
        try:
            divisions = self.auth_api.get_authorization_divisions(name=division_name)
            # Find exact match (API may return partial matches)
            if divisions.entities:
                for division in divisions.entities:
                    if division.name == division_name:
                        self._divisions_cache[division_name] = division
                        return division
            self.log(f"Division '{division_name}' not found.", "ERROR")
            return None
        except ApiException as e:
            self.log(f"Error retrieving division '{division_name}': {e}", "ERROR")
            return None
    
    def get_site_by_name(self, site_name):
        """Get site ID by name, with caching (phones use sites, not locations)."""
        if site_name in self._locations_cache:
            return self._locations_cache[site_name]
        
        try:
            # Search for site using telephony API
            sites = self.telephony_api.get_telephony_providers_edges_sites()
            for site in sites.entities or []:  
                if site.name == site_name:
                    self._locations_cache[site_name] = site
                    return site
            
            # Paginate if needed
            page = 2
            while hasattr(sites, 'page_count') and sites.page_count and page <= sites.page_count:
                sites = self.telephony_api.get_telephony_providers_edges_sites(page_number=page)
                for site in sites.entities or []:
                    if site.name == site_name:
                        self._locations_cache[site_name] = site
                        return site
                page += 1
            
            self.log(f"Site '{site_name}' not found.", "ERROR")
            return None
        except ApiException as e:
            self.log(f"Error retrieving site '{site_name}': {e}", "ERROR")
            return None
    
    def get_phone_base_settings(self, template_name):
        """Get phone base settings (template) by name (exact match)."""
        if template_name in self._phone_base_cache:
            return self._phone_base_cache[template_name]
        
        try:
            # Get all phone base settings
            phone_bases = self.telephony_api.get_telephony_providers_edges_phonebasesettings()
            for pb in phone_bases.entities or []:
                # Exact match (case-insensitive)
                if pb.name.lower() == template_name.lower():
                    self._phone_base_cache[template_name] = pb
                    return pb
            
            # Paginate if needed
            page = 2
            while phone_bases.page_count and page <= phone_bases.page_count:
                phone_bases = self.telephony_api.get_telephony_providers_edges_phonebasesettings(page_number=page)
                for pb in phone_bases.entities or []:
                    # Exact match (case-insensitive)
                    if pb.name.lower() == template_name.lower():
                        self._phone_base_cache[template_name] = pb
                        return pb
                page += 1
            
            self.log(f"Phone base settings '{template_name}' not found.", "ERROR")
            return None
        except ApiException as e:
            self.log(f"Error retrieving phone base settings: {e}", "ERROR")
            return None
    
    def create_user(self, name, email, division):
        """Create a new user in Genesys Cloud, or reset existing user if in different division."""
        try:
            # Check if user already exists (use dict-based query)
            search_criteria = {
                "query": [
                    {
                        "fields": ["email"],
                        "value": email,
                        "type": "EXACT"
                    }
                ]
            }
            existing = self.users_api.post_users_search(search_criteria)
            if existing.results and len(existing.results) > 0:
                existing_user = existing.results[0]
                
                # Check if user is in a different division
                current_division_id = None
                if hasattr(existing_user, 'division') and existing_user.division:
                    current_division_id = existing_user.division.id
                
                if current_division_id and current_division_id != division.id:
                    current_div_name = existing_user.division.name if hasattr(existing_user.division, 'name') else current_division_id
                    self.log(f"User '{email}' exists in division '{current_div_name}'. Moving to '{division.name}'...")
                    
                    # Clear existing roles, skills, and groups
                    self.clear_user_roles(existing_user)
                    self.clear_user_skills(existing_user)
                    self.clear_user_groups(existing_user)
                    
                    # Move user to new division
                    self.move_user_to_division(existing_user, division)
                else:
                    self.log(f"User '{email}' already exists in correct division. Using existing user.")
                
                return existing_user
            
            # Check for deleted user with this email
            self.log(f"  Checking for deleted user with email: {email}")
            deleted_user = self.find_deleted_user_by_email(email)
            if deleted_user:
                self.log(f"Found deleted user '{email}'. Restoring...")
                if self.restore_deleted_user(deleted_user):
                    # After restoring, search for the user with retry logic
                    # API may take time to propagate the restored state
                    restored_user = None
                    for attempt in range(5):
                        delay = (attempt + 1) * 2  # 2, 4, 6, 8, 10 seconds
                        time.sleep(delay)
                        self.log(f"  Searching for restored user (attempt {attempt + 1}/5)...")
                        restored = self.users_api.post_users_search(search_criteria)
                        if restored.results and len(restored.results) > 0:
                            restored_user = restored.results[0]
                            break
                    
                    if restored_user:
                        # Clear any stale data and move to correct division
                        self.clear_user_roles(restored_user)
                        self.clear_user_skills(restored_user)
                        self.clear_user_groups(restored_user)
                        self.move_user_to_division(restored_user, division)
                        
                        self.log(f"Restored user: {name} ({email})")
                        return restored_user
                    else:
                        self.log(f"Restored user '{email}' but could not find them in search after 5 attempts", "ERROR")
                        return None
                else:
                    self.log(f"Failed to restore deleted user '{email}'", "ERROR")
                    return None
            
            # Create new user using dict-based body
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
    
    def find_deleted_user_by_email(self, email):
        """Find a deleted user by email address."""
        try:
            # Search for deleted users with pagination
            page = 1
            total_scanned = 0
            while page <= 50:  # Safety limit
                users = self.users_api.get_users(state='deleted', page_size=100, page_number=page)
                if not users.entities:
                    break
                
                total_scanned += len(users.entities)
                
                for user in users.entities:
                    if hasattr(user, 'email') and user.email and user.email.lower() == email.lower():
                        self.log(f"  Found deleted user: {user.name} ({user.email}) after scanning {total_scanned} deleted users")
                        return user
                
                if len(users.entities) < 100:
                    break
                page += 1
            
            self.log(f"  Scanned {total_scanned} deleted users, no match found")
            return None
        except ApiException as e:
            self.log(f"Error searching for deleted users: {e}", "WARNING")
            return None
    
    def restore_deleted_user(self, user):
        """Restore a deleted user to active state."""
        try:
            # Get current state to get version
            current_state = self.users_api.get_user_state(user.id)
            
            # Build state update body
            state_body = {
                'state': 'active'
            }
            
            self.users_api.put_user_state(user.id, state_body)
            self.log(f"  Restored deleted user to active state")
            return True
        except ApiException as e:
            self.log(f"Error restoring user: {e}", "ERROR")
            return False
    
    def create_phone(self, phone_name, user, division, site, phone_base):
        """Create a WebRTC phone for the user and set as default station."""
        try:
            # Check if phone already exists
            phones = self.telephony_api.get_telephony_providers_edges_phones(name=phone_name)
            if phones.entities and len(phones.entities) > 0:
                self.log(f"Phone '{phone_name}' already exists.")
                phone = phones.entities[0]
                
                # Update phone to set webRtcUser if not already set
                try:
                    current_webrtc_user = getattr(phone, 'web_rtc_user', None)
                    if current_webrtc_user and getattr(current_webrtc_user, 'id', None) == user.id:
                        self.log(f"Phone '{phone_name}' already has correct WebRTC user set")
                    elif not current_webrtc_user:
                        # Get full phone details to preserve lines
                        full_phone = self.telephony_api.get_telephony_providers_edges_phone(phone.id)
                        
                        # Build lines array from existing phone
                        lines = []
                        if hasattr(full_phone, 'lines') and full_phone.lines:
                            for line in full_phone.lines:
                                line_def = {"name": line.name}
                                if hasattr(line, 'line_base_settings') and line.line_base_settings:
                                    line_def["lineBaseSettings"] = {"id": line.line_base_settings.id}
                                lines.append(line_def)
                        
                        update_body = {
                            "name": phone.name,
                            "state": "active",
                            "site": {"id": phone.site.id if phone.site else site.id},
                            "phoneBaseSettings": {"id": phone.phone_base_settings.id if phone.phone_base_settings else phone_base.id},
                            "webRtcUser": {"id": user.id},
                            "lines": lines if lines else [{"name": f"{phone.name} - Line 1"}]
                        }
                        phone = self.telephony_api.put_telephony_providers_edges_phone(phone.id, update_body)
                        self.log(f"Updated phone '{phone_name}' to set WebRTC user to {user.name}")
                except ApiException as e:
                    if "ONLY_ONE_WEB_RTC_ASSIGNMENT_ALLOWED" in str(e):
                        self.log(f"User {user.name} already has a WebRTC phone assigned")
                    else:
                        self.log(f"Warning: Could not update webRtcUser on phone: {e}", "WARNING")
            else:
                # For WebRTC phones, we need to get line base settings from the phone base
                line_base_id = None
                try:
                    # Get the full phone base settings to find line base
                    full_phone_base = self.telephony_api.get_telephony_providers_edges_phonebasesetting(phone_base.id)
                    if hasattr(full_phone_base, 'lines') and full_phone_base.lines:
                        # The line base is in lines[0].line_base_settings
                        line_base_obj = full_phone_base.lines[0]
                        if hasattr(line_base_obj, 'line_base_settings') and line_base_obj.line_base_settings:
                            line_base_id = line_base_obj.line_base_settings.id
                        elif hasattr(line_base_obj, 'id'):
                            line_base_id = line_base_obj.id
                except Exception as e:
                    self.log(f"Could not get line base settings: {e}", "WARNING")
                
                # Create phone using dict-based body with a line
                # For WebRTC, line needs lineBase.id reference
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
                
                # Remove lineBaseSettings if we couldn't find it - some WebRTC templates auto-populate
                if not line_base_id:
                    phone_body["lines"][0].pop("lineBaseSettings", None)
                
                phone = self.telephony_api.post_telephony_providers_edges_phones(phone_body)
                self.log(f"Created phone: {phone_name} - ID: {phone.id}")
            
            # Set as default station for user
            try:
                # Get the station associated with this phone
                time.sleep(1)  # Brief delay for phone creation to propagate
                
                # Search for station by name using StationsApi
                stations = self.stations_api.get_stations(name=phone_name)
                
                if stations.entities and len(stations.entities) > 0:
                    station = stations.entities[0]
                    
                    # Set as default station
                    self.users_api.put_user_station_defaultstation_station_id(
                        user.id, station.id
                    )
                    self.log(f"Set {phone_name} as default station for {user.name}")
                else:
                    self.log(f"Could not find station for phone {phone_name}", "WARNING")
                    
            except ApiException as e:
                self.log(f"Error setting default station: {e}", "WARNING")
            
            return phone
        except ApiException as e:
            self.log(f"Error creating phone '{phone_name}': {e}", "ERROR")
            return None
    
    def get_skill_by_name(self, skill_name):
        """Find an existing skill by name. Returns None if not found."""
        try:
            skills = self.routing_api.get_routing_skills(name=skill_name)
            if skills.entities:
                for skill in skills.entities:
                    if skill.name.lower() == skill_name.lower():
                        return skill
            return None
        except ApiException as e:
            self.log(f"Error looking up skill '{skill_name}': {e}", "ERROR")
            return None
    
    def find_next_numbered_skill(self, prefix, reserved_numbers=None):
        """Find the lowest available numbered skill for a given prefix (e.g., 'AASM_').
        
        Scans existing skills like AASM_01, AASM_02, etc. and finds the lowest
        missing number. Returns the full skill name (e.g., 'AASM_01').
        """
        try:
            # Get all skills matching the prefix pattern
            existing_numbers = set()
            
            # Search for skills with the prefix
            page = 1
            while True:
                skills = self.routing_api.get_routing_skills(page_number=page, page_size=100)
                if not skills.entities:
                    break
                
                for skill in skills.entities:
                    name = skill.name
                    if name.startswith(prefix):
                        suffix = name[len(prefix):]
                        # Check if suffix is a two-digit number
                        if len(suffix) == 2 and suffix.isdigit():
                            existing_numbers.add(int(suffix))
                
                if len(skills.entities) < 100:
                    break
                page += 1
            
            if reserved_numbers is None:
                reserved_numbers = set()

            # Find the lowest missing number (01-99)
            for num in range(1, 100):
                if num not in existing_numbers and num not in reserved_numbers:
                    skill_name = f"{prefix}{num:02d}"
                    self.log(
                        f"Found available numbered skill slot: {skill_name} "
                        f"(existing: {sorted(existing_numbers)}, reserved: {sorted(reserved_numbers)})"
                    )
                    return skill_name
            
            self.log(f"No available numbered skill slots for prefix '{prefix}' (all 01-99 taken)", "ERROR")
            return None
            
        except ApiException as e:
            self.log(f"Error scanning numbered skills: {e}", "ERROR")
            return None
    
    def find_next_flag_based_skill(self, flag, reserved_numbers=None):
        """Find the lowest available flag-based skill for AASM (e.g., 'MAS_DC_Car_AASM1').
        
        Scans existing skills like {flag}_AASM1, {flag}_AASM2, etc. and finds the lowest
        missing number. Returns the full skill name (e.g., 'MAS_DC_Car_AASM1').
        """
        try:
            prefix = f"{flag}_AASM"
            existing_numbers = set()
            
            # Search for skills with the prefix
            page = 1
            while True:
                skills = self.routing_api.get_routing_skills(page_number=page, page_size=100)
                if not skills.entities:
                    break
                
                for skill in skills.entities:
                    name = skill.name
                    if name.startswith(prefix):
                        suffix = name[len(prefix):]
                        # Check if suffix is a number (1-99)
                        if suffix.isdigit():
                            existing_numbers.add(int(suffix))
                
                if len(skills.entities) < 100:
                    break
                page += 1
            
            if reserved_numbers is None:
                reserved_numbers = set()

            # Find the lowest missing number (1-99)
            for num in range(1, 100):
                if num not in existing_numbers and num not in reserved_numbers:
                    skill_name = f"{prefix}{num}"
                    self.log(
                        f"Found available flag-based skill slot: {skill_name} "
                        f"(existing: {sorted(existing_numbers)}, reserved: {sorted(reserved_numbers)})"
                    )
                    return skill_name
            
            self.log(f"No available skill slots for flag '{flag}' (all 1-99 taken)", "ERROR")
            return None
            
        except ApiException as e:
            self.log(f"Error scanning flag-based skills: {e}", "ERROR")
            return None
    
    def create_skill(self, skill_name, division):
        """Create a new routing skill."""
        try:
            # Check if skill already exists
            existing = self.get_skill_by_name(skill_name)
            if existing:
                self.log(f"Skill '{skill_name}' already exists.")
                return existing
            
            # Create new skill using dict-based body
            skill_body = {
                "name": skill_name
            }
            
            skill = self.routing_api.post_routing_skills(skill_body)
            self.log(f"Created skill: {skill_name} - ID: {skill.id}")
            return skill
        except ApiException as e:
            self.log(f"Error creating skill '{skill_name}': {e}", "ERROR")
            return None
    
    def assign_skill_to_user(self, user, skill, proficiency=5.0):
        """Assign a skill to a user at the specified proficiency level."""
        try:
            # Create skill assignment using dict-based body
            skill_assignment = {
                "id": skill.id,
                "proficiency": proficiency
            }
            
            self.users_api.post_user_routingskills(user.id, skill_assignment)
            self.log(f"Assigned skill '{skill.name}' to {user.name} at level {proficiency}")
            return True
        except ApiException as e:
            if "already has skill" in str(e).lower():
                self.log(f"User {user.name} already has skill '{skill.name}'")
                return True
            self.log(f"Error assigning skill to user: {e}", "ERROR")
            return False
    
    def clear_user_roles(self, user):
        """Remove all roles from a user."""
        try:
            # Get all roles for the user
            roles = self.auth_api.get_authorization_subject(user.id)
            if not roles.grants:
                self.log(f"  User {user.name} has no roles to remove")
                return True
            
            removed_count = 0
            for grant in roles.grants:
                try:
                    role_id = grant.role.id if grant.role else None
                    division_id = grant.division.id if grant.division else None
                    
                    if role_id and division_id:
                        self.auth_api.delete_authorization_subject_division_role(
                            subject_id=user.id,
                            division_id=division_id,
                            role_id=role_id
                        )
                        removed_count += 1
                except ApiException as e:
                    self.log(f"  Warning: Could not remove role: {e}", "WARNING")
            
            self.log(f"  Removed {removed_count} role assignments from {user.name}")
            return True
        except ApiException as e:
            self.log(f"Error clearing user roles: {e}", "WARNING")
            return False
    
    def clear_user_skills(self, user):
        """Remove all routing skills from a user."""
        try:
            # Get all skills for the user
            skills = self.users_api.get_user_routingskills(user.id)
            if not skills.entities:
                self.log(f"  User {user.name} has no skills to remove")
                return True
            
            removed_count = 0
            for skill in skills.entities:
                try:
                    self.users_api.delete_user_routingskill(user.id, skill.id)
                    removed_count += 1
                except ApiException as e:
                    self.log(f"  Warning: Could not remove skill '{skill.name}': {e}", "WARNING")
            
            self.log(f"  Removed {removed_count} skills from {user.name}")
            return True
        except ApiException as e:
            self.log(f"Error clearing user skills: {e}", "WARNING")
            return False
    
    def clear_user_groups(self, user):
        """Remove user from all groups (both membership and ownership)."""
        try:
            removed_count = 0
            
            # Use expand to get groups directly - much faster than iterating all groups
            user_with_groups = self.users_api.get_user(user.id, expand=['groups'])
            
            if user_with_groups.groups:
                for group in user_with_groups.groups:
                    try:
                        # Get the current group to check ownership and get version
                        current_group = self.groups_api.get_group(group.id)
                        
                        # Remove user from owners if present
                        if hasattr(current_group, 'owners') and current_group.owners:
                            owner_ids = [o.id for o in current_group.owners if o.id != user.id]
                            if len(owner_ids) < len(current_group.owners):
                                # User was an owner, remove them
                                group_update = {
                                    "name": current_group.name,
                                    "version": current_group.version,
                                    "ownerIds": owner_ids
                                }
                                self.groups_api.put_group(group.id, body=group_update)
                        
                        # Remove user from members
                        self.groups_api.delete_group_members(group.id, ids=user.id)
                        removed_count += 1
                        self.log(f"    Removed from group: {group.name if hasattr(group, 'name') else group.id}")
                    except ApiException as e:
                        group_name = group.name if hasattr(group, 'name') else group.id
                        self.log(f"  Warning: Could not process group '{group_name}': {e}", "WARNING")
            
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
            # Use post_authorization_division_object to move user to new division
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
    
    def set_user_phone_numbers(self, user, work_phone=None, work_phone2=None):
        """Set the user's Work Phone and/or Work Phone 2 contact info."""
        try:
            # Get current user to get version and existing addresses
            current_user = self.users_api.get_user(user.id, expand=['addresses'])
            
            # Build addresses list - start with existing addresses (excluding ones we're updating)
            addresses = []
            for addr in (current_user.addresses or []):
                if addr.type == 'WORK' and work_phone:
                    continue  # Skip existing WORK, we'll add new one
                if addr.type == 'WORK2' and work_phone2:
                    continue  # Skip existing WORK2, we'll add new one
                addresses.append({
                    'address': addr.address,
                    'display': addr.display,
                    'mediaType': addr.media_type,
                    'type': addr.type,
                    'countryCode': addr.country_code,
                    'extension': addr.extension
                })
            
            # Add Work Phone if provided
            if work_phone:
                addresses.append(self._build_phone_address(work_phone, 'WORK'))
                self.log(f"  Setting Work Phone: {self._format_phone_display(self._normalize_phone_to_e164(work_phone))}")

            # Add Work Phone 2 if provided
            if work_phone2:
                addresses.append(self._build_phone_address(work_phone2, 'WORK2'))
                self.log(f"  Setting Work Phone 2: {self._format_phone_display(self._normalize_phone_to_e164(work_phone2))}")
            
            # Update user with new addresses
            update_body = {
                'version': current_user.version,
                'addresses': addresses
            }
            self.users_api.patch_user(user.id, update_body)
            return True
        except ApiException as e:
            self.log(f"Error setting user phone numbers: {e}", "WARNING")
            return False

    @staticmethod
    def _normalize_phone_to_e164(phone_number):
        """Normalize a phone number into E.164 format."""
        normalized = str(phone_number).replace('-', '').replace(' ', '').replace('(', '').replace(')', '')
        if normalized.startswith('+1'):
            return normalized
        if normalized.startswith('+'):
            return normalized
        if normalized.startswith('1') and len(normalized) == 11:
            return '+' + normalized
        return '+1' + normalized

    @staticmethod
    def _format_phone_display(e164_number):
        """Format phone number for display when possible."""
        if e164_number.startswith('+1') and len(e164_number) == 12:
            return f"+1 {e164_number[2:5]}-{e164_number[5:8]}-{e164_number[8:]}"
        return e164_number

    def _build_phone_address(self, phone_number, address_type):
        """Build a Genesys address payload for a phone number."""
        normalized = self._normalize_phone_to_e164(phone_number)
        return {
            'address': normalized,
            'display': self._format_phone_display(normalized),
            'mediaType': 'PHONE',
            'type': address_type,
            'countryCode': 'US'
        }
    
    def set_user_details(self, user, title=None, department=None):
        """Set the user's Title and Department fields."""
        try:
            # Get current user to get version
            current_user = self.users_api.get_user(user.id)
            
            update_body = {
                'version': current_user.version
            }
            
            if title:
                update_body['title'] = title
                self.log(f"  Setting Title: {title}")
            
            if department:
                update_body['department'] = department
                self.log(f"  Setting Department: {department}")
            
            if 'title' in update_body or 'department' in update_body:
                self.users_api.patch_user(user.id, update_body)
                return True
            return True  # Nothing to update
        except ApiException as e:
            self.log(f"Error setting user details: {e}", "WARNING")
            return False
    
    def set_user_manager(self, user, manager_email):
        """Set the user's manager in Relationships > Management."""
        if not manager_email:
            return True  # Nothing to set
        
        try:
            # Look up manager by email in Genesys Cloud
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
            
            # Get current user to get version
            current_user = self.users_api.get_user(user.id)
            
            # Set manager using patch_user with manager field
            update_body = {
                'version': current_user.version,
                'manager': {'id': manager.id}
            }
            
            self.users_api.patch_user(user.id, update_body)
            self.log(f"  Set manager to: {manager.name} ({manager_email})")
            return True
        except ApiException as e:
            self.log(f"Error setting user manager: {e}", "WARNING")
            return False
    
    def assign_role_to_user(self, user, role_name, division, quiet=False):
        """Assign a role to a user scoped to a specific division."""
        # Role IDs (standard Genesys Cloud roles)
        role_ids = {
            'Agent': '765e7c81-a14c-4c49-91fe-4e1434291913',
            'Voicemail': '5df53f81-2419-44da-b735-d827326c3c70',
            'Leader': 'f5c66a1b-c625-48e9-995b-1d9b22d9020e',
            'Agent Transfer': 'e5cf3eb3-0529-42c1-8036-5c9f348bc4d4',
            'Agent WFM': '5a84f38a-66a3-415d-b17e-9fabdfd08dc4',
            'Agent Copilot Agent': '7e476108-f05e-4374-ba8e-62835c214746'
        }
        
        role_id = role_ids.get(role_name)
        if not role_id:
            self.log(f"Unknown role: {role_name}", "WARNING")
            return False
        
        try:
            self.auth_api.post_authorization_subject_division_role(
                subject_id=user.id,
                division_id=division.id,
                role_id=role_id,
                subject_type='PC_USER'
            )
            if not quiet:
                self.log(f"  Assigned role '{role_name}' to {user.name} in division '{division.name}'")
            return True
        except ApiException as e:
            if "already exists" in str(e).lower() or "409" in str(e):
                if not quiet:
                    self.log(f"  User {user.name} already has role '{role_name}' in division '{division.name}'")
                return True
            self.log(f"Error assigning role '{role_name}': {e}", "WARNING")
            return False
    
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
            if page > 10:  # Safety limit
                break
        return all_divisions
    
    def assign_roles_by_type(self, user, role_type, division, division_name=None):
        """Assign standard Agent roles to user."""
        # Agent gets Agent and Voicemail roles (scoped to their division)
        self.assign_role_to_user(user, 'Agent', division)
        self.assign_role_to_user(user, 'Voicemail', division)
        
        # ASM-specific: Agent role also scoped to Genesys Adapter division
        if division_name == 'ASM':
            genesys_adapter_div = self.get_division_by_name('Genesys Adapter')
            if genesys_adapter_div:
                self.assign_role_to_user(user, 'Agent', genesys_adapter_div)
            # ASM also gets Agent Copilot Agent role scoped to ASM division
            self.assign_role_to_user(user, 'Agent Copilot Agent', division)
        
        # AASM-specific roles
        if division_name == 'AASM':
            # Agent role also scoped to Genesys Adapter division
            genesys_adapter_div = self.get_division_by_name('Genesys Adapter')
            if genesys_adapter_div:
                self.assign_role_to_user(user, 'Agent', genesys_adapter_div)
            # Agent Copilot Agent and Agent WFM scoped to AASM division
            self.assign_role_to_user(user, 'Agent Copilot Agent', division)
            self.assign_role_to_user(user, 'Agent WFM', division)
        
        # Agent Transfer role scoped to ALL divisions
        all_divisions = self.get_all_divisions()
        assigned_count = 0
        for div in all_divisions:
            if self.assign_role_to_user(user, 'Agent Transfer', div, quiet=True):
                assigned_count += 1
        self.log(f"  Assigned role 'Agent Transfer' to {user.name} in {assigned_count} divisions")
        
        # IM Claims-specific: Add Agent WFM role
        if division_name == 'IM Claims':
            self.assign_role_to_user(user, 'Agent WFM', division)
    
    def get_work_team_by_name(self, team_name):
        """Get a work team by name."""
        try:
            teams = self.teams_api.get_teams(name=team_name)
            if teams.entities and len(teams.entities) > 0:
                return teams.entities[0]
            self.log(f"Work team '{team_name}' not found", "WARNING")
            return None
        except ApiException as e:
            self.log(f"Error finding work team '{team_name}': {e}", "WARNING")
            return None
    
    def add_user_to_work_team(self, user, team_name):
        """Add a user to a work team."""
        try:
            team = self.get_work_team_by_name(team_name)
            if not team:
                return False
            
            # Add user as team member
            member_body = {
                "memberIds": [user.id]
            }
            
            self.teams_api.post_team_members(team.id, member_body)
            self.log(f"  Added {user.name} to work team '{team_name}'")
            return True
        except ApiException as e:
            if "already" in str(e).lower() or "409" in str(e):
                self.log(f"  User {user.name} is already in work team '{team_name}'")
                return True
            self.log(f"Error adding user to work team '{team_name}': {e}", "WARNING")
            return False
    
    def get_all_dids(self):
        """Get all DIDs in the org with pagination."""
        all_dids = []
        page = 1
        while True:
            dids = self.telephony_api.get_telephony_providers_edges_dids(page_size=100, page_number=page)
            all_dids.extend(dids.entities or [])
            if not dids.entities or len(dids.entities) < 100:
                break
            page += 1
            if page > 30:  # Safety limit
                break
        return all_dids
    
    def find_available_did(self, prefix):
        """Find an unassigned DID starting with the given prefix from DID pools."""
        # Use the didpools/dids API with type=UNASSIGNED to find available DIDs
        prefix_normalized = prefix.replace('-', '').replace(' ', '').replace('+', '')
        
        page = 1
        while page <= 100:  # Safety limit
            try:
                result = self.telephony_api.get_telephony_providers_edges_didpools_dids(
                    type='UNASSIGNED',
                    page_size=100,
                    page_number=page
                )
                
                for did in (result.entities or []):
                    if did.number:
                        did_normalized = did.number.replace('-', '').replace(' ', '').replace('+', '')
                        if did_normalized.startswith(prefix_normalized):
                            self.log(f"  Found available DID: {did.number}")
                            return did.number  # Return the phone number string
                
                if not result.entities or len(result.entities) < 100:
                    break
                page += 1
                
            except ApiException as e:
                self.log(f"Error querying unassigned DIDs: {e}", "WARNING")
                break
        
        self.log(f"  Warning: No unassigned DID found with prefix {prefix}", "WARNING")
        return None
    
    def get_used_extensions(self):
        """Get all extensions in use by groups."""
        used_extensions = set()
        
        # Get extensions from groups (the primary source for group extensions)
        page = 1
        while True:
            groups = self.groups_api.get_groups(page_number=page, page_size=100)
            for group in (groups.entities or []):
                if group.addresses:
                    for addr in group.addresses:
                        # Capture extension if set directly
                        if addr.extension:
                            used_extensions.add(str(addr.extension))
                        # Also extract from phone number if present
                        if addr.address:
                            addr_clean = addr.address.replace("-", "").replace(" ", "").replace("+", "")
                            if len(addr_clean) >= 4:
                                ext = addr_clean[-4:]
                                if ext.isdigit():
                                    used_extensions.add(ext)
            if not groups.entities or len(groups.entities) < 100:
                break
            page += 1
            if page > 50:
                break
        
        return used_extensions
    
    def find_available_extension(self, start_range=8000, end_range=9999):
        """Find an available extension in the specified range."""
        used_extensions = self.get_used_extensions()
        self.log(f"  Found {len(used_extensions)} extensions in use")
        
        # Find first available extension in the specified range
        for i in range(start_range, end_range + 1):
            ext = f"{i:04d}"
            if ext not in used_extensions:
                return ext
        
        self.log(f"  Warning: No available extension found in range {start_range}-{end_range}", "WARNING")
        return None
    
    def assign_did_to_user(self, did_number, user):
        """Assign a DID to a user (updates DID's owner)."""
        # In Genesys Cloud, DID assignment is typically managed through the Admin UI
        # The phone number set in user addresses serves as the Work Phone for display/contact
        # Actual DID routing is configured separately through telephony settings
        # For now, we just set it as the user's Work Phone
        return self.set_user_phone_numbers(user, work_phone=did_number)
    
    def enable_group_calls_with_extension(self, group, extension, enable_voicemail=True):
        """Enable calls on a group with extension only (no phone number) and optionally voicemail."""
        try:
            # Get current group
            current_group = self.groups_api.get_group(group.id)
            
            # Build group contact address with extension only (no phone number)
            group_address = {
                'mediaType': 'PHONE',
                'type': 'GROUPRING',
                'extension': str(extension)
            }
            
            # Set callsEnabled, addresses, and voicemailEnabled in one PUT - put_group is a
            # full replace, so a separate follow-up call would wipe out these fields.
            update_body = {
                'name': current_group.name,
                'version': current_group.version,
                'callsEnabled': True,
                'addresses': [group_address],
                'voicemailEnabled': bool(enable_voicemail)
            }
            
            self.groups_api.put_group(group.id, body=update_body)
            voicemail_note = " and voicemail" if enable_voicemail else ""
            self.log(f"  Enabled calls{voicemail_note} on group with extension: {extension}")
            
            return True
        except ApiException as e:
            self.log(f"Error enabling group calls: {e}", "WARNING")
            return False
    
    def _enable_group_voicemail(self, group):
        """Enable voicemail on a group with default settings, preserving existing calls/address settings."""
        try:
            # Get current group to get latest version
            current_group = self.groups_api.get_group(group.id)
            
            # put_group is a full replace, so existing callsEnabled/addresses must be
            # re-sent here or they'll be wiped out by this update.
            existing_addresses = []
            for addr in (current_group.addresses or []):
                existing_addresses.append({
                    'address': addr.address,
                    'display': addr.display,
                    'mediaType': addr.media_type,
                    'type': addr.type,
                    'countryCode': addr.country_code,
                    'extension': addr.extension
                })
            
            update_body = {
                'name': current_group.name,
                'version': current_group.version,
                'callsEnabled': bool(current_group.calls_enabled),
                'addresses': existing_addresses,
                'voicemailEnabled': True
            }
            
            self.groups_api.put_group(group.id, body=update_body)
            self.log(f"  Enabled voicemail on group")
            return True
        except ApiException as e:
            self.log(f"Error enabling voicemail: {e}", "WARNING")
            return False

    def get_group_by_name(self, group_name):
        """Find an existing group by name. Returns None if not found."""
        try:
            groups = self.groups_api.get_groups()
            for group in groups.entities or []:
                if group.name.lower() == group_name.lower():
                    return group
            
            # Paginate if needed
            page = 2
            while groups.page_count and page <= groups.page_count:
                groups = self.groups_api.get_groups(page_number=page)
                for group in groups.entities or []:
                    if group.name.lower() == group_name.lower():
                        return group
                page += 1
            
            return None
        except ApiException as e:
            self.log(f"Error looking up group '{group_name}': {e}", "ERROR")
            return None
    
    def create_group(self, group_name, division):
        """Create a new group."""
        try:
            # Check if group already exists
            existing = self.get_group_by_name(group_name)
            if existing:
                self.log(f"Group '{group_name}' already exists.")
                return existing
            
            # Create new group using dict-based body
            group_body = {
                "name": group_name,
                "type": "official",
                "visibility": "public",
                "rulesVisible": True
            }
            
            group = self.groups_api.post_groups(group_body)
            self.log(f"Created group: {group_name} - ID: {group.id}")
            return group
        except ApiException as e:
            self.log(f"Error creating group '{group_name}': {e}", "ERROR")
            return None
    
    def add_user_to_group(self, group, user, as_owner=False):
        """Add a user to a group. If as_owner=True, adds as owner first, then as member."""
        try:
            # Get fresh group to ensure we have current version
            current_group = self.groups_api.get_group(group.id)
            
            if as_owner:
                # FIRST: Add user as owner using put_group
                try:
                    # Get current owners
                    current_owners = []
                    if hasattr(current_group, 'owners') and current_group.owners:
                        current_owners = [o.id for o in current_group.owners]
                    
                    # Don't add if already owner
                    if user.id not in current_owners:
                        owner_ids = current_owners + [user.id]
                        
                        # Update group with new owner using put_group
                        group_update = {
                            "name": current_group.name,
                            "version": current_group.version,
                            "ownerIds": owner_ids
                        }
                        
                        self.groups_api.put_group(group.id, body=group_update)
                        self.log(f"Added {user.name} as owner of group '{group.name}'")
                    else:
                        self.log(f"User {user.name} is already an owner of group '{group.name}'")
                except ApiException as owner_err:
                    self.log(f"Error adding user as owner: {owner_err}", "WARNING")
                
                # Refresh group to get updated version
                current_group = self.groups_api.get_group(group.id)
            
            # SECOND: Add as member
            member_body = {
                "memberIds": [user.id],
                "version": current_group.version
            }
            
            self.groups_api.post_group_members(group.id, member_body)
            self.log(f"Added {user.name} as member of group '{group.name}'")
            
            return True
        except ApiException as e:
            if "already a member" in str(e).lower() or "already" in str(e).lower():
                self.log(f"User {user.name} is already in group '{group.name}'")
                return True
            self.log(f"Error adding user to group: {e}", "ERROR")
            return False
        except Exception as e:
            self.log(f"Unexpected error adding user to group: {e}", "ERROR")
            return False
    
    def get_all_division_ids(self):
        """Get list of all division IDs in the org."""
        try:
            divisions = self.auth_api.get_authorization_divisions(page_size=100)
            division_ids = [d.id for d in divisions.entities or []]
            self.log(f"Found {len(division_ids)} divisions for SXG member scope")
            return division_ids
        except ApiException as e:
            self.log(f"Error getting divisions: {e}", "WARNING")
            return []
    
    def _update_skill_group_settings(self, skill_group, skill, min_proficiency):
        """Update skill group with divisions and skill conditions."""
        import PureCloudPlatformClientV2.models as models
        
        # Get all division IDs
        all_division_ids = self.get_all_division_ids()
        
        # Update member divisions using dedicated endpoint
        if all_division_ids:
            try:
                # Use POST /api/v2/routing/skillgroups/{skillGroupId}/members/divisions
                body = models.SkillGroupMemberDivisions()
                body.add_division_ids = all_division_ids  # Just string IDs
                self.routing_api.post_routing_skillgroup_members_divisions(skill_group.id, body=body)
                self.log(f"  Updated member divisions: {len(all_division_ids)} divisions")
            except ApiException as div_e:
                self.log(f"  Warning: Could not update member divisions: {div_e}", "WARNING")
        
        # Update skill conditions - use skill NAME not ID
        try:
            routing_condition = models.SkillGroupRoutingCondition()
            routing_condition.routing_skill = skill.name  # Use skill NAME for display
            routing_condition.comparator = "GreaterThanOrEqualTo"
            routing_condition.proficiency = int(min_proficiency)
            routing_condition.child_conditions = []
            
            skill_condition = models.SkillGroupCondition()
            skill_condition.routing_skill_conditions = [routing_condition]
            skill_condition.language_skill_conditions = []
            skill_condition.operation = "And"
            
            update_body = {"skillConditions": [skill_condition]}
            self.routing_api.patch_routing_skillgroup(skill_group.id, update_body)
            self.log(f"  Updated skill condition: {skill.name} >= {int(min_proficiency)}")
        except ApiException as patch_e:
            self.log(f"  Warning: Could not update skill conditions: {patch_e}", "WARNING")
    
    def create_skill_expression_group(self, sxg_name, skill, min_proficiency=1.0, division=None):
        """Create a Skill Expression Group (Skill-based Routing Group) with skill-based membership."""
        try:
            # Check if SXG already exists via routing API - try name filter first
            existing_sg = None
            try:
                skill_groups = self.routing_api.get_routing_skillgroups(name=sxg_name)
                for sg in skill_groups.entities or []:
                    if sg.name.lower() == sxg_name.lower():
                        existing_sg = sg
                        break
            except TypeError:
                # If name parameter not supported, get all and filter
                skill_groups = self.routing_api.get_routing_skillgroups()
                for sg in skill_groups.entities or []:
                    if sg.name.lower() == sxg_name.lower():
                        existing_sg = sg
                        break
            
            if existing_sg:
                self.log(f"Skill Group '{sxg_name}' already exists - updating settings...")
                # Update existing SXG with skill conditions and divisions
                self._update_skill_group_settings(existing_sg, skill, min_proficiency)
                return existing_sg
            
            # Get all division IDs for member scope (Global is NOT a superset)
            all_division_ids = self.get_all_division_ids()
            
            import PureCloudPlatformClientV2.models as models
            
            # Step 1: Create skill group with basic info only
            skill_group_body = {
                "name": sxg_name,
                "description": f"Skill group for agents with skill {skill.name}"
            }
            
            skill_group = self.routing_api.post_routing_skillgroups(skill_group_body)
            self.log(f"Created Skill Group: {sxg_name} - ID: {skill_group.id}")
            
            # Step 2: Update with member divisions using dedicated endpoint
            if all_division_ids:
                try:
                    body = models.SkillGroupMemberDivisions()
                    body.add_division_ids = all_division_ids  # Just string IDs
                    self.routing_api.post_routing_skillgroup_members_divisions(skill_group.id, body=body)
                    self.log(f"  Set member divisions: {len(all_division_ids)} divisions")
                except ApiException as div_e:
                    self.log(f"  Warning: Could not set member divisions: {div_e}", "WARNING")
            
            # Step 3: Update with skill conditions using PATCH and SDK models
            try:
                # Build skill condition using SDK models - use skill NAME not ID
                routing_condition = models.SkillGroupRoutingCondition()
                routing_condition.routing_skill = skill.name  # Use skill NAME for display
                routing_condition.comparator = "GreaterThanOrEqualTo"
                routing_condition.proficiency = int(min_proficiency)
                routing_condition.child_conditions = []
                
                skill_condition = models.SkillGroupCondition()
                skill_condition.routing_skill_conditions = [routing_condition]
                skill_condition.language_skill_conditions = []
                skill_condition.operation = "And"
                
                update_body = {"skillConditions": [skill_condition]}
                skill_group = self.routing_api.patch_routing_skillgroup(skill_group.id, update_body)
                self.log(f"  Set skill condition: {skill.name} >= {int(min_proficiency)}")
            except ApiException as patch_e:
                self.log(f"  Warning: Could not set skill conditions via PATCH: {patch_e}", "WARNING")
            
            return skill_group
        except ApiException as e:
            self.log(f"Error creating Skill Group '{sxg_name}': {e}", "ERROR")
            return None
        except Exception as e:
            self.log(f"Unexpected error creating Skill Group '{sxg_name}': {e}", "ERROR")
            return None
    
    def create_queue(self, queue_name, division, sxg=None, acw_mode='OPTIONAL', acw_timeout_seconds=None):
        """Create a new queue with optional SXG membership.
        
        Args:
            queue_name: Name for the queue
            division: Division object
            sxg: Optional skill expression group for membership
            acw_mode: After Call Work mode - 'OPTIONAL', 'MANDATORY', or 'MANDATORY_TIMEOUT'
            acw_timeout_seconds: Timeout in seconds for MANDATORY_TIMEOUT mode (e.g., 300 for 5 minutes)
        """
        try:
            acw_label = 'Mandatory,Discretionary' if acw_mode == 'MANDATORY_TIMEOUT' else acw_mode.title()
            if acw_timeout_seconds:
                acw_label += f" ({acw_timeout_seconds}s)"
            
            # Build ACW settings
            acw_settings = {"wrapupPrompt": acw_mode}
            if acw_timeout_seconds and acw_mode == 'MANDATORY_TIMEOUT':
                acw_settings["timeoutMs"] = acw_timeout_seconds * 1000  # Convert to milliseconds
            
            # Check if queue already exists
            queues = self.routing_api.get_routing_queues(name=queue_name)
            if queues.entities:
                for queue in queues.entities:
                    if queue.name.lower() == queue_name.lower():
                        self.log(f"Queue '{queue_name}' already exists.")
                        # Update queue to ensure correct settings
                        try:
                            update_body = {
                                "name": queue_name,
                                "acwSettings": acw_settings,
                                "callingPartyName": "Guardian Life Insurance",
                                "callingPartyNumber": "+12129195645"
                            }
                            # Add SXG membership if provided
                            if sxg:
                                update_body["memberGroups"] = [{"id": sxg.id, "type": "SKILLGROUP"}]
                            queue = self.routing_api.put_routing_queue(queue.id, update_body)
                            self.log(f"  Updated queue settings (ACW={acw_label}, CallingParty=Guardian Life Insurance +12129195645)")
                        except ApiException as update_e:
                            self.log(f"  Note: Could not update queue settings: {update_e}", "WARNING")
                        return queue
            
            # Create new queue using dict-based body
            queue_body = {
                "name": queue_name,
                "division": {"id": division.id},
                "acwSettings": acw_settings,
                "skillEvaluationMethod": "ALL",
                "callingPartyName": "Guardian Life Insurance",
                "callingPartyNumber": "+12129195645"
            }
            
            # Add member group (SXG) if provided
            if sxg:
                queue_body["memberGroups"] = [
                    {
                        "id": sxg.id,
                        "type": "SKILLGROUP"
                    }
                ]
            
            queue = self.routing_api.post_routing_queues(queue_body)
            self.log(f"Created queue: {queue_name} - ID: {queue.id}")
            
            if sxg:
                self.log(f"  With SXG membership: {sxg.name}")
            
            return queue
        except ApiException as e:
            self.log(f"Error creating queue '{queue_name}': {e}", "ERROR")
            return None
        except Exception as e:
            self.log(f"Unexpected error creating queue '{queue_name}': {e}", "ERROR")
            return None
    
    def provision_agent(self, row):
        """Provision a single agent with all related objects."""
        self.log("=" * 60)
        self.log(f"Provisioning agent: {row['Name']}")
        self.log("=" * 60)
        
        # Get division
        division = self.get_division_by_name(row['Division'])
        if not division:
            self.log(f"Skipping agent - division not found: {row['Division']}", "ERROR")
            return False
        
        # Create user
        user = self.create_user(row['Name'], row['Email'], division)
        if not user:
            self.log(f"Skipping remaining steps - user creation failed", "ERROR")
            return False
        
        # Set user details (Title, Department) from AD
        title = row.get('_title', '')
        department = row.get('_department', '')
        if title or department:
            self.set_user_details(user, title=title if title else None, department=department if department else None)
        
        # Set user's manager from AD
        manager_email = row.get('_manager_email', '')
        if manager_email:
            self.set_user_manager(user, manager_email)
        
        # Get site and phone template for phone creation
        site = self.get_site_by_name(PHONE_LOCATION_NAME)
        phone_base = self.get_phone_base_settings(PHONE_TEMPLATE_NAME)
        
        if site and phone_base:
            # Create phone
            phone = self.create_phone(row['Phone'], user, division, site, phone_base)
        else:
            self.log(f"Skipping phone creation - site or template not found", "WARNING")
        
        # Create skill
        skill = self.create_skill(row['Skill'], division)
        if skill:
            # Assign skill to user at level 5
            self.assign_skill_to_user(user, skill, proficiency=5.0)
        
        # Create group (unless skip_group is set for this division)
        group = None
        division_config = DIVISION_CONFIG.get(row['Division'], {})
        if not division_config.get('skip_group'):
            group = self.create_group(row['Group'], division)
            if group:
                # Add user as both admin (owner) and member
                self.add_user_to_group(group, user, as_owner=True)
                
                # Check if group already has calls enabled with extension
                current_group = self.groups_api.get_group(group.id)
                has_extension = False
                if current_group.calls_enabled and current_group.addresses:
                    for addr in current_group.addresses:
                        if addr.extension:
                            has_extension = True
                            self.log(f"  Group already has calls enabled with extension: {addr.extension}")
                            if not getattr(current_group, 'voicemail_enabled', False):
                                self._enable_group_voicemail(group)
                            break
                
                if not has_extension:
                    # Enable calls on group with dynamically assigned extension and voicemail
                    group_extension = self.find_available_extension(start_range=8000, end_range=9999)
                    if group_extension:
                        self.enable_group_calls_with_extension(group, group_extension, enable_voicemail=True)
                    else:
                        self.log("Could not find available extension for group", "WARNING")
        else:
            self.log(f"  Skipping group creation (skip_group is set for {row['Division']})")
        
        # Set user phone numbers
        # Work Phone: Find available DID with 484-510 prefix
        # Work Phone 2: Main phone from AD (skip for AASM - they don't have Webex DIDs)
        # IM Claims special mode: if _work_phone_override is set, assign that to
        # Work Phone first, then assign DID pool number to Work Phone 2.
        work_phone = None
        work_phone2 = row.get('_ad_phone', '')
        division_name = row['Division']
        work_phone_override = str(row.get('_work_phone_override', '')).strip()
        
        # AASM agents don't need Work Phone 2 (no Webex DID to forward)
        if division_name == 'AASM':
            work_phone2 = ''
        elif division_name == 'IM Claims' and work_phone_override:
            if self.set_user_phone_numbers(user, work_phone=work_phone_override):
                self.log(f"IM Claims override: set Work Phone from Flag to {work_phone_override}")
            else:
                self.log("IM Claims override Work Phone update failed", "WARNING")
            # In IM Claims override mode, DID should populate Work Phone 2.
            work_phone2 = ''
        elif not work_phone2:
            self.log("No phone number found in Active Directory - Work Phone 2 will not be set", "WARNING")
        
        # Find an available DID for Work Phone
        available_did = self.find_available_did('1484510')
        if available_did:
            if division_name == 'IM Claims' and work_phone_override:
                work_phone2 = available_did
                self.log(f"Assigning DID to Work Phone 2: {work_phone2}")
            else:
                work_phone = available_did  # find_available_did now returns the phone number string
                self.log(f"Assigning DID to Work Phone: {work_phone}")
        else:
            if division_name == 'IM Claims' and work_phone_override:
                self.log("No available DID found for Work Phone 2 (484-510 prefix)", "WARNING")
            else:
                self.log("No available DID found for Work Phone (484-510 prefix)", "WARNING")
        
        # Set the user's phone numbers
        if work_phone or work_phone2:
            self.set_user_phone_numbers(user, work_phone=work_phone, work_phone2=work_phone2 if work_phone2 else None)
        
        # Assign roles based on Role column
        role_type = row.get('Role', '').strip()
        if role_type:
            self.assign_roles_by_type(user, role_type, division, division_name=division_name)
        
        # Add to work team if configured for this division
        work_team = row.get('_work_team')
        if work_team:
            self.add_user_to_work_team(user, work_team)
        
        # Assign extra skills if configured for this division (must already exist)
        extra_skills = row.get('_extra_skills')
        if extra_skills is not None and isinstance(extra_skills, (list, tuple)):
            for skill_name, proficiency in extra_skills:
                extra_skill = self.get_skill_by_name(skill_name)
                if extra_skill:
                    self.assign_skill_to_user(user, extra_skill, proficiency=float(proficiency))
                else:
                    self.log(f"Extra skill '{skill_name}' not found - skipping", "WARNING")
        
        # Add to extra groups if configured for this division (must already exist)
        extra_groups = row.get('_extra_groups')
        if extra_groups is not None and isinstance(extra_groups, (list, tuple)):
            for group_name in extra_groups:
                extra_group = self.get_group_by_name(group_name)
                if extra_group:
                    self.add_user_to_group(extra_group, user, as_owner=False)
                else:
                    self.log(f"Extra group '{group_name}' not found - skipping", "WARNING")
        
        # AASM-specific: Assign flag-prefix-based skill (e.g., MAS -> Broker_VM_Opt_MAS)
        flag = row.get('_flag', '')
        if flag and division_config.get('flag_prefix_skill_mapping'):
            flag_prefix = flag.split('_')[0] if '_' in flag else ''
            prefix_skill_mapping = division_config['flag_prefix_skill_mapping']
            if flag_prefix in prefix_skill_mapping:
                prefix_skill_name = prefix_skill_mapping[flag_prefix]
                prefix_skill = self.get_skill_by_name(prefix_skill_name)
                if prefix_skill:
                    self.assign_skill_to_user(user, prefix_skill, proficiency=5.0)
                else:
                    self.log(f"Flag prefix skill '{prefix_skill_name}' not found - skipping", "WARNING")
        
        # Create Skill Expression Group
        sxg = None
        if skill:
            sxg = self.create_skill_expression_group(row['SXG'], skill, min_proficiency=1.0, division=division)
        
        # Create Queue with SXG membership
        # Get ACW mode and timeout from division config (defaults to OPTIONAL)
        acw_mode = division_config.get('acw_mode', 'OPTIONAL')
        acw_timeout = division_config.get('acw_timeout_seconds')
        queue = self.create_queue(row['Queue'], division, sxg, acw_mode=acw_mode, acw_timeout_seconds=acw_timeout)
        
        self.log(f"Completed provisioning for: {row['Name']}")
        
        # Track agent details for post-processing (only for Agents, not Leaders)
        if role_type == 'Agent':
            # Get the group extension
            group_extension = None
            if group:
                current_group = self.groups_api.get_group(group.id)
                if current_group.addresses:
                    for addr in current_group.addresses:
                        if addr.extension:
                            group_extension = addr.extension
                            break
            
            self.provisioned_agents.append({
                'name': row['Name'],
                'email': row['Email'],
                'racf': row.get('RACF', ''),
                'samaccountname': row.get('AD_SamAccountName', ''),
                'stub': row.get('Stub', ''),
                'skill': row['Skill'],
                'group': row['Group'],
                'sxg': row['SXG'],
                'queue': row['Queue'],
                'division': row['Division'],
                'flag': row.get('_flag', ''),  # AASM flag value
                'original_did': row.get('_ad_phone', ''),
                'has_ad_phone': bool(row.get('_ad_phone', '').strip()),
                'genesys_did': work_phone or work_phone2 or '',
                'group_extension': group_extension or ''
            })
        
        return True
    
    # =========================================================================
    # Data Table Methods
    # =========================================================================
    
    def get_data_table_by_name(self, table_name):
        """Get a data table by its name."""
        if table_name in self._data_tables_cache:
            return self._data_tables_cache[table_name]
        
        try:
            # Search for data tables
            page = 1
            while True:
                tables = self.architect_api.get_flows_datatables(page_number=page, page_size=100)
                for table in tables.entities or []:
                    if table.name == table_name:
                        self._data_tables_cache[table_name] = table
                        return table
                
                if not tables.entities or len(tables.entities) < 100:
                    break
                page += 1
                if page > 10:  # Safety limit
                    break
            
            self.log(f"Data table '{table_name}' not found.", "ERROR")
            return None
        except ApiException as e:
            self.log(f"Error getting data table '{table_name}': {e}", "ERROR")
            return None
    
    def backup_data_table(self, table_name, output_dir):
        """Download a data table as a CSV backup file."""
        table = self.get_data_table_by_name(table_name)
        if not table:
            return None
        
        try:
            # Get the full table definition to get schema with column order
            full_table = self.architect_api.get_flows_datatable(table.id, expand='schema')
            
            # Get all rows from the data table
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
                if page > 100:  # Safety limit for very large tables
                    break
            
            if not all_rows:
                self.log(f"Data table '{table_name}' is empty - no backup needed")
                return None
            
            # Create backup filename with timestamp
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_filename = f"BACKUP_{table_name}_{timestamp}.csv"
            backup_path = os.path.join(output_dir, backup_filename)
            
            # Get column order from schema's displayOrder property
            columns = []
            if full_table.schema and hasattr(full_table.schema, 'properties') and full_table.schema.properties:
                # Build list of (displayOrder, columnName) tuples
                col_order = []
                for col_name, col_def in full_table.schema.properties.items():
                    if col_name.startswith('_'):
                        continue  # Skip internal fields
                    display_order = 0
                    if isinstance(col_def, dict):
                        display_order = col_def.get('displayOrder', 999)
                    elif hasattr(col_def, 'get'):
                        display_order = col_def.get('displayOrder', 999)
                    else:
                        # Try to access as attribute
                        display_order = getattr(col_def, 'displayOrder', 999) if hasattr(col_def, 'displayOrder') else 999
                    col_order.append((display_order, col_name))
                
                # Sort by displayOrder
                col_order.sort(key=lambda x: x[0])
                columns = [col_name for _, col_name in col_order]
            
            # Fallback: get columns from first row if schema parsing failed
            if not columns and all_rows:
                first_row = all_rows[0]
                columns = [k for k in first_row.keys() if not k.startswith('_')]
            
            # Write CSV
            with open(backup_path, 'w', encoding='utf-8', newline='') as f:
                import csv
                writer = csv.DictWriter(f, fieldnames=columns, extrasaction='ignore')
                writer.writeheader()
                for row in all_rows:
                    # Filter out internal fields
                    filtered_row = {k: v for k, v in row.items() if not k.startswith('_')}
                    writer.writerow(filtered_row)
            
            self.log(f"Backed up data table '{table_name}' to {backup_filename} ({len(all_rows)} rows)")
            return backup_path
            
        except ApiException as e:
            self.log(f"Error backing up data table '{table_name}': {e}", "ERROR")
            return None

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

    def add_row_to_data_table(self, table_name, row_data):
        """Add a row to a data table.
        
        Args:
            table_name: Name of the data table
            row_data: Dictionary of column_name: value pairs
        
        Returns:
            True if successful, False otherwise
        """
        table = self.get_data_table_by_name(table_name)
        if not table:
            return False
        
        try:
            # The row data needs to have a 'key' field as the primary key
            # For our use case, we'll use the first column's value as the key
            if 'key' not in row_data:
                # Use the first value as the key
                first_key = list(row_data.keys())[0]
                row_data['key'] = row_data[first_key]

            row_key = str(row_data.get('key', ''))

            self.architect_api.post_flows_datatable_rows(
                datatable_id=table.id,
                data_table_row=row_data
            )
            self.log(f"  Added row to '{table_name}': key={row_key}")
            return True

        except ApiException as e:
            if "409" in str(e) or "already exists" in str(e).lower():
                # Key already exists: overwrite existing row with latest values.
                try:
                    self.architect_api.put_flows_datatable_row(
                        datatable_id=table.id,
                        row_id=row_key,
                        body=row_data
                    )
                    self.log(f"  Updated existing row in '{table_name}': key={row_key}")
                    return True
                except ApiException as put_e:
                    self.log(
                        f"Error updating existing row in data table '{table_name}' (key={row_key}): {put_e}",
                        "ERROR"
                    )
                    return False
            self.log(f"Error adding row to data table '{table_name}': {e}", "ERROR")
            return False
    
    def update_calltypes_table(self, table_name, output_dir):
        """Backup CallTypes table and add new entries for provisioned agents."""
        if not self.provisioned_agents:
            return None
        
        if not table_name:
            self.log("No CallTypes table configured for this division", "WARNING")
            return None
        
        # Backup the table first
        self.backup_data_table(table_name, output_dir)
        
        # Add rows for each agent
        for agent in self.provisioned_agents:
            row_data = self._build_calltypes_row(agent, default_exception_profile='')
            if self._data_table_row_matches(table_name, row_data):
                self.log(f"  CallTypes row already correct for {agent['name']} - skipping")
                continue
            self.add_row_to_data_table(table_name, row_data)
        
        self.log(f"Updated CallTypes table '{table_name}' with {len(self.provisioned_agents)} entries")
        return True
    
    def update_targets_table(self, table_name, output_dir):
        """Backup Targets table and add new entries for provisioned agents."""
        if not self.provisioned_agents:
            return None
        
        if not table_name:
            self.log("No Targets table configured for this division", "WARNING")
            return None
        
        # Backup the table first
        self.backup_data_table(table_name, output_dir)
        
        # Add rows for each agent (1-2 rows per agent depending on division)
        rows_added = 0
        for agent in self.provisioned_agents:
            for row_data in self._build_targets_rows(agent):
                row_kind = "Targets VM row" if row_data['target_type'] == 'Voicemail' else "Targets row"
                if self._data_table_row_matches(table_name, row_data):
                    self.log(f"  {row_kind} already correct for key={row_data['key']} - skipping")
                elif self.add_row_to_data_table(table_name, row_data):
                    rows_added += 1
        
        self.log(f"Updated Targets table '{table_name}' with {rows_added} entries")
        return True
    
    def update_agent_info_table(self, table_name, output_dir):
        """Backup Agent Info table and add new entries for provisioned ASM agents.
        
        For GLIC_TOM_Agent_Info, each row has:
            key / agent_racfid = RACF
            primary_target = RACF
        """
        if not self.provisioned_agents:
            return None
        
        if not table_name:
            self.log("No Agent Info table configured for this division", "WARNING")
            return None
        
        # Backup the table first
        self.backup_data_table(table_name, output_dir)
        
        # Add rows for each agent
        rows_added = 0
        for agent in self.provisioned_agents:
            racf = agent.get('racf', '')
            
            if not racf:
                self.log(f"  Skipping agent info row - no RACF for {agent['name']}", "WARNING")
                continue
            
            row_data = {
                'key': racf,  # key column (displayed as 'agent_racfid')
                'primary_target': racf,
            }
            
            if self._data_table_row_matches(table_name, row_data):
                self.log(f"  Agent Info row already correct for {agent['name']} - skipping")
                continue
            if self.add_row_to_data_table(table_name, row_data):
                rows_added += 1
        
        self.log(f"Updated Agent Info table '{table_name}' with {rows_added} entries")
        return True
    
    def update_transfers_table(self, table_name, output_dir):
        """Backup GLIC_Transfers and add a row per agent using transfers_row_config."""
        if not self.provisioned_agents:
            return None

        if not table_name:
            self.log("No Transfers table configured for this division", "WARNING")
            return None

        self.backup_data_table(table_name, output_dir)

        rows_added = 0
        for agent in self.provisioned_agents:
            division = agent['division']
            div_config = DIVISION_CONFIG.get(division, {})
            transfers_config = div_config.get('transfers_row_config')
            if not transfers_config:
                continue

            group_ext = agent.get('group_extension', '')
            stub = agent.get('stub', '')
            if not group_ext or not stub:
                self.log(
                    f"  Skipping GLIC_Transfers for {agent['name']} - missing group_extension or stub",
                    "WARNING",
                )
                continue

            calltype = transfers_config['calltype_prefix']
            lob = transfers_config['lob']

            row_data = {
                'key': f"1610199{group_ext}",
                'LOB': lob,
                'CallType': f"{calltype}_{stub}",
            }

            if self._data_table_row_matches(table_name, row_data):
                self.log(f"  GLIC_Transfers row already correct for {agent['name']} - skipping")
                continue

            if self.add_row_to_data_table(table_name, row_data):
                rows_added += 1

        self.log(f"Updated Transfers table '{table_name}' with {rows_added} entries")
        return True

    @staticmethod
    def _resolve_vm_target(division, div_config, racf, flag):
        """Resolve voicemail target name for ASM/AASM Targets rows."""
        if division == 'AASM' and flag:
            flag_vm_mapping = div_config.get('flag_vm_mapping', {})
            return flag_vm_mapping.get(flag, f'{racf}_VM')
        return f'{racf}_VM'

    def _build_calltypes_row(self, agent, default_exception_profile=''):
        """Build one CallTypes row for an agent."""
        skill = agent['skill']
        queue = agent['queue']
        division = agent['division']
        racf = agent.get('racf', '')

        div_config = DIVISION_CONFIG.get(division, {})
        ct_config = div_config.get('calltypes_row_config')

        if ct_config:
            prefix = div_config.get('prefix', '')
            row_key = f"{prefix} {racf}"
            profile_timings = f"{ct_config.get('profile_timings_prefix', '')}{racf}"

            if division == 'AASM':
                closed_target = 'Broker_Closed_2'
                unstaffed_target = 'Broker_Closed_2'
            else:
                closed_target = ct_config.get('closed_target', '')
                unstaffed_target = ct_config.get('unstaffed_target', '')

            return {
                'key': row_key,
                'Queue': queue,
                'Timezone': ct_config.get('timezone', 'America/New_York'),
                'Initial_Priority': ct_config.get('initial_priority', 1),
                'Transfer_Priority': ct_config.get('transfer_priority', 2),
                'Profile_Timings': profile_timings,
                'Exception_Profile': ct_config.get('exception_profile', ''),
                'Holiday_Profile': ct_config.get('holiday_profile', ''),
                'BusinessHours_Flag': ct_config.get('businesshours_flag', False),
                'Holiday_Flag': ct_config.get('holiday_flag', False),
                'Exception_Flag': ct_config.get('exception_flag', False),
                'Unstaffed_Flag': ct_config.get('unstaffed_flag', False),
                'Custom_Attach': ct_config.get('custom_attach', False),
                'Holiday_Target': ct_config.get('holiday_target', ''),
                'Closed_Target': closed_target,
                'Unstaffed_Target': unstaffed_target,
                'Callback_Timings': ct_config.get('callback_timings', ''),
            }

        return {
            'key': skill,
            'Queue': queue,
            'Timezone': 'America/New_York',
            'Initial_Priority': 1,
            'Transfer_Priority': 2,
            'Profile_Timings': f'24_7:{skill}',
            'Exception_Profile': default_exception_profile,
            'Holiday_Profile': '',
            'BusinessHours_Flag': False,
            'Holiday_Flag': False,
            'Exception_Flag': False,
            'Unstaffed_Flag': False,
            'Custom_Attach': False,
            'Holiday_Target': '',
            'Closed_Target': '',
            'Unstaffed_Target': '',
            'Callback_Timings': '',
        }

    def _build_targets_rows(self, agent):
        """Build one or two Targets rows for an agent."""
        skill = agent['skill']
        queue = agent['queue']
        group = agent['group']
        email = agent['email']
        division = agent['division']
        racf = agent.get('racf', '')

        div_config = DIVISION_CONFIG.get(division, {})
        targets_config = div_config.get('targets_row_config', {})

        rows = []

        if targets_config.get('use_asm_format'):
            prefix = div_config.get('prefix', 'AASM')
            flag = agent.get('flag', '')
            vm_target = self._resolve_vm_target(division, div_config, racf, flag)
            target_dest = f'{prefix}_{racf}_Group'

            rows.append({
                'key': f'{prefix}_{racf}',
                'queue': skill,
                'skill': skill,
                'virtual_queue': f'VQ_{skill}',
                'target_type': targets_config.get('target_type', 'Skill'),
                'target_dest': target_dest,
                'target_dest_type': targets_config.get('target_dest_type', ''),
                'profile_treatment': targets_config.get('profile_treatment', ''),
                'treatment': targets_config.get('treatment', ''),
                'overflow_target': vm_target,
                'target_unstaffed_overflow': vm_target,
                'ewt_threshold': targets_config.get('ewt_threshold', 0),
                'ewt_check': targets_config.get('ewt_check', False),
                'callback_check': targets_config.get('callback_check', False),
                'optout_check': targets_config.get('optout_check', False),
                'optout': targets_config.get('optout', ''),
                'service_levels': targets_config.get('service_levels', 0),
                'queue_SL': targets_config.get('queue_sl', ''),
                'offshore_target': targets_config.get('offshore_target', ''),
                'OnShoreTarget %': targets_config.get('onshore_target_pct', 0),
                'Prefix': targets_config.get('prefix', ''),
                'message': targets_config.get('message', ''),
                'target_unstaffed_check': targets_config.get('target_unstaffed_check', False),
            })

            # AASM does not get voicemail row
            if division != 'AASM':
                rows.append({
                    'key': vm_target,
                    'queue': '',
                    'skill': '',
                    'virtual_queue': '',
                    'target_type': 'Voicemail',
                    'target_dest': target_dest,
                    'target_dest_type': '',
                    'profile_treatment': '',
                    'treatment': '',
                    'overflow_target': '',
                    'target_unstaffed_overflow': '',
                    'ewt_threshold': 0,
                    'ewt_check': False,
                    'callback_check': False,
                    'optout_check': False,
                    'optout': '',
                    'service_levels': 0,
                    'queue_SL': '',
                    'offshore_target': '',
                    'OnShoreTarget %': 0,
                    'Prefix': '',
                    'message': '',
                    'target_unstaffed_check': False,
                })

            return rows

        overflow_target = targets_config.get('overflow_target', '').format(skill=skill)
        rows.append({
            'key': skill,
            'queue': queue,
            'skill': skill,
            'virtual_queue': f'VQ_{queue}',
            'target_type': 'Direct',
            'target_dest': email,
            'target_dest_type': '',
            'profile_treatment': targets_config.get('profile_treatment', ''),
            'treatment': '',
            'overflow_target': overflow_target,
            'target_unstaffed_overflow': targets_config.get('target_unstaffed_overflow', ''),
            'ewt_threshold': 0,
            'ewt_check': False,
            'callback_check': False,
            'optout_check': False,
            'optout': '',
            'service_levels': 0,
            'queue_SL': '',
            'offshore_target': '',
            'OnShoreTarget %': 0,
            'Prefix': '',
            'message': targets_config.get('message', ''),
            'target_unstaffed_check': targets_config.get('target_unstaffed_check', False),
        })
        rows.append({
            'key': f'{skill}_VM',
            'queue': '',
            'skill': '',
            'virtual_queue': '',
            'target_type': 'Voicemail',
            'target_dest': group,
            'target_dest_type': '',
            'profile_treatment': '',
            'treatment': '',
            'overflow_target': '',
            'target_unstaffed_overflow': '',
            'ewt_threshold': 0,
            'ewt_check': False,
            'callback_check': False,
            'optout_check': False,
            'optout': '',
            'service_levels': 0,
            'queue_SL': '',
            'offshore_target': '',
            'OnShoreTarget %': 0,
            'Prefix': '',
            'message': '',
            'target_unstaffed_check': False,
        })
        return rows

    def generate_agent_info_import(self, output_dir):
        """Generate TOM_Agent-import.csv with the same data inserted into the agent info table."""
        if not self.provisioned_agents:
            return None
        
        import csv
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_file = os.path.join(output_dir, f'TOM_Agent-import_{timestamp}.csv')
        
        # Column headers matching the data table schema
        headers = ['key', 'primary_target']
        
        rows = []
        for agent in self.provisioned_agents:
            racf = agent.get('racf', '')
            
            if not racf:
                continue
            
            row = {
                'key': racf,
                'primary_target': racf,
            }
            rows.append(row)
        
        if not rows:
            return None
        
        with open(output_file, 'w', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=headers)
            writer.writeheader()
            writer.writerows(rows)
        
        self.log(f"Generated TOM_Agent-import_{timestamp}.csv with {len(rows)} entries")
        return output_file
    
    def generate_calltypes_import(self, output_dir):
        """Generate CallTypes-import.csv with the same data inserted into the data table."""
        if not self.provisioned_agents:
            return None
        
        import csv
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_file = os.path.join(output_dir, f'CallTypes-import_{timestamp}.csv')
        
        # Column headers matching the data table schema
        headers = ['key', 'Queue', 'Timezone', 'Initial_Priority', 'Transfer_Priority',
                   'Profile_Timings', 'Exception_Profile', 'Holiday_Profile', 'BusinessHours_Flag',
                   'Holiday_Flag', 'Exception_Flag', 'Unstaffed_Flag', 'Custom_Attach',
                   'Holiday_Target', 'Closed_Target', 'Unstaffed_Target', 'Callback_Timings']
        
        rows = []
        for agent in self.provisioned_agents:
            rows.append(self._build_calltypes_row(agent, default_exception_profile='DUMMY'))
        
        # Check if file exists to determine if we need headers
        file_exists = os.path.exists(output_file)
        
        with open(output_file, 'a', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=headers)
            if not file_exists:
                writer.writeheader()
            writer.writerows(rows)
        
        self.log(f"Generated CallTypes-import_{timestamp}.csv with {len(rows)} entries")
        return output_file
    
    def generate_targets_import(self, output_dir):
        """Generate Targets-import.csv with the same data inserted into the data table."""
        if not self.provisioned_agents:
            return None
        
        import csv
        
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_file = os.path.join(output_dir, f'Targets-import_{timestamp}.csv')
        
        # Column headers matching the data table schema
        headers = ['key', 'queue', 'skill', 'virtual_queue', 'target_type', 'target_dest',
                   'target_dest_type', 'profile_treatment', 'treatment', 'overflow_target',
                   'target_unstaffed_overflow', 'ewt_threshold', 'ewt_check', 'callback_check',
                   'optout_check', 'optout', 'service_levels', 'queue_SL', 'offshore_target',
                   'OnShoreTarget %', 'Prefix', 'message', 'target_unstaffed_check']
        
        rows = []
        for agent in self.provisioned_agents:
            rows.extend(self._build_targets_rows(agent))
        
        # Check if file exists to determine if we need headers
        file_exists = os.path.exists(output_file)
        
        with open(output_file, 'a', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=headers)
            if not file_exists:
                writer.writeheader()
            writer.writerows(rows)
        
        self.log(f"Generated Targets-import_{timestamp}.csv with {len(rows)} entries")
        return output_file
    
    def generate_agent_instruction_files(self, output_dir, calltypes_table=None, targets_table=None):
        """Generate instruction TXT files for each provisioned agent."""
        if not self.provisioned_agents:
            return []
        
        files_created = []
        
        for agent in self.provisioned_agents:
            name = agent['name']
            filename = f"README - {name}.txt"
            output_file = os.path.join(output_dir, filename)
            
            samaccountname = agent.get('samaccountname', '')
            samaccountname_line = f"\nAD Login (SamAccountName): {samaccountname}" if samaccountname else ""
            
            # Build data tables section
            calltypes_line = calltypes_table if calltypes_table else "(not configured for this division)"
            targets_line = targets_table if targets_table else "(not configured for this division)"
            
            # Build phone numbers section
            has_ad_phone = agent.get('has_ad_phone', False)
            division = agent.get('division', '')
            group_extension = agent.get('group_extension', '')
            
            # AASM agents have groups but no Webex DID forwarding
            if division == 'AASM':
                phone_section = f"""Phone Numbers
-------------
Newly Assigned Genesys DID (Work Phone): {agent['genesys_did']}
Group Extension: {group_extension}"""
            elif has_ad_phone:
                phone_section = f"""Phone Numbers
-------------
Original DID (Work Phone 2): {agent['original_did']}
Newly Assigned Genesys DID (Work Phone): {agent['genesys_did']}
Group Extension: {group_extension}"""
            else:
                phone_section = f"""Phone Numbers
-------------
Original DID (Work Phone 2): ** NOT SET - No phone number found in Active Directory **
Newly Assigned Genesys DID (Work Phone): {agent['genesys_did']}
Group Extension: {group_extension}

*** WARNING: Agent does not have a phone number in Active Directory.
    Work Phone 2 was NOT set. See MANUAL STEPS REQUIRED below. ***"""
            
            # Build manual steps section based on whether AD phone was available
            # (AASM agents skip this entirely as they have no Webex DNs)
            if division == 'AASM':
                webex_section = ""
            elif has_ad_phone:
                webex_section = f"""TRANSLATION PATTERN
-------------------------
In Webex/CUCM, set up a Translation Pattern:
- Source: {agent['original_did']}
- Destination: 1-610-199-{group_extension}

Additionally:
- Move the DID {agent['original_did']} to the BLOCK_DN partition
- Remove the associated Webex phone
- Remove the Unity voicemail box"""
            else:
                webex_section = f"""PHONE ASSIGNMENT (REQUIRED)
--------------------------------------
** No phone number was found in Active Directory for this agent. **

1. ASSIGN A PHONE NUMBER:
   - In Webex/CUCM, assign a new phone number (DID) to this agent
   - Note the assigned DID for the following steps

2. SET UP TRANSLATION PATTERN:
   - Source: [the newly assigned DID]
   - Destination: 1-610-199-{group_extension}

3. ADDITIONAL CUCM STEPS:
   - Move the assigned DID to the BLOCK_DN partition

4. UPDATE ACTIVE DIRECTORY:
   - Add the assigned phone number to this user's record in Active Directory
   - This ensures future provisioning scripts have the correct phone number

5. UPDATE GENESYS CLOUD:
   - In Genesys Cloud Admin > People, update this agent's Work Phone 2
     with the newly assigned DID"""
            
            # Build Group line for Objects Created section
            group_line = agent['group']
            
            # Timestamp for the README file
            readme_timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            
            content = f"""Agent Provisioning Details
============================
Generated: {readme_timestamp}

Name: {agent['name']}
Email: {agent['email']}{samaccountname_line}
Division: {agent['division']}

{phone_section}

Genesys Cloud Objects Created
-----------------------------
Skill: {agent['skill']}
Group: {group_line}
SXG:   {agent['sxg']}
Queue: {agent['queue']}

Data Tables Updated
-------------------
CallTypes Table: {calltypes_line}
Targets Table:   {targets_line}

Backup files have been saved to the output directory.

============================
MANUAL STEPS REQUIRED
============================

ADDITIONAL SKILLS
-----------------
If the agent requires skills beyond the personal skill ({agent['skill']}),
add them manually in Genesys Cloud Admin > People > Skills.

ADDITIONAL ROLES
----------------
If the agent requires roles beyond the standard Agent, Voicemail, and
Agent Transfer roles, add them manually in Genesys Cloud Admin > People.

{webex_section}

============================
"""
            
            with open(output_file, 'w', encoding='utf-8') as f:
                f.write(content)
            
            files_created.append(output_file)
            self.log(f"Generated instruction file: {filename}")
        
        return files_created


def test_ad_lookup(identifier):
    """
    Test AD lookup for a SamAccountName or email address.
    
    Usage: python complex_agents.py --test-ad klouis1              (SamAccountName)
           python complex_agents.py --test-ad kevin_louis@glic.com  (email)
    
    Requires environment variables:
        AD_SERVER, AD_BASE_DN, AD_USER, AD_PASSWORD
    """
    is_email = '@' in identifier
    lookup_type = "email" if is_email else "SamAccountName"
    
    print(f"\nTesting AD lookup by {lookup_type}: {identifier}")
    print("-" * 50)
    
    ad = ADLookup()
    if not ad.connect():
        print("Failed to connect to Active Directory via LDAP")
        print("Please ensure AD_SERVER, AD_BASE_DN, AD_USER, AD_PASSWORD are set")
        return None
    
    # Use appropriate lookup method based on input type
    if is_email:
        result = ad.lookup_user_by_email(identifier)
    else:
        result = ad.lookup_user_by_samaccountname(identifier)
    
    ad.disconnect()
    
    if result:
        print("\nUser Found:")
        print(f"  Name:            {result['name']}")
        print(f"  SamAccountName:  {result['samaccountname']}")
        print(f"  Email:           {result['email']}")
        print(f"  Department:      {result['department']}")
        print(f"  Title:           {result['title']}")
        print(f"  Phone:           {result.get('phone', 'N/A')}")
        print(f"  Manager:         {result.get('manager_name', 'N/A')}")
        print(f"  Manager Email:   {result.get('manager_email', 'N/A')}")
    else:
        print(f"\nNo user found for {lookup_type}: {identifier}")
    
    return result


def main():
    """Main entry point."""
    args = sys.argv[1:]

    # Handle --test-ad flag for testing AD lookups
    if len(args) >= 2 and args[0] == '--test-ad':
        identifier = args[1]
        test_ad_lookup(identifier)
        sys.exit(0)

    if len(args) != 1:
        print("Usage: python complex_agents.py <csv_file | -batch>")
        print("       python complex_agents.py --test-ad <samaccountname>")
        print("\nCSV Format:")
        print("  Division,RACF,Flag")
        print("\nValid Divisions: Executive Benefits, IM Claims, ASM, AASM")
        print("\nFlag Rules:")
        print("  - Must be empty for: Executive Benefits, ASM")
        print("  - Optional for IM Claims: 10-digit phone number (e.g., 4845551234)")
        print("  - Must be set for AASM (see valid values below)")
        print("\nValid AASM Flag Values:")
        print("  MAS_DC_Car, MAS_FL, MAS_GtrAtlanta, MAS_PA")
        print("  MicroSeg_Chicago, MicroSeg_Denver")
        print("  North_Chicago, North_GreaterNY, North_GreatLakes, North_NEUpstate")
        print("  West_Heartland, West_NCal, West_SCal, West_TX")
        print("\nExamples:")
        print("  Executive Benefits,klouis1,")
        print("  IM Claims,jdoe1,4845551234")
        print("  AASM,jsmith1,MAS_DC_Car")
        print("\nTo test AD lookup:")
        print("  python complex_agents.py --test-ad klouis1")
        sys.exit(1)

    if args[0] in ("-batch", "--batch"):
        csv_file = get_default_input_file(__file__, "csv")
    else:
        csv_file = args[0]
    
    if not os.path.exists(csv_file):
        print(f"Error: CSV file not found: {csv_file}")
        sys.exit(1)
    
    # Record start time
    start_time = datetime.now()
    print(f"\nScript started at: {start_time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Input file: {csv_file}")
    
    # Division configuration is defined at module level (see DIVISION_CONFIG near top of file)
    
    # Read CSV file
    try:
        # Read CSV with explicit settings to handle edge cases
        df = pd.read_csv(csv_file, index_col=False)
        required_columns = ['Division', 'RACF']
        
        missing_columns = [col for col in required_columns if col not in df.columns]
        if missing_columns:
            print(f"Error: Missing required columns: {missing_columns}")
            print(f"Found columns: {list(df.columns)}")
            sys.exit(1)
        
        # Ensure Flag column exists
        if 'Flag' not in df.columns:
            df['Flag'] = ''
        
        print(f"Loaded {len(df)} agents from CSV file")
    except Exception as e:
        print(f"Error reading CSV file: {e}")
        sys.exit(1)
    
    # Sanity check: Only allow specific divisions
    ALLOWED_DIVISIONS = ['ASM', 'AASM', 'Executive Benefits', 'IM Claims']
    unique_divisions = df['Division'].dropna().str.strip().unique().tolist()
    
    invalid_divisions = [d for d in unique_divisions if d not in ALLOWED_DIVISIONS]
    if invalid_divisions:
        print(f"\nError: This script is ONLY for use with divisions: {ALLOWED_DIVISIONS}")
        print(f"Invalid division(s) found: {invalid_divisions}")
        sys.exit(1)
    
    # Sanity check: All agents must be in the same division
    if len(unique_divisions) > 1:
        print(f"\nError: All agents in the CSV must be in the same division.")
        print(f"Found multiple divisions: {unique_divisions}")
        print("You're pushing your luck.")
        sys.exit(1)
    
    # Validate divisions and flags
    print("\nValidating CSV data...")
    errors = []
    for idx, row in df.iterrows():
        row_num = int(idx) + 2  # +2 for 1-based indexing and header row
        division = str(row['Division']).strip()
        racf = str(row['RACF']).strip()
        flag = str(row.get('Flag', '')).strip()
        flag_is_empty = not flag or flag.lower() == 'nan'
        
        # Check division is valid
        if division not in DIVISION_CONFIG:
            errors.append(f"Row {row_num}: Invalid division '{division}'. Valid: {list(DIVISION_CONFIG.keys())}")
            continue
        
        # Check flag requirements
        config = DIVISION_CONFIG[division]
        if division == 'IM Claims':
            # IM Claims optionally allows a 10-digit Work Phone override in Flag.
            if not flag_is_empty and not is_valid_10_digit_phone(flag):
                errors.append(
                    f"Row {row_num}: Division 'IM Claims' Flag must be a 10-digit phone number when set (got '{flag}')"
                )
        elif config['requires_flag'] and flag_is_empty:
            errors.append(f"Row {row_num}: Division '{division}' requires Flag to be set")
        elif not config['requires_flag'] and not flag_is_empty:
            errors.append(f"Row {row_num}: Division '{division}' requires Flag to be empty (got '{flag}')")
        
        # Check if flag value is valid for divisions with valid_flags list (e.g., AASM)
        if not flag_is_empty and 'valid_flags' in config:
            valid_flags = config['valid_flags']
            if flag not in valid_flags:
                errors.append(f"Row {row_num}: Invalid flag '{flag}' for division '{division}'. Valid flags: {valid_flags}")
    
    if errors:
        print("\nValidation errors:")
        for err in errors:
            print(f"  - {err}")
        sys.exit(1)
    
    print("  Validation passed!")
    
    # Look up AD info for all agents
    print("\nLooking up users in Active Directory...")
    ad = ADLookup()
    if not ad.connect():
        print("ERROR: Could not connect to Active Directory")
        sys.exit(1)
    
    # Add columns for AD data and derived values
    df['Name'] = ''
    df['Email'] = ''
    df['Stub'] = ''
    df['Phone'] = ''
    df['Skill'] = ''
    df['Group'] = ''
    df['SXG'] = ''
    df['Queue'] = ''
    df['Role'] = 'Agent'  # Default role
    df['_work_team'] = ''  # Work team (division-specific)
    df['_extra_skills'] = None  # Extra skills to assign (division-specific)
    df['_extra_groups'] = None  # Extra groups to add to (division-specific)
    df['_title'] = ''  # Title from AD
    df['_department'] = ''  # Department from AD
    df['_manager_name'] = ''  # Manager's name from AD
    df['_manager_email'] = ''  # Manager's email from AD
    df['_ad_phone'] = ''  # Main phone number from AD (for Work Phone 2)
    df['_flag'] = ''  # Flag value for AASM (used to build targeting value)
    df['_work_phone_override'] = ''  # IM Claims optional Work Phone override from Flag
    
    ad_errors = []
    for idx, row in df.iterrows():
        row_num = int(idx) + 2  # +2 for 1-based indexing and header row
        racf = str(row['RACF']).strip()
        division = str(row['Division']).strip()
        
        # Look up user in AD
        user_info = ad.lookup_user_by_samaccountname(racf)
        if not user_info:
            ad_errors.append(f"Row {row_num}: Could not find RACF '{racf}' in Active Directory")
            continue
        
        # Set Name and Email from AD
        df.at[idx, 'Name'] = user_info['name']
        df.at[idx, 'Email'] = user_info['email']
        
        # Build stub from email (remove @glic.com suffix)
        email = user_info['email'] or ''
        if '@' in email:
            stub = email.split('@')[0]
        else:
            stub = racf  # Fallback to RACF if no email
        df.at[idx, 'Stub'] = stub
        
        # Get prefix for this division
        prefix = DIVISION_CONFIG[division]['prefix']
        div_config = DIVISION_CONFIG[division]
        flag = str(row.get('Flag', '')).strip()
        if flag.lower() == 'nan':
            flag = ''

        # IM Claims: optional Work Phone override from Flag (validated above).
        if division == 'IM Claims' and flag:
            df.at[idx, '_work_phone_override'] = flag
        
        # Build derived values based on division
        df.at[idx, 'Phone'] = f"{stub}_WebRTC"
        
        # Check if this division uses flag-based skills (like AASM)
        if div_config.get('use_flag_based_skill') and flag:
            # AASM uses {flag}_AASM{number} pattern - will be resolved after Genesys auth
            df.at[idx, 'Skill'] = '__FLAG_BASED__'
            df.at[idx, 'SXG'] = '__FLAG_BASED__'  # Same as skill for AASM
            df.at[idx, 'Queue'] = '__FLAG_BASED__'  # Same as skill for AASM
            df.at[idx, 'Group'] = f"{prefix}_{racf}_Group"  # AASM uses AASM_{RACF}_Group
            df.at[idx, '_flag'] = flag  # Store the flag for later resolution
        # Check if this division uses numbered skills (like ASM)
        elif div_config.get('use_numbered_skill'):
            # Placeholder - will be resolved after Genesys auth
            df.at[idx, 'Skill'] = '__NUMBERED__'
            df.at[idx, 'SXG'] = '__NUMBERED__'  # Same as skill for ASM
            df.at[idx, 'Queue'] = '__NUMBERED__'  # Same as skill for ASM
            df.at[idx, 'Group'] = f"{prefix}_{racf}_Group"  # ASM uses AASM_{RACF}_Group
        else:
            # Standard naming
            df.at[idx, 'Skill'] = f"{prefix}_{stub}"
            df.at[idx, 'Group'] = f"{prefix}_{stub}"
            df.at[idx, 'SXG'] = f"{prefix}_SXG_{stub}"
            df.at[idx, 'Queue'] = f"{prefix}_Q_{stub}"
        
        # Set work team if configured for this division
        work_team = DIVISION_CONFIG[division].get('work_team')
        if work_team:
            df.at[idx, '_work_team'] = work_team
        
        # ASM-specific: Build work team name from manager's last name
        if division == 'ASM':
            manager_name = user_info.get('manager_name') or ''
            if manager_name:
                # Extract last name (assumes "First Last" or "First Middle Last" format)
                name_parts = manager_name.strip().split()
                if name_parts:
                    manager_last_name = name_parts[-1]  # Last word is the last name
                    df.at[idx, '_work_team'] = f"ASM_Team_{manager_last_name}"
        
        # Set extra skills if configured for this division
        extra_skills = DIVISION_CONFIG[division].get('extra_skills')
        if extra_skills:
            df.at[idx, '_extra_skills'] = extra_skills
        
        # Set extra groups if configured for this division
        extra_groups = DIVISION_CONFIG[division].get('extra_groups')
        if extra_groups:
            df.at[idx, '_extra_groups'] = extra_groups
        
        # Set Title, Department, and Manager from AD lookup
        df.at[idx, '_title'] = user_info.get('title') or ''
        df.at[idx, '_department'] = user_info.get('department') or ''
        df.at[idx, '_manager_name'] = user_info.get('manager_name') or ''
        df.at[idx, '_manager_email'] = user_info.get('manager_email') or ''
        df.at[idx, '_ad_phone'] = user_info.get('phone') or ''
    
    ad.disconnect()
    
    if ad_errors:
        print("\nAD lookup errors:")
        for err in ad_errors:
            print(f"  - {err}")
        print("\nAborting due to AD lookup failures.")
        sys.exit(1)
    
    # Initialize provisioner
    provisioner = GenesysProvisioner()
    
    # Authenticate
    if not provisioner.authenticate():
        sys.exit(1)
    
    # Track in-memory reservations so multi-row batches don't reuse the same slot.
    reserved_numbered_slots = {}  # key: skill_prefix, value: set of reserved ints
    reserved_flag_slots = {}      # key: flag prefix (e.g., MAS_PA_AASM), value: set of reserved ints

    # Resolve numbered skills for divisions that use them (e.g., ASM)
    for idx, row in df.iterrows():
        if row['Skill'] == '__NUMBERED__':
            division = row['Division']
            div_config = DIVISION_CONFIG[division]
            skill_prefix = div_config.get('skill_number_prefix', 'AASM_')

            reserved_for_prefix = reserved_numbered_slots.setdefault(skill_prefix, set())
            skill_name = provisioner.find_next_numbered_skill(skill_prefix, reserved_for_prefix)
            if skill_name:
                df.at[idx, 'Skill'] = skill_name
                df.at[idx, 'SXG'] = skill_name  # Same as skill for ASM
                df.at[idx, 'Queue'] = skill_name  # Same as skill for ASM
                skill_num = int(skill_name[len(skill_prefix):])
                reserved_for_prefix.add(skill_num)
                provisioner.log(f"Assigned numbered skill {skill_name} to {row['Name']}")
            else:
                provisioner.log(f"Could not assign numbered skill for {row['Name']} - no slots available", "ERROR")
                df.at[idx, 'Skill'] = '__FAILED__'
                df.at[idx, 'SXG'] = '__FAILED__'
                df.at[idx, 'Queue'] = '__FAILED__'
    
    # Resolve flag-based skills for AASM division
    for idx, row in df.iterrows():
        if row['Skill'] == '__FLAG_BASED__':
            flag = row.get('_flag', '')
            if not flag:
                provisioner.log(f"Could not assign flag-based skill for {row['Name']} - no flag value", "ERROR")
                df.at[idx, 'Skill'] = '__FAILED__'
                df.at[idx, 'SXG'] = '__FAILED__'
                df.at[idx, 'Queue'] = '__FAILED__'
                continue
            
            flag_prefix = f"{flag}_AASM"
            reserved_for_flag = reserved_flag_slots.setdefault(flag_prefix, set())
            skill_name = provisioner.find_next_flag_based_skill(flag, reserved_for_flag)
            if skill_name:
                df.at[idx, 'Skill'] = skill_name
                df.at[idx, 'SXG'] = skill_name  # Same as skill for AASM
                df.at[idx, 'Queue'] = skill_name  # Same as skill for AASM
                skill_num = int(skill_name[len(flag_prefix):])
                reserved_for_flag.add(skill_num)
                provisioner.log(f"Assigned flag-based skill {skill_name} to {row['Name']}")
            else:
                provisioner.log(f"Could not assign flag-based skill for {row['Name']} (flag={flag}) - no slots available", "ERROR")
                df.at[idx, 'Skill'] = '__FAILED__'
                df.at[idx, 'SXG'] = '__FAILED__'
                df.at[idx, 'Queue'] = '__FAILED__'
    
    # Display what will be created
    print("\n" + "=" * 80)
    print("PROVISIONING PLAN")
    print("=" * 80)
    for idx, row in df.iterrows():
        print(f"\n{row['Name']} ({row['RACF']})")
        print(f"  Division: {row['Division']}")
        if row.get('_flag'):
            print(f"  Flag:     {row['_flag']}")
        print(f"  Email:    {row['Email']}")
        print(f"  AD Phone: {row['_ad_phone']}")
        print(f"  Phone:    {row['Phone']}")
        print(f"  Skill:    {row['Skill']}")
        if row['Group']:
            print(f"  Group:    {row['Group']}")
        else:
            print(f"  Group:    (none)")
        print(f"  SXG:      {row['SXG']}")
        print(f"  Queue:    {row['Queue']}")
    print("\n" + "=" * 80)
    
    # Process each agent
    success_count = 0
    fail_count = 0
    
    for index, row in df.iterrows():
        # Skip rows where numbered skill assignment failed
        if row['Skill'] == '__FAILED__':
            provisioner.log(f"Skipping {row['Name']} - numbered skill assignment failed", "ERROR")
            fail_count += 1
            continue
        
        try:
            if provisioner.provision_agent(row):
                success_count += 1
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
    
    # Update data tables and generate instruction files for Agents
    if provisioner.provisioned_agents:
        provisioner.log("\n" + "=" * 60)
        provisioner.log("UPDATING DATA TABLES")
        provisioner.log("=" * 60)
        
        # Get the division from the first agent (assumes all agents are same division)
        first_division = provisioner.provisioned_agents[0]['division']
        division_config = DIVISION_CONFIG.get(first_division, {})
        
        calltypes_table = division_config.get('calltypes_table')
        targets_table = division_config.get('targets_table')
        
        if calltypes_table:
            provisioner.update_calltypes_table(calltypes_table, OUTPUT_DIR)
        else:
            provisioner.log(f"No CallTypes table configured for division '{first_division}'", "WARNING")
        
        if targets_table:
            provisioner.update_targets_table(targets_table, OUTPUT_DIR)
        else:
            provisioner.log(f"No Targets table configured for division '{first_division}'", "WARNING")
        
        # Update agent info table if configured (ASM-specific)
        agent_info_table = division_config.get('agent_info_table')
        if agent_info_table:
            provisioner.update_agent_info_table(agent_info_table, OUTPUT_DIR)
        
        transfers_table = division_config.get('transfers_table')
        if transfers_table:
            provisioner.update_transfers_table(transfers_table, OUTPUT_DIR)

        # Generate CSV files with the inserted data
        provisioner.generate_calltypes_import(OUTPUT_DIR)
        provisioner.generate_targets_import(OUTPUT_DIR)
        if agent_info_table:
            provisioner.generate_agent_info_import(OUTPUT_DIR)
        
        provisioner.log("\n" + "=" * 60)
        provisioner.log("GENERATING INSTRUCTION FILES")
        provisioner.log("=" * 60)
        
        provisioner.generate_agent_instruction_files(OUTPUT_DIR, calltypes_table, targets_table)
    
    # Log elapsed time
    end_time = datetime.now()
    elapsed = end_time - start_time
    provisioner.log("\n" + "=" * 60)
    provisioner.log(f"Script completed at: {end_time.strftime('%Y-%m-%d %H:%M:%S')}")
    provisioner.log(f"Total elapsed time: {elapsed}")
    provisioner.log("=" * 60)
    
    # Save log
    provisioner.save_log()


if __name__ == "__main__":
    main()
