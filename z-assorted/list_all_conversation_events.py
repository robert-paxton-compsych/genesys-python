"""
Genesys Cloud Conversation Events Lister

This script retrieves and displays ALL events associated with a specific conversation ID.
It provides a comprehensive view of everything that happened during a conversation,
including participant actions, media changes, state transitions, and system events.

Usage:
    python list_all_conversation_events.py <conversation_id> [--format json|table] [--output <filename>]

Examples:
    python list_all_conversation_events.py abc123-def456-ghi789
    python list_all_conversation_events.py abc123-def456-ghi789 --format json
    python list_all_conversation_events.py abc123-def456-ghi789 --output conversation_events.txt

Requirements:
    - PureCloudPlatformClientV2 SDK
    - Valid Genesys Cloud OAuth credentials
"""

import sys
import argparse
import json
from datetime import datetime, timezone
import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, resolve_output_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config(echo_environment=False)
env = GENESYS_CONFIG.env

# --- Configuration ---
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

print(f"Using Genesys Cloud environment: {env.upper()}")

def authenticate_genesys_cloud():
    """Authenticates with Genesys Cloud and returns an API client."""
    try:
        print("Authenticating with Genesys Cloud...")
        
        # Set the API host for the region BEFORE authentication
        PureCloudPlatformClientV2.configuration.host = API_HOST
        
        # Get authentication token
        api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        print("Authentication successful.")
        return api_client
        
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error during authentication: {e}")
        sys.exit(1)

def get_conversation_details(api_client, conversation_id):
    """Retrieves conversation details including participants and sessions."""
    try:
        conversations_api = PureCloudPlatformClientV2.ConversationsApi(api_client)
        print(f"Retrieving conversation details for: {conversation_id}")
        conversation = conversations_api.get_conversation(conversation_id)
        return conversation
        
    except ApiException as e:
        if e.status == 404:
            print(f"Conversation {conversation_id} not found.")
        else:
            print(f"Error retrieving conversation: {e}")
        return None
    except Exception as e:
        print(f"Unexpected error: {e}")
        return None

def get_analytics_conversation_details(api_client, conversation_id):
    """Retrieves detailed analytics data for the conversation."""
    try:
        analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)
        print(f"Retrieving analytics data for conversation: {conversation_id}")
        conversation_detail = analytics_api.get_analytics_conversation_details(conversation_id)
        return conversation_detail
        
    except ApiException as e:
        if e.status == 404:
            print(f"Analytics data for conversation {conversation_id} not found.")
        else:
            print(f"Error retrieving analytics data: {e}")
        return None
    except Exception as e:
        print(f"Unexpected error retrieving analytics: {e}")
        return None

def format_timestamp(timestamp_str):
    """Formats ISO timestamp for display."""
    if not timestamp_str:
        return "N/A"
    try:
        dt = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
        return dt.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3] + ' UTC'
    except:
        return str(timestamp_str)

def extract_conversation_events(conversation, analytics_data):
    """Extracts all events from conversation and analytics data."""
    events = []
    
    # Extract events from conversation data
    if conversation:
        # Conversation-level events
        events.append({
            'timestamp': conversation.start_time,
            'type': 'conversation.start',
            'category': 'Conversation',
            'description': f'Conversation started',
            'details': {
                'conversation_id': conversation.id,
                'state': getattr(conversation, 'state', 'unknown')
            }
        })
        
        if hasattr(conversation, 'end_time') and conversation.end_time:
            events.append({
                'timestamp': conversation.end_time,
                'type': 'conversation.end',
                'category': 'Conversation',
                'description': f'Conversation ended',
                'details': {
                    'conversation_id': conversation.id,
                    'state': getattr(conversation, 'state', 'unknown')
                }
            })
        
        # Participant events
        for participant in conversation.participants:
            participant_name = getattr(participant, 'name', 'Unknown')
            participant_id = getattr(participant, 'id', 'unknown')
            participant_type = getattr(participant, 'purpose', 'unknown')
            
            # Participant join event
            events.append({
                'timestamp': getattr(participant, 'start_time', conversation.start_time),
                'type': 'participant.join',
                'category': 'Participant',
                'description': f'{participant_name} ({participant_type}) joined conversation',
                'details': {
                    'participant_id': participant_id,
                    'participant_name': participant_name,
                    'participant_type': participant_type,
                    'user_id': getattr(participant, 'user_id', None)
                }
            })
            
            # Session events
            if hasattr(participant, 'sessions'):
                for session in participant.sessions:
                    media_type = getattr(session, 'media_type', 'unknown')
                    session_id = getattr(session, 'id', 'unknown')
                    
                    # Session connect
                    if hasattr(session, 'connect_time') and session.connect_time:
                        events.append({
                            'timestamp': session.connect_time,
                            'type': f'session.connect.{media_type}',
                            'category': 'Session',
                            'description': f'{participant_name} connected to {media_type} session',
                            'details': {
                                'participant_id': participant_id,
                                'participant_name': participant_name,
                                'session_id': session_id,
                                'media_type': media_type,
                                'direction': getattr(session, 'direction', None),
                                'ani': getattr(session, 'ani', None),
                                'dnis': getattr(session, 'dnis', None)
                            }
                        })
                    
                    # Session disconnect
                    if hasattr(session, 'disconnect_time') and session.disconnect_time:
                        events.append({
                            'timestamp': session.disconnect_time,
                            'type': f'session.disconnect.{media_type}',
                            'category': 'Session',
                            'description': f'{participant_name} disconnected from {media_type} session',
                            'details': {
                                'participant_id': participant_id,
                                'participant_name': participant_name,
                                'session_id': session_id,
                                'media_type': media_type,
                                'disconnect_type': getattr(session, 'disconnect_type', None)
                            }
                        })
                    
                    # Segments (detailed session events)
                    if hasattr(session, 'segments'):
                        for segment in session.segments:
                            segment_start = getattr(segment, 'segment_start', None)
                            segment_end = getattr(segment, 'segment_end', None)
                            segment_type = getattr(segment, 'segment_type', 'unknown')
                            
                            if segment_start:
                                events.append({
                                    'timestamp': segment_start,
                                    'type': f'segment.start.{segment_type}',
                                    'category': 'Segment',
                                    'description': f'{participant_name} started {segment_type} segment',
                                    'details': {
                                        'participant_id': participant_id,
                                        'participant_name': participant_name,
                                        'segment_type': segment_type,
                                        'media_type': media_type,
                                        'conference': getattr(segment, 'conference', None),
                                        'queue_id': getattr(segment, 'queue_id', None)
                                    }
                                })
                            
                            if segment_end:
                                events.append({
                                    'timestamp': segment_end,
                                    'type': f'segment.end.{segment_type}',
                                    'category': 'Segment',
                                    'description': f'{participant_name} ended {segment_type} segment',
                                    'details': {
                                        'participant_id': participant_id,
                                        'participant_name': participant_name,
                                        'segment_type': segment_type,
                                        'media_type': media_type
                                    }
                                })
    
    # Extract events from analytics data
    if analytics_data and hasattr(analytics_data, 'participants'):
        for participant in analytics_data.participants:
            participant_id = getattr(participant, 'participant_id', 'unknown')
            participant_name = getattr(participant, 'participant_name', 'Unknown')
            
            if hasattr(participant, 'sessions'):
                for session in participant.sessions:
                    media_type = getattr(session, 'media_type', 'unknown')
                    
                    if hasattr(session, 'metrics'):
                        for metric in session.metrics:
                            metric_name = getattr(metric, 'name', 'unknown')
                            emit_date = getattr(metric, 'emit_date', None)
                            
                            if emit_date:
                                events.append({
                                    'timestamp': emit_date,
                                    'type': f'metric.{metric_name}',
                                    'category': 'Metric',
                                    'description': f'{participant_name} - {metric_name} metric',
                                    'details': {
                                        'participant_id': participant_id,
                                        'participant_name': participant_name,
                                        'metric_name': metric_name,
                                        'media_type': media_type,
                                        'value': getattr(metric, 'value', None)
                                    }
                                })
    
    # Sort events by timestamp
    events.sort(key=lambda x: x['timestamp'] if x['timestamp'] else '0')
    
    return events

def display_events_table(events, conversation_id):
    """Display events in a formatted table."""
    print(f"\n{'='*120}")
    print(f"ALL EVENTS FOR CONVERSATION: {conversation_id}")
    print(f"{'='*120}")
    print(f"Total Events: {len(events)}")
    print(f"{'='*120}")
    
    # Header
    print(f"{'Time':<25} {'Category':<12} {'Type':<30} {'Description':<50}")
    print(f"{'-'*25} {'-'*12} {'-'*30} {'-'*50}")
    
    # Events
    for i, event in enumerate(events, 1):
        timestamp = format_timestamp(event['timestamp'])
        category = event['category'][:11]
        event_type = event['type'][:29]
        description = event['description'][:49]
        
        print(f"{timestamp:<25} {category:<12} {event_type:<30} {description:<50}")
        
        # Show details for important events
        if event['details']:
            important_details = []
            details = event['details']
            
            if 'participant_name' in details and details['participant_name'] != 'Unknown':
                important_details.append(f"Participant: {details['participant_name']}")
            if 'media_type' in details:
                important_details.append(f"Media: {details['media_type']}")
            if 'participant_type' in details:
                important_details.append(f"Type: {details['participant_type']}")
            if 'ani' in details and details['ani']:
                important_details.append(f"ANI: {details['ani']}")
            if 'dnis' in details and details['dnis']:
                important_details.append(f"DNIS: {details['dnis']}")
            if 'queue_id' in details and details['queue_id']:
                important_details.append(f"Queue: {details['queue_id']}")
            
            if important_details:
                detail_str = " | ".join(important_details)
                print(f"{' '*25} {' '*12} {' '*30} └─ {detail_str}")
    
    print(f"{'='*120}")

def display_events_json(events, conversation_id):
    """Display events in JSON format."""
    output = {
        'conversation_id': conversation_id,
        'total_events': len(events),
        'events': []
    }
    
    for event in events:
        formatted_event = {
            'timestamp': event['timestamp'],
            'formatted_time': format_timestamp(event['timestamp']),
            'type': event['type'],
            'category': event['category'],
            'description': event['description'],
            'details': event['details']
        }
        output['events'].append(formatted_event)
    
    print(json.dumps(output, indent=2, default=str))

def save_events_to_file(events, conversation_id, filename, format_type):
    """Save events to a file."""
    filename = resolve_output_path(__file__, filename)
    try:
        with open(filename, 'w', encoding='utf-8') as f:
            if format_type == 'json':
                output = {
                    'conversation_id': conversation_id,
                    'total_events': len(events),
                    'events': []
                }
                
                for event in events:
                    formatted_event = {
                        'timestamp': event['timestamp'],
                        'formatted_time': format_timestamp(event['timestamp']),
                        'type': event['type'],
                        'category': event['category'],
                        'description': event['description'],
                        'details': event['details']
                    }
                    output['events'].append(formatted_event)
                
                json.dump(output, f, indent=2, default=str)
            else:
                # Table format
                f.write(f"ALL EVENTS FOR CONVERSATION: {conversation_id}\n")
                f.write(f"Total Events: {len(events)}\n")
                f.write("="*120 + "\n")
                f.write(f"{'Time':<25} {'Category':<12} {'Type':<30} {'Description':<50}\n")
                f.write(f"{'-'*25} {'-'*12} {'-'*30} {'-'*50}\n")
                
                for event in events:
                    timestamp = format_timestamp(event['timestamp'])
                    category = event['category'][:11]
                    event_type = event['type'][:29]
                    description = event['description'][:49]
                    
                    f.write(f"{timestamp:<25} {category:<12} {event_type:<30} {description:<50}\n")
                    
                    if event['details']:
                        important_details = []
                        details = event['details']
                        
                        if 'participant_name' in details and details['participant_name'] != 'Unknown':
                            important_details.append(f"Participant: {details['participant_name']}")
                        if 'media_type' in details:
                            important_details.append(f"Media: {details['media_type']}")
                        if 'participant_type' in details:
                            important_details.append(f"Type: {details['participant_type']}")
                        
                        if important_details:
                            detail_str = " | ".join(important_details)
                            f.write(f"{' '*25} {' '*12} {' '*30} └─ {detail_str}\n")
                
                f.write("="*120 + "\n")
        
        print(f"Events saved to: {filename}")
        
    except Exception as e:
        print(f"Error saving to file: {e}")

def main():
    """Main function to process command line arguments and list all conversation events."""
    parser = argparse.ArgumentParser(
        description="List all events for a Genesys Cloud conversation",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python list_all_conversation_events.py abc123-def456-ghi789
  python list_all_conversation_events.py abc123-def456-ghi789 --format json
  python list_all_conversation_events.py abc123-def456-ghi789 --output events.txt
        """
    )
    
    parser.add_argument("conversation_id", help="The Genesys Cloud conversation ID")
    parser.add_argument("--format", "-f", choices=['table', 'json'], default='table',
                       help="Output format (table or json)")
    parser.add_argument("--output", "-o", help="Save output to file")
    
    if len(sys.argv) == 1:
        parser.print_help()
        sys.exit(1)
    
    args = parser.parse_args()
    
    # Authenticate
    api_client = authenticate_genesys_cloud()
    
    # Get conversation data
    conversation = get_conversation_details(api_client, args.conversation_id)
    analytics_data = get_analytics_conversation_details(api_client, args.conversation_id)
    
    if not conversation and not analytics_data:
        print("Unable to retrieve any conversation data. Please check the conversation ID.")
        sys.exit(1)
    
    # Extract all events
    events = extract_conversation_events(conversation, analytics_data)
    
    if not events:
        print("No events found for this conversation.")
        sys.exit(0)
    
    # Display or save events
    if args.output:
        save_events_to_file(events, args.conversation_id, args.output, args.format)
    else:
        if args.format == 'json':
            display_events_json(events, args.conversation_id)
        else:
            display_events_table(events, args.conversation_id)
    
    print(f"\nEvent Analysis Summary:")
    print(f"- Total events: {len(events)}")
    
    # Event category breakdown
    categories = {}
    for event in events:
        category = event['category']
        categories[category] = categories.get(category, 0) + 1
    
    for category, count in sorted(categories.items()):
        print(f"- {category} events: {count}")

if __name__ == "__main__":
    main()