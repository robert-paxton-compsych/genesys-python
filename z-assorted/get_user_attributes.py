import PureCloudPlatformClientV2
import sys
import json
import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_output_dir, resolve_output_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config(echo_environment=False)
env = GENESYS_CONFIG.env

# --- Configuration ---
GENESYS_CLOUD_REGION = "us-east-1"
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

print(f"Using Genesys Cloud environment: {env.upper()}")

# Set the environment/region
PureCloudPlatformClientV2.configuration.host = API_HOST

# Authenticate
api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)

# Initialize APIs
users_api = PureCloudPlatformClientV2.UsersApi(api_client)
authorization_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)
routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)
telephony_api = PureCloudPlatformClientV2.TelephonyProvidersEdgeApi(api_client)


def get_user_by_email(email):
    """
    Find a user by email address.
    
    Returns the user object or None if not found.
    """
    try:
        # Search for user by email
        search_body = PureCloudPlatformClientV2.UserSearchRequest()
        search_body.query = [
            PureCloudPlatformClientV2.UserSearchCriteria(
                type="EXACT",
                fields=["email"],
                values=[email]
            )
        ]
        
        result = users_api.post_users_search(search_body)
        
        if result.results and len(result.results) > 0:
            return result.results[0]
        else:
            print(f"No user found with email: {email}")
            return None
            
    except Exception as e:
        print(f"Error searching for user: {e}")
        return None


def get_user_details(user_id):
    """
    Get expanded user details including station info.
    """
    try:
        # Expand to include station, which has phone info
        user = users_api.get_user(user_id, expand=["station", "authorization"])
        return user
    except Exception as e:
        print(f"Error getting user details: {e}")
        return None


def get_user_roles(user_id):
    """
    Get roles and their division assignments for a user.
    
    Returns list of role grants with division info.
    """
    roles_data = []
    try:
        # Get authorization grants (subject grants)
        grants = authorization_api.get_authorization_subject(user_id)
        
        if hasattr(grants, 'grants') and grants.grants:
            for grant in grants.grants:
                role_info = {
                    'role_id': grant.role.id if grant.role else None,
                    'role_name': grant.role.name if grant.role else None,
                    'division_id': grant.division.id if grant.division else None,
                    'division_name': grant.division.name if grant.division else None
                }
                roles_data.append(role_info)
                
    except Exception as e:
        print(f"Error getting user roles: {e}")
    
    return roles_data


def get_user_skills(user_id):
    """
    Get ACD skills assigned to the user.
    
    Returns list of skills with proficiency ratings.
    """
    skills_data = []
    try:
        skills = users_api.get_user_routingskills(user_id)
        
        if hasattr(skills, 'entities') and skills.entities:
            for skill in skills.entities:
                skill_info = {
                    'skill_id': skill.id,
                    'skill_name': skill.name,
                    'proficiency': skill.proficiency if hasattr(skill, 'proficiency') else None,
                    'state': skill.state if hasattr(skill, 'state') else None
                }
                skills_data.append(skill_info)
                
    except Exception as e:
        print(f"Error getting user skills: {e}")
    
    return skills_data


def get_user_station_info(user):
    """
    Extract station/phone information from user object.
    """
    station_info = {
        'associated_station': None,
        'effective_station': None,
        'default_station': None,
        'phone_name': None,
        'phone_id': None,
        'web_rtc_user': None
    }
    
    try:
        if hasattr(user, 'station') and user.station:
            station = user.station
            
            if hasattr(station, 'associated_station') and station.associated_station:
                station_info['associated_station'] = {
                    'id': station.associated_station.id,
                    'name': station.associated_station.name
                }
            
            if hasattr(station, 'effective_station') and station.effective_station:
                station_info['effective_station'] = {
                    'id': station.effective_station.id,
                    'name': station.effective_station.name
                }
            
            if hasattr(station, 'default_station') and station.default_station:
                station_info['default_station'] = {
                    'id': station.default_station.id,
                    'name': station.default_station.name
                }
                
    except Exception as e:
        print(f"Error getting station info: {e}")
    
    return station_info


def get_user_phone_numbers(user_id):
    """
    Get DID numbers assigned to the user.
    """
    did_info = {
        'assigned_did': None,
        'extension': None,
        'phone_base_settings': None
    }
    
    try:
        # Try to get user's phones
        phones = telephony_api.get_telephony_providers_edges_phones(
            filter_type="user_id",
            filter_value=user_id
        )
        
        if hasattr(phones, 'entities') and phones.entities:
            for phone in phones.entities:
                phone_data = {
                    'phone_id': phone.id,
                    'phone_name': phone.name,
                    'state': phone.state if hasattr(phone, 'state') else None,
                    'phone_base_settings': phone.phone_base_settings.name if hasattr(phone, 'phone_base_settings') and phone.phone_base_settings else None
                }
                
                # Get phone number lines
                if hasattr(phone, 'lines') and phone.lines:
                    for line in phone.lines:
                        if hasattr(line, 'e164_address'):
                            did_info['assigned_did'] = line.e164_address
                        if hasattr(line, 'name'):
                            did_info['extension'] = line.name
                
                did_info['phone_base_settings'] = phone_data
                break  # Use first phone found
                
    except Exception as e:
        print(f"Error getting phone numbers: {e}")
    
    return did_info


def get_user_auto_answer(user_id):
    """
    Get user's auto-answer settings.
    """
    try:
        # Check station settings for auto-answer
        user_station = users_api.get_user_station(user_id)
        
        if hasattr(user_station, 'associated_station') and user_station.associated_station:
            # Check if web socket or auto-answer is enabled
            return {
                'has_associated_station': True,
                'station_id': user_station.associated_station.id if user_station.associated_station else None,
                'station_name': user_station.associated_station.name if user_station.associated_station else None
            }
    except Exception as e:
        # Auto answer may be in a different location
        pass
    
    return {'has_associated_station': False}


def get_user_attributes(email):
    """
    Main function to collect all user attributes.
    
    Args:
        email: User's email address
        
    Returns:
        Dictionary containing all user attributes or None if user not found.
    """
    print(f"\nSearching for user: {email}")
    print("=" * 60)
    
    # Find user by email
    user = get_user_by_email(email)
    if not user:
        return None
    
    user_id = user.id
    print(f"Found user: {user.name} (ID: {user_id})")
    
    # Get expanded user details
    user_details = get_user_details(user_id)
    
    # Collect all attributes
    attributes = {
        'user_id': user_id,
        'name': user.name,
        'email': email,
        'division': {
            'id': user.division.id if user.division else None,
            'name': user.division.name if user.division else None
        },
        'roles': get_user_roles(user_id),
        'acd_skills': get_user_skills(user_id),
        'auto_answer': get_user_auto_answer(user_id),
        'station': get_user_station_info(user_details) if user_details else None,
        'phone': get_user_phone_numbers(user_id)
    }
    
    # Display results
    print(f"\n--- Division ---")
    print(f"  {attributes['division']['name']} (ID: {attributes['division']['id']})")
    
    print(f"\n--- Roles ---")
    if attributes['roles']:
        for role in attributes['roles']:
            print(f"  {role['role_name']} -> Division: {role['division_name']}")
    else:
        print("  No roles found")
    
    print(f"\n--- ACD Skills ---")
    if attributes['acd_skills']:
        for skill in attributes['acd_skills']:
            print(f"  {skill['skill_name']} (Proficiency: {skill['proficiency']}, State: {skill['state']})")
    else:
        print("  No skills found")
    
    print(f"\n--- Auto-Answer / Station ---")
    if attributes['station']:
        if attributes['station']['associated_station']:
            print(f"  Associated Station: {attributes['station']['associated_station']['name']}")
        if attributes['station']['effective_station']:
            print(f"  Effective Station: {attributes['station']['effective_station']['name']}")
        if attributes['station']['default_station']:
            print(f"  Default Station: {attributes['station']['default_station']['name']}")
    else:
        print("  No station info found")
    
    print(f"\n--- Phone / DID ---")
    if attributes['phone']['assigned_did']:
        print(f"  Assigned DID: {attributes['phone']['assigned_did']}")
    if attributes['phone']['extension']:
        print(f"  Extension: {attributes['phone']['extension']}")
    if attributes['phone']['phone_base_settings']:
        print(f"  Phone: {attributes['phone']['phone_base_settings'].get('phone_name', 'N/A')}")
    if not attributes['phone']['assigned_did'] and not attributes['phone']['extension']:
        print("  No phone/DID found")
    
    print("\n" + "=" * 60)
    
    return attributes


def save_attributes_to_json(attributes, output_file=None):
    """
    Save user attributes to a JSON file for later use.
    """
    if not attributes:
        return
    
    if not output_file:
        # Generate filename based on email
        safe_email = attributes['email'].replace('@', '_at_').replace('.', '_')
        output_file = f"user_attributes_{safe_email}.json"
    
    output_file = resolve_output_path(__file__, output_file)
    
    with open(output_file, 'w', encoding='utf-8') as f:
        json.dump(attributes, f, indent=2, default=str)
    
    print(f"\nAttributes saved to: {output_file}")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        email = sys.argv[1]
    else:
        email = input("Enter user email address: ").strip()
    
    if not email:
        print("Error: Email address is required")
        sys.exit(1)
    
    attributes = get_user_attributes(email)
    
    if attributes:
        # Optionally save to JSON for later use
        save_response = input("\nSave attributes to JSON file? (y/n): ").strip().lower()
        if save_response == 'y':
            save_attributes_to_json(attributes)
