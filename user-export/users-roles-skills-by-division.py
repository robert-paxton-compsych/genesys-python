import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import pandas as pd
import os
from datetime import datetime
from pathlib import Path
from ldap3 import Server, Connection, ALL, SUBTREE

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_output_dir

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

# Thread-safe progress counter
_progress_lock = threading.Lock()
_progress_count = 0
_progress_total = 0

def update_progress():
    """Update and display progress."""
    global _progress_count
    with _progress_lock:
        _progress_count += 1
        count = _progress_count
        total = _progress_total
    # Print progress every 25 users or at completion
    if count % 25 == 0 or count == total:
        print(f"\rProcessing users: {count}/{total}", end='', flush=True)
        if count == total:
            print()  # newline at end

GENESYS_CONFIG = load_genesys_config(echo_environment=False)
env = GENESYS_CONFIG.env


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
                print("[AD] Missing required AD environment variables:")
                print("     AD_SERVER, AD_BASE_DN, AD_USER, AD_PASSWORD")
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
    
    def lookup_user_by_email(self, email):
        """Look up a user in AD by their email address."""
        if not email or not self._connection:
            return None
        
        email = email.strip().lower()
        cache_key = f"email:{email}"
        
        if cache_key in self._cache:
            return self._cache[cache_key]
        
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
                    result = samaccountname.value
                    self._cache[cache_key] = result
                    return result
            
            self._cache[cache_key] = None
            return None
            
        except Exception as e:
            print(f"[AD] Error looking up email {email}: {e}")
            self._cache[cache_key] = None
            return None


# Function: given a Division, exports all users to an XLSX containing name, UID, email, AAM Roles, Roles/Scopes, and Skills
# Roles and Skills are in the correct format for bulk imports.
# * For all users, enter 'omnes' as the division name
# * To skip a specific Role (e.g. Agent_Transfer) when assembling the list, put that in the skip_role variable

# Configuration
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host
region = 'us_east_1'
division_name = 'omnes'  # 'omnes' for all users, or specify a division name
skip_role = ''  # or '' to get them all

print(f"Using Genesys Cloud environment: {env.upper()}")

# Authenticate
PureCloudPlatformClientV2.configuration.host = API_HOST
api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)

# API instances
users_api = PureCloudPlatformClientV2.UsersApi(api_client)
auth_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)

# Initialize AD lookup
ad_lookup = ADLookup()
ad_connected = ad_lookup.connect()
if not ad_connected:
    print("[AD] Warning: AD lookup disabled - RACF IDs will not be populated")

# Get all divisions and find the one you want, unless 'omnes' (all)
if division_name.lower() != 'omnes':
    divisions = auth_api.get_authorization_divisions()
    division_id = next((d.id for d in divisions.entities if d.name == division_name), None)
    if not division_id:
        raise Exception(f"Division '{division_name}' not found.")
else:
    division_id = None

# Get all users and filter by division (unless 'omnes')
print("Retrieving users...", flush=True)
page = 1
page_size = 100
filtered_users = []

while True:
    user_list = users_api.get_users(page_size=page_size, page_number=page)
    if not user_list.entities:
        break

    for user in user_list.entities:
        if division_id:
            if user.division and user.division.id == division_id:
                filtered_users.append(user)
        else:
            filtered_users.append(user)

    if len(user_list.entities) < page_size:
        break
    page += 1

print(f"Found {len(filtered_users)} users", flush=True)

def process_user(user, skip_role):
    """Process a single user and return their data dict (thread-safe)."""
    try:
        # Create thread-local API instances
        thread_users_api = PureCloudPlatformClientV2.UsersApi(api_client)
        thread_auth_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)
        
        subject = thread_auth_api.get_authorization_subject(user.id)
        role_divisions = {}
        for grant in getattr(subject, 'grants', []):
            role_name = getattr(grant.role, 'name', '') if grant.role else ''
            div_name = getattr(grant.division, 'name', '') if grant.division else ''
            div_name = div_name or 'All Divisions'
            if role_name:
                role_divisions.setdefault(role_name, []).append(div_name)

        # Omit roles matching skip_role if set
        filtered_role_divisions = {role: divs for role, divs in role_divisions.items() if not (skip_role and role == skip_role)}
        roles_info = [f"{role}: [{'; '.join(divisions)}]" for role, divisions in filtered_role_divisions.items()]
        role_names = set(filtered_role_divisions.keys())

        # Determine AAM Role by priority
        aam_role = 'Martian'
        if 'admin' in role_names:
            aam_role = 'Administrator'
        elif 'WFM' in role_names:
            aam_role = 'Workforce Planner'
        elif 'QM' in role_names:
            aam_role = 'Quality'
        elif (('Reviewer' in role_names or 'Reviewer With Downloading' in role_names) and 'Agent' not in role_names):
            aam_role = 'Reviewer'
        elif (('Leader' in role_names or 'Leader - LIMITED' or 'Leader - No Listening' in role_names) and 'Agent' not in role_names):
            aam_role = 'Leader'
        elif 'Agent' in role_names and 'Reviewer' in role_names:
            aam_role = 'Agent + Reviewer'
        elif 'Agent' in role_names:
            aam_role = 'Agent'

        # Get division name for potential AAM role modification
        division_val = user.division.name if hasattr(user, 'division') and user.division else ''
        
        # Prepend "Foundever " to AAM role for specific divisions
        foundever_divisions = ['Foundever Dental', 'Foundever Group DI', 'Foundever Retail']
        if division_val in foundever_divisions:
            aam_role = f'Foundever {aam_role}'

        # Get primary phone number
        phone_number = ''
        if hasattr(user, 'primary_contact_info') and user.primary_contact_info:
            for contact in user.primary_contact_info:
                if (
                    hasattr(contact, 'media_type') and contact.media_type and contact.media_type.upper() == 'PHONE' and
                    hasattr(contact, 'type') and contact.type and contact.type.upper() == 'PRIMARY'
                ):
                    phone_number = contact.address if hasattr(contact, 'address') else ''
                    break

        user_email = getattr(user, 'email', '')

        # Get agent's skills and levels
        try:
            skills_response = thread_users_api.get_user_routingskills(user.id)
            if hasattr(skills_response, 'entities') and skills_response.entities:
                skills_str = ','.join(f"{getattr(skill, 'name', '')}:{int(getattr(skill, 'proficiency', 0))}" for skill in skills_response.entities)
            else:
                skills_str = ''
        except Exception:
            skills_str = ''

        update_progress()
        
        return {
            'User Name': user.name,
            'User ID': user.id,
            'Email': user_email,
            'Division': division_val,
            'RACF ID': '',  # Will be filled in later via AD lookup
            'AAM Role': aam_role,
            'Roles (Division)': ",".join(roles_info),
            'Skills': skills_str
        }
    except ApiException as e:
        update_progress()
        return None


# For each user, get roles and their divisions using /api/v2/authorization/subjects/{subjectId}
_progress_total = len(filtered_users)
print(f"Processing {_progress_total} users (4 threads)...", flush=True)

user_data = []
WORKER_THREADS = 4  # Reduced to avoid rate limiting

with ThreadPoolExecutor(max_workers=WORKER_THREADS) as executor:
    futures = {executor.submit(process_user, user, skip_role): user for user in filtered_users}
    for future in as_completed(futures):
        try:
            result = future.result(timeout=30)  # 30 second timeout per user
            if result:
                user_data.append(result)
        except Exception as e:
            user = futures[future]
            print(f"\nError processing {user.name}: {e}", flush=True)

print(f"\nCollected data for {len(user_data)} users", flush=True)

# AD lookups (serial - LDAP connection is not thread-safe)
if ad_connected:
    print("Looking up RACF IDs from Active Directory...", flush=True)
    for i, record in enumerate(user_data):
        email = record.get('Email', '')
        if email:
            racf_id = ad_lookup.lookup_user_by_email(email) or ''
            record['RACF ID'] = racf_id.upper() if racf_id else 'SERVICE / DIAGNOSTIC'
        else:
            record['RACF ID'] = 'SERVICE / DIAGNOSTIC'
        if (i + 1) % 100 == 0:
            print(f"\rAD lookups: {i + 1}/{len(user_data)}", end='', flush=True)
    print(f"\rAD lookups: {len(user_data)}/{len(user_data)}", flush=True)
else:
    # No AD connection - mark all as SERVICE / DIAGNOSTIC
    for record in user_data:
        record['RACF ID'] = 'SERVICE / DIAGNOSTIC'

#Excel export

df = pd.DataFrame(user_data)
df = df[['User Name', 'User ID', 'Email', 'Division', 'RACF ID', 'AAM Role', 'Roles (Division)', 'Skills']]
output_dir = str(get_output_dir(__file__))
os.makedirs(output_dir, exist_ok=True)
env_indicator = str(os.environ.get('GENESYS_ENV', env)).strip().lower() or 'unknown'
timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
excel_file = os.path.join(output_dir, f'genesys_users_roles_skills_divisions_{env_indicator}_{timestamp}.xlsx')
df.to_excel(excel_file, index=False)

# Post-process with openpyxl for freeze, filter, Auto-fit column width, and left-justify headers
import openpyxl
from openpyxl.styles import Alignment
wb = openpyxl.load_workbook(excel_file)
ws = wb.active
ws.auto_filter.ref = ws.dimensions
ws.freeze_panes = ws['A2']
for cell in ws[1]:
    cell.alignment = Alignment(horizontal='left')
# Auto-fit each column's width
for col in ws.columns:
    max_length = 0
    col_letter = col[0].column_letter
    for cell in col:
        try:
            cell_length = len(str(cell.value)) if cell.value is not None else 0
            if cell_length > max_length:
                max_length = cell_length
        except:
            pass
    ws.column_dimensions[col_letter].width = max_length + 2
wb.save(excel_file)

# Clean up AD connection
if ad_connected:
    ad_lookup.disconnect()

print(f"Exported {len(user_data)} users to {excel_file}")
