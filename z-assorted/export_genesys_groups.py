#!/usr/bin/env python3
"""
Genesys Cloud Groups Export Script

This script exports all Genesys Cloud groups (excluding Skill Expression Groups) to Excel
with detailed information including division, owners, users, and configuration details.

Requirements:
    - PureCloudPlatformClientV2 SDK
    - pandas
    - openpyxl
    - Valid Genesys Cloud OAuth credentials
"""

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import pandas as pd
from datetime import datetime
from openpyxl.styles import Font
import sys
import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_output_dir

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config(echo_environment=False)
env = GENESYS_CONFIG.env

# --- Configuration ---
GENESYS_CLOUD_REGION = "us-east-1"
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host
OUTPUT_DIR = get_output_dir(__file__)
OUTPUT_FILE = OUTPUT_DIR / f"genesys_groups_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"

print(f"Using Genesys Cloud environment: {env.upper()}")

def authenticate_genesys_cloud():
    """Authenticates with Genesys Cloud and returns API client."""
    try:
        print("Authenticating with Genesys Cloud...")
        PureCloudPlatformClientV2.configuration.host = API_HOST
        api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        print("Authentication successful.")
        return api_client
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error during authentication: {e}")
        sys.exit(1)

def get_all_groups(api_client):
    """Retrieves all groups from Genesys Cloud."""
    try:
        groups_api = PureCloudPlatformClientV2.GroupsApi(api_client)
        all_groups = []
        page = 1
        page_size = 100
        
        print("Retrieving groups...")
        
        while True:
            try:
                # Get groups (expand not supported in this method)
                groups_response = groups_api.get_groups(
                    page_size=page_size, 
                    page_number=page
                )
                
                groups = groups_response.entities
                if not groups:
                    break
                    
                all_groups.extend(groups)
                print(f"Retrieved {len(all_groups)} groups so far...")
                
                if len(groups) < page_size:
                    break
                    
                page += 1
                
            except ApiException as e:
                print(f"Error retrieving groups page {page}: {e}")
                break
                
        print(f"Total groups retrieved: {len(all_groups)}")
        return all_groups
        
    except Exception as e:
        print(f"Error retrieving groups: {e}")
        return []

def get_group_details(groups_api, group_id):
    """Get detailed information for a specific group including owners and members."""
    try:
        # Get group details
        group_details = groups_api.get_group(group_id)
        
        # Get group members
        try:
            members_response = groups_api.get_group_members(group_id)
            group_details.members = members_response.entities if hasattr(members_response, 'entities') else []
        except:
            group_details.members = []
            
        return group_details
        
    except Exception as e:
        print(f"Error getting details for group {group_id}: {e}")
        return None

def get_divisions(api_client):
    """Retrieves all divisions to map division IDs to names."""
    try:
        authorization_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)
        divisions_response = authorization_api.get_authorization_divisions(page_size=500)
        
        division_map = {}
        for division in divisions_response.entities:
            division_map[division.id] = division.name
            
        return division_map
        
    except Exception as e:
        print(f"Error retrieving divisions: {e}")
        return {}

def format_user_list(users, users_api=None):
    """Formats a list of users into a readable string."""
    if not users or users is None:
        return ""
    
    user_names = []
    try:
        for user in users:
            if user is None:
                continue
            
            # Try different ways to get user name
            user_name = None
            
            # Check for name field
            if hasattr(user, 'name') and user.name:
                user_name = user.name
            # Check for username field  
            elif hasattr(user, 'username') and user.username:
                user_name = user.username
            # Check for email field
            elif hasattr(user, 'email') and user.email:
                user_name = user.email
            # If we only have ID, try to get full user details
            elif hasattr(user, 'id') and user.id and users_api:
                try:
                    full_user = users_api.get_user(user.id)
                    if hasattr(full_user, 'name') and full_user.name:
                        user_name = full_user.name
                    elif hasattr(full_user, 'email') and full_user.email:
                        user_name = full_user.email
                    else:
                        user_name = f"User {user.id}"
                except:
                    user_name = f"User {user.id}"
            # Check for id field as fallback
            elif hasattr(user, 'id') and user.id:
                user_name = f"User {user.id}"
            else:
                user_name = "Unknown User"
            
            user_names.append(user_name)
            
    except Exception as e:
        print(f"Error formatting user list: {e}")
        return "Error retrieving users"
    
    return "; ".join(user_names)

def get_group_roles_formatted(authorization_api, group_id):
    """Returns a semicolon-delimited list of human-readable role names for a group."""
    if not group_id:
        return ""

    try:
        subject = authorization_api.get_authorization_subject(group_id)
        role_names = []

        for grant in getattr(subject, 'grants', []) or []:
            role = getattr(grant, 'role', None)
            role_name = getattr(role, 'name', None) if role else None

            if role_name:
                role_names.append(role_name)

        if not role_names:
            return ""

        unique_names = sorted(set(role_names), key=str.casefold)
        return "; ".join(unique_names)

    except ApiException as e:
        print(f"Error retrieving roles for group {group_id}: {e}")
        return ""
    except Exception as e:
        print(f"Unexpected error retrieving roles for group {group_id}: {e}")
        return ""

def export_groups_to_excel(groups, division_map, api_client):
    """Exports group data to Excel file."""
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        group_data = []
        groups_api = PureCloudPlatformClientV2.GroupsApi(api_client)
        users_api = PureCloudPlatformClientV2.UsersApi(api_client)
        authorization_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)
        
        print("Processing group data...")
        
        for i, group in enumerate(groups, 1):
            try:
                # Skip None groups
                if group is None:
                    continue
                    
                # Skip Skill Expression Groups
                if hasattr(group, 'type') and group.type == 'SKILLEXPRESSION':
                    continue
                    
                # Get basic group info
                group_id = getattr(group, 'id', '')
                group_name = getattr(group, 'name', '')
                description = getattr(group, 'description', '')
                
                # Get division name
                division_id = None
                if hasattr(group, 'division') and group.division:
                    if hasattr(group.division, 'id'):
                        division_id = group.division.id
                    elif isinstance(group.division, dict):
                        division_id = group.division.get('id', '')
                
                division_name = division_map.get(division_id, 'Unknown Division') if division_id else 'Home'
                
                # Get detailed group information first (this has all the settings we need)
                print(f"Processing group {i}/{len(groups)}: {group_name}")
                detailed_group = get_group_details(groups_api, group_id)
                

                
                # Use detailed group for all settings if available, fallback to basic group
                working_group = detailed_group if detailed_group else group
                
                # Get group settings from detailed info
                calls_enabled = "No"
                phone_extension = ""
                voicemail_enabled = "No"
                
                # Check for addresses in working group
                if hasattr(working_group, 'addresses') and working_group.addresses:
                    for address in working_group.addresses:
                        if address:
                            # Check for phone-related address types (PHONE, GROUPRING, etc.)
                            if hasattr(address, 'type') and address.type in ['PHONE', 'GROUPRING']:
                                calls_enabled = "Yes"
                                if hasattr(address, 'extension') and address.extension:
                                    phone_extension = str(address.extension)
                                # Check for voicemail on this address
                                if hasattr(address, 'voicemail_enabled') and address.voicemail_enabled:
                                    voicemail_enabled = "Yes"
                                # Also check media_type for phone
                                elif hasattr(address, 'media_type') and address.media_type == 'PHONE':
                                    # Assume voicemail is enabled for phone addresses unless explicitly disabled
                                    voicemail_enabled = "Yes"
                                break  # Found phone address, no need to check others
                
                # Also check top-level voicemail setting
                if hasattr(working_group, 'voicemail_enabled') and working_group.voicemail_enabled:
                    voicemail_enabled = "Yes"
                
                # Get owners from detailed group
                owners_list = ""
                if detailed_group and hasattr(detailed_group, 'owners') and detailed_group.owners:
                    owners_list = format_user_list(detailed_group.owners, users_api)

                # Get group roles (human-readable names)
                roles_list = get_group_roles_formatted(authorization_api, group_id)
                
                # Get members/users from detailed group
                members_list = ""
                if detailed_group and hasattr(detailed_group, 'members') and detailed_group.members:
                    members_list = format_user_list(detailed_group.members, users_api)
                elif hasattr(working_group, 'member_count') and working_group.member_count and working_group.member_count > 0:
                    members_list = f"{working_group.member_count} members"
                
                group_data.append({
                    'Name': group_name,
                    'Calls Enabled': calls_enabled,
                    'Phone Extension': phone_extension,
                    'Voicemail Enabled': voicemail_enabled,
                    'Roles': roles_list,
                    'Owners': owners_list,
                    'Users': members_list,
                    'Group ID': group_id
                })
                
            except Exception as e:
                print(f"Error processing group {i}: {e}")
                # Add basic info even if detailed processing fails
                group_data.append({
                    'Division': 'Error',
                    'Name': getattr(group, 'name', f'Group {i}') if group else f'Group {i}',
                    'Description': 'Error retrieving details',
                    'Calls Enabled': 'Unknown',
                    'Phone Extension': '',
                    'Voicemail Enabled': 'Unknown',
                    'Roles': 'Error retrieving',
                    'Owners': 'Error retrieving',
                    'Users': 'Error retrieving',
                    'Group ID': getattr(group, 'id', '') if group else ''
                })
        
        # Create DataFrame and export to Excel
        df = pd.DataFrame(group_data)
        
        # Sort by Name
        df = df.sort_values(['Name'])
        
        print(f"Exporting {len(df)} groups to Excel...")
        
        # Create Excel file with formatting
        with pd.ExcelWriter(OUTPUT_FILE, engine='openpyxl') as writer:
            df.to_excel(writer, sheet_name='Genesys Groups', index=False)
            
            # Get the workbook and worksheet
            workbook = writer.book
            worksheet = writer.sheets['Genesys Groups']

            # Freeze the header row.
            worksheet.freeze_panes = 'A2'

            # Set header row text to bold.
            for cell in worksheet[1]:
                cell.font = Font(bold=True)

            # Enable filters on all columns.
            worksheet.auto_filter.ref = worksheet.dimensions
            
            # Auto-adjust column widths
            for column in worksheet.columns:
                max_length = 0
                column_letter = column[0].column_letter
                
                for cell in column:
                    try:
                        if len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except:
                        pass
                
                adjusted_width = max_length + 2
                worksheet.column_dimensions[column_letter].width = adjusted_width
        
        print(f"Export completed successfully: {OUTPUT_FILE}")
        print(f"Total groups exported: {len(df)}")
        
        # Print summary statistics
        calls_enabled_count = len(df[df['Calls Enabled'] == 'Yes'])
        voicemail_enabled_count = len(df[df['Voicemail Enabled'] == 'Yes'])
        groups_with_owners = len(df[df['Owners'] != ''])
        
        print(f"\nSummary Statistics:")
        print(f"  Groups with calls enabled: {calls_enabled_count}")
        print(f"  Groups with voicemail enabled: {voicemail_enabled_count}")
        print(f"  Groups with owners: {groups_with_owners}")
        
    except Exception as e:
        print(f"Error exporting to Excel: {e}")

def main():
    """Main function to orchestrate the group export process."""
    print("Genesys Cloud Groups Export Tool")
    print("=" * 40)
    
    # Authenticate
    api_client = authenticate_genesys_cloud()
    
    # Get divisions for mapping
    print("Retrieving divisions...")
    division_map = get_divisions(api_client)
    
    # Get all groups
    groups = get_all_groups(api_client)
    
    if not groups:
        print("No groups found or unable to retrieve groups.")
        sys.exit(1)
    
    # Export to Excel
    export_groups_to_excel(groups, division_map, api_client)
    
    print("\nExport completed successfully!")

if __name__ == "__main__":
    main()