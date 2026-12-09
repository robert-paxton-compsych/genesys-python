#!/usr/bin/env python3
"""
Genesys Cloud Conversation Trigger Events Viewer

This script retrieves conversation events for a specific conversation ID and
shows events that correspond to trigger activity. It can help troubleshoot
whether triggers are firing as expected.

Usage:
    python get_conversation_trigger_events.py <conversation_id> [--topic <topic_name>]

Examples:
    python get_conversation_trigger_events.py abc123-def456-ghi789
    python get_conversation_trigger_events.py abc123-def456-ghi789 --topic "v2.detail.events.conversation.{id}.agent.start"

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

from path_bootstrap import ensure_repo_root_on_path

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
    """Retrieves conversation details including participants and events."""
    try:
        # Create conversations API instance
        conversations_api = PureCloudPlatformClientV2.ConversationsApi(api_client)
        
        # Get conversation details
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
    """Retrieves detailed analytics data for the conversation including events."""
    try:
        # Create analytics API instance
        analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)
        
        print(f"Retrieving analytics data for conversation: {conversation_id}")
        
        # Get conversation details from analytics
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
    try:
        dt = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00'))
        return dt.strftime('%Y-%m-%d %H:%M:%S UTC')
    except:
        return timestamp_str

def analyze_conversation_for_triggers(conversation, analytics_data, target_topic=None):
    """Analyzes conversation data for trigger-related events."""
    print("\n" + "="*80)
    print("CONVERSATION TRIGGER EVENT ANALYSIS")
    print("="*80)
    
    if not conversation:
        print("No conversation data available.")
        return
    
    # Display basic conversation info
    print(f"\nConversation ID: {conversation.id}")
    print(f"Start Time: {format_timestamp(conversation.start_time)}")
    if hasattr(conversation, 'end_time') and conversation.end_time:
        print(f"End Time: {format_timestamp(conversation.end_time)}")
    
    # Analyze participants
    print(f"\nParticipants ({len(conversation.participants)}):")
    agent_joins = []
    user_joins = []
    
    for participant in conversation.participants:
        participant_type = getattr(participant, 'purpose', 'unknown')
        participant_name = getattr(participant, 'name', 'Unknown')
        participant_id = getattr(participant, 'id', 'unknown')
        
        print(f"  - {participant_name} (ID: {participant_id}, Type: {participant_type})")
        
        # Check for sessions (when participant joined/left)
        if hasattr(participant, 'sessions'):
            for session in participant.sessions:
                if hasattr(session, 'media_type'):
                    media_type = session.media_type
                    if hasattr(session, 'connect_time') and session.connect_time:
                        connect_time = format_timestamp(session.connect_time)
                        print(f"    Connected ({media_type}): {connect_time}")
                        
                        # Track potential trigger events
                        if participant_type == 'agent':
                            agent_joins.append({
                                'name': participant_name,
                                'id': participant_id,
                                'time': connect_time,
                                'media': media_type,
                                'raw_time': session.connect_time
                            })
                        else:
                            user_joins.append({
                                'name': participant_name,
                                'id': participant_id,
                                'time': connect_time,
                                'media': media_type,
                                'raw_time': session.connect_time
                            })
    
    # Analyze potential trigger events
    print(f"\n" + "-"*60)
    print("POTENTIAL TRIGGER EVENTS")
    print("-"*60)
    
    if target_topic:
        print(f"Looking for events matching topic pattern: {target_topic}")
        
        if "agent.start" in target_topic.lower():
            print(f"\nAgent Join Events (would match 'agent.start' topic):")
            if agent_joins:
                for event in agent_joins:
                    expected_topic = f"v2.detail.events.conversation.{conversation.id}.agent.start"
                    print(f"  ✓ {event['time']} - {event['name']} joined ({event['media']})")
                    print(f"    Expected topic: {expected_topic}")
            else:
                print("  ⚠ No agent join events found")
        
        elif "user.start" in target_topic.lower():
            print(f"\nUser Join Events (would match 'user.start' topic):")
            all_joins = agent_joins + user_joins
            if all_joins:
                for event in all_joins:
                    expected_topic = f"v2.detail.events.conversation.{conversation.id}.user.start"
                    print(f"  ✓ {event['time']} - {event['name']} joined ({event['media']})")
                    print(f"    Expected topic: {expected_topic}")
            else:
                print("  ⚠ No user join events found")
    else:
        # Show all potential events
        if agent_joins:
            print(f"\nAgent Join Events (agent.start topic):")
            for event in agent_joins:
                expected_topic = f"v2.detail.events.conversation.{conversation.id}.agent.start"
                print(f"  ✓ {event['time']} - {event['name']} joined ({event['media']})")
                print(f"    Topic: {expected_topic}")
        
        if user_joins:
            print(f"\nAll User Join Events (user.start topic):")
            all_joins = agent_joins + user_joins
            for event in all_joins:
                expected_topic = f"v2.detail.events.conversation.{conversation.id}.user.start"
                print(f"  ✓ {event['time']} - {event['name']} joined ({event['media']})")
                print(f"    Topic: {expected_topic}")
    
    # Analytics data analysis
    if analytics_data:
        print(f"\n" + "-"*60)
        print("ANALYTICS DATA")
        print("-"*60)
        
        if hasattr(analytics_data, 'participants'):
            print(f"Analytics shows {len(analytics_data.participants)} participant records")
            
            for participant in analytics_data.participants:
                if hasattr(participant, 'sessions'):
                    for session in participant.sessions:
                        if hasattr(session, 'segments'):
                            for segment in session.segments:
                                if hasattr(segment, 'segment_start'):
                                    start_time = format_timestamp(segment.segment_start)
                                    segment_type = getattr(segment, 'segment_type', 'unknown')
                                    print(f"  Segment: {segment_type} at {start_time}")
    
    # Summary and recommendations
    print(f"\n" + "-"*60)
    print("TRIGGER TROUBLESHOOTING SUMMARY")
    print("-"*60)
    
    total_events = len(agent_joins) + len(user_joins)
    if total_events > 0:
        print(f"✓ Found {total_events} potential trigger events in this conversation")
        print(f"✓ If your trigger is not firing, check:")
        print("  - Trigger is enabled")
        print("  - Topic pattern matches exactly (including wildcards)")
        print("  - JSONPath filter conditions (if any)")
        print("  - Trigger target (workflow/action) configuration")
    else:
        print("⚠ No trigger events found in this conversation")
        print("  This suggests the conversation may not have generated the expected events")
        print("  Check if participants actually joined during the call")

def main():
    """Main function to process command line arguments and retrieve conversation data."""
    parser = argparse.ArgumentParser(
        description="Analyze Genesys Cloud conversation events for trigger activity",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python get_conversation_trigger_events.py abc123-def456-ghi789
  python get_conversation_trigger_events.py abc123-def456-ghi789 --topic "agent.start"
        """
    )
    
    parser.add_argument("conversation_id", help="The Genesys Cloud conversation ID")
    parser.add_argument("--topic", "-t", help="Specific trigger topic to analyze (e.g., 'agent.start', 'user.start')")
    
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
    
    # Analyze the data
    analyze_conversation_for_triggers(conversation, analytics_data, args.topic)
    
    print(f"\n" + "="*80)
    print("Analysis complete.")

if __name__ == "__main__":
    main()