import sys
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_default_input_file, get_output_dir

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config()
env = GENESYS_CONFIG.env

# --- INSTRUCTIONS ---
# syntax: python check_user_screen_recordings.py <days> <user_email (optional)>
# <days> will be the number of past days to check for recordings, starting from the moment the script runs.
# <user_email> is optional; if not provided, the script goes to batch mode and iterates through every line in screen-recording-check.txt
# 
# In batch mode, a summary file will be generated with results for each user.

def write_summary_xlsx(results, summary_filename):
    """Write batch summary to XLSX with frozen header, filters, and auto-sized columns."""
    try:
        from openpyxl import Workbook
        from openpyxl.utils import get_column_letter
    except ImportError:
        print("Error: openpyxl is required for XLSX output. Install with: pip install openpyxl")
        raise

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Summary"

    headers = ["User Email", "# Interactions", "# Screen Recordings", "% Screen Recorded"]
    worksheet.append(headers)

    for result in results:
        email = result.get("email", "unknown")
        status = result.get("status", "ERROR")

        if status == "USER_NOT_FOUND" or status == "ERROR":
            worksheet.append([email, "n/a", "n/a", "n/a"])
        elif status == "NO_INTERACTIONS":
            worksheet.append([email, 0, 0, "n/a"])
        elif status == "NO_SCREEN":
            total = result.get("total_interactions", 0)
            worksheet.append([email, total, 0, "BROKEN"])
        elif status == "HAS_SCREEN":
            total = result.get("total_interactions", 0)
            has_screen = result.get("has_screen", 0)
            percentage = (has_screen / total * 100) if total > 0 else 0
            worksheet.append([email, total, has_screen, f"{percentage:.1f}%"])
        else:
            worksheet.append([email, "n/a", "n/a", "n/a"])

    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions

    for col_idx, column_cells in enumerate(worksheet.columns, start=1):
        max_length = 0
        for cell in column_cells:
            value = "" if cell.value is None else str(cell.value)
            if len(value) > max_length:
                max_length = len(value)

        adjusted_width = max_length + 2
        worksheet.column_dimensions[get_column_letter(col_idx)].width = adjusted_width

    workbook.save(summary_filename)

# --- Configuration ---
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

def get_api_client():
    """Authenticate and return the API client by explicitly setting both hosts."""
    print("Authenticating with Genesys Cloud...")
    
    # Set API host
    PureCloudPlatformClientV2.configuration.host = API_HOST
    
    # Create an API client and get the credentials token
    api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
    
    print("Authentication successful.")
    return api_client

def read_user_emails_from_file(filepath):
    """Read user emails from a text file, one email per line."""
    try:
        with open(filepath, 'r') as f:
            # Strip whitespace and filter out empty lines
            emails = [line.strip() for line in f if line.strip()]
        print(f"Loaded {len(emails)} user emails from {filepath}")
        return emails
    except FileNotFoundError:
        print(f"Error: File {filepath} not found.")
        return []
    except Exception as e:
        print(f"Error reading file {filepath}: {e}")
        return []

def get_user_id_by_email_silent(users_api, email):
    """Get user ID by email address (silent version for batch processing)."""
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
        
        user_search = users_api.post_users_search(search_criteria)
        if user_search.results and len(user_search.results) > 0:
            return user_search.results[0].id
        return None
    except ApiException:
        return None

def get_user_interactions_past_days_silent(analytics_api, user_id, days):
    """Get ALL interactions for a user in the past specified days."""
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(days=days)
    
    start_time_str = start_time.strftime('%Y-%m-%dT%H:%M:%S.000Z')
    end_time_str = end_time.strftime('%Y-%m-%dT%H:%M:%S.000Z')
    
    all_conversations = []
    page_number = 1
    page_size = 100  # Max allowed by API
    
    try:
        while True:
            query = {
                "interval": f"{start_time_str}/{end_time_str}",
                "order": "desc",
                "orderBy": "conversationStart",
                "segmentFilters": [
                    {
                        "type": "and",
                        "predicates": [
                            {
                                "type": "dimension",
                                "dimension": "userId",
                                "operator": "matches",
                                "value": user_id
                            }
                        ]
                    }
                ],
                "paging": {
                    "pageSize": page_size,
                    "pageNumber": page_number
                }
            }
            
            result = analytics_api.post_analytics_conversations_details_query(query)
            
            if result.conversations:
                all_conversations.extend(result.conversations)
                
                # Check if we've retrieved all pages
                if len(result.conversations) < page_size:
                    break
                page_number += 1
            else:
                break
        
        return all_conversations
        
    except ApiException:
        return []

def check_conversation_for_screen_recording(recording_api, conversation_id, target_user_id=None, verbose=False):
    """Check if a conversation has screen recordings for the specified user."""
    try:
        # Get recording metadata for the conversation (more reliable than get_conversation_recordings)
        recordings_data = recording_api.get_conversation_recordingmetadata(conversation_id)
        
        if not recordings_data:
            if verbose:
                print(f"    {conversation_id}: No recordings returned by API")
            return False
        
        if verbose:
            print(f"    {conversation_id}: Found {len(recordings_data)} recording(s)")
            for rec in recordings_data:
                # For screen recordings, media_subject contains the user ID
                media_subject = getattr(rec, 'media_subject', None)
                print(f"      - media='{rec.media}', id={rec.id}, media_subject={media_subject}")
            
        # Check if any recording is a screen recording for the target user (case-insensitive)
        for recording in recordings_data:
            if recording.media and recording.media.lower() == 'screen':
                # If target_user_id specified, only count if recording belongs to that user
                # For screen recordings, media_subject contains the user ID
                if target_user_id:
                    media_subject = getattr(recording, 'media_subject', None)
                    if media_subject and media_subject == target_user_id:
                        return True
                else:
                    return True
        return False
        
    except ApiException as e:
        # If we get a 404 or permission error, assume no recordings
        if e.status == 404:
            if verbose:
                print(f"    {conversation_id}: 404 - No recordings found")
            return False
        print(f"Error checking recordings for {conversation_id}: {e}")
        return False

def main():
    """Main function to check user's screen recordings in past specified days."""
    if len(sys.argv) < 2 or len(sys.argv) > 4:
        print(f"Usage:")
        print(f"  Single mode: python {sys.argv[0]} <days> <user_email>")
        print(f"  Batch mode:  python {sys.argv[0]} <days> -batch [file_path]")
        print(f"Example: python {sys.argv[0]} 1 john.doe@company.com")
        print(f"Example: python {sys.argv[0]} 7 -batch")
        sys.exit(1)
    
    try:
        days = int(sys.argv[1])
        if days <= 0:
            print("Error: Days must be a positive integer.")
            sys.exit(1)
    except ValueError:
        print("Error: Days must be a valid integer.")
        sys.exit(1)
    
    args = sys.argv[2:]

    # Check if we're in batch mode or single mode
    if not args:
        # Backward-compatible batch mode when only <days> is supplied
        batch_file = get_default_input_file(__file__, "txt")
        user_emails = read_user_emails_from_file(batch_file)
        if not user_emails:
            print(f"No user emails found in {batch_file} or file doesn't exist.")
            sys.exit(1)
        batch_mode = True
        print(f"Batch mode: Processing {len(user_emails)} users from {batch_file}")
    elif args[0] in ("-batch", "--batch"):
        batch_file = get_default_input_file(__file__, "txt")
        if len(args) == 2:
            batch_file = args[1]
        elif len(args) > 2:
            print("Error: Too many arguments for batch mode.")
            sys.exit(1)

        user_emails = read_user_emails_from_file(batch_file)
        if not user_emails:
            print(f"No user emails found in {batch_file} or file doesn't exist.")
            sys.exit(1)
        batch_mode = True
        print(f"Batch mode: Processing {len(user_emails)} users from {batch_file}")
    elif len(args) == 1:
        user_emails = [args[0]]
        batch_mode = False
    else:
        print("Error: Invalid arguments.")
        sys.exit(1)

    # Process all users
    print("\n" + "=" * 80)
    print("Starting processing...")
    print("=" * 80)
    
    # Authenticate once for all users
    api_client = get_api_client()
    
    results = []
    
    # Process users sequentially (each user's conversations are checked in parallel internally)
    for i, user_email in enumerate(user_emails, 1):
        print(f"\n[{i}/{len(user_emails)}] Processing: {user_email}")
        try:
            result = process_single_user(user_email, days, api_client, verbose=not batch_mode)
            results.append(result)
        except Exception as e:
            print(f"[{i}/{len(user_emails)}] Failed: {user_email} - {e}")
            results.append({"email": user_email, "status": "ERROR", "has_screen": 0, "total_interactions": 0, "error": str(e)})
    
    # Final batch summary if in batch mode
    if batch_mode:
        # Define the output directory
        output_dir = str(get_output_dir(__file__))
        os.makedirs(output_dir, exist_ok=True)
        
        # Create summary filename with current datetime
        summary_datetime = datetime.now().strftime('%Y%m%d_%H%M%S')
        summary_filename = os.path.join(output_dir, f"SUMMARY-{summary_datetime}.xlsx")
        write_summary_xlsx(results, summary_filename)

        print(f"\nBatch processing complete! Summary saved to: {summary_filename}")

def process_single_user(user_email, days, api_client, verbose=False):
    """Process a single user and return results."""
    # Initialize counters
    has_screen_recording_count = 0
    no_screen_recording_count = 0
    
    print(f"Checking screen recordings for user: {user_email} (past {days} day{'s' if days != 1 else ''})")
    
    try:
        # Get API clients from the already authenticated client
        users_api = PureCloudPlatformClientV2.UsersApi(api_client)
        analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)
        recording_api = PureCloudPlatformClientV2.RecordingApi(api_client)
        
        # Get user ID from email
        user_id = get_user_id_by_email_silent(users_api, user_email)
        if not user_id:
            print(f"  User not found: {user_email}")
            return {"email": user_email, "status": "USER_NOT_FOUND", "has_screen": 0, "total_interactions": 0}
        
        # Get user's interactions in past specified days
        conversations = get_user_interactions_past_days_silent(analytics_api, user_id, days)
        
        total_interactions = len(conversations) if conversations else 0
        
        if not conversations:
            print(f"  No interactions found for {user_email}")
            return {"email": user_email, "status": "NO_INTERACTIONS", "has_screen": 0, "total_interactions": 0}
        
        if verbose:
            print(f"  Found {total_interactions} interactions, checking each for screen recordings...")
        
        # Check all conversations for screen recordings in parallel
        conversation_ids = [conv.conversation_id for conv in conversations]
        
        with ThreadPoolExecutor(max_workers=5) as executor:
            future_to_conv = {
                executor.submit(check_conversation_for_screen_recording, recording_api, conv_id, user_id, verbose): conv_id
                for conv_id in conversation_ids
            }
            
            for future in as_completed(future_to_conv):
                try:
                    has_screen = future.result()
                    if has_screen:
                        has_screen_recording_count += 1
                    else:
                        no_screen_recording_count += 1
                except Exception:
                    no_screen_recording_count += 1
        
        if has_screen_recording_count == 0:
            print(f"  Interactions found but no screen recordings for {user_email}")
            return {"email": user_email, "status": "NO_SCREEN", "has_screen": 0, "total_interactions": total_interactions}
        
        print(f"  {total_interactions} interactions, {has_screen_recording_count} with screen recordings for {user_email}")
        return {"email": user_email, "status": "HAS_SCREEN", "has_screen": has_screen_recording_count, "total_interactions": total_interactions}
        
    except Exception as e:
        print(f"  Error processing {user_email}: {e}")
        return {"email": user_email, "status": "ERROR", "has_screen": 0, "total_interactions": 0, "error": str(e)}

if __name__ == '__main__':
    main()