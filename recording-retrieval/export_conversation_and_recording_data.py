import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config()
ENV = GENESYS_CONFIG.env
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host

OUTPUT_DIR = os.path.join(str(ROOT_DIR), "output", "recording-retrieval")
os.makedirs(OUTPUT_DIR, exist_ok=True)


def to_primitive(value):
    """Recursively convert SDK models into JSON-serializable structures."""
    if value is None:
        return None

    if isinstance(value, (str, int, float, bool)):
        return value

    if isinstance(value, dict):
        return {str(k): to_primitive(v) for k, v in value.items()}

    if isinstance(value, (list, tuple, set)):
        return [to_primitive(item) for item in value]

    if hasattr(value, "to_dict"):
        try:
            return to_primitive(value.to_dict())
        except Exception:
            pass

    # Fallback for SDK objects if to_dict is unavailable/unexpected.
    if hasattr(value, "swagger_types"):
        result = {}
        for attr_name in value.swagger_types.keys():
            result[attr_name] = to_primitive(getattr(value, attr_name, None))
        return result

    return str(value)


def get_api_client():
    """Authenticate and return a Genesys API client."""
    print("Authenticating with Genesys Cloud...")
    PureCloudPlatformClientV2.configuration.host = API_HOST
    api_client = PureCloudPlatformClientV2.api_client.ApiClient()
    api_client.get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
    print("Authentication successful.")
    return api_client


def safe_call(section_name, callable_obj, *args, **kwargs):
    """Execute an API call and capture either data or detailed API error info."""
    try:
        data = callable_obj(*args, **kwargs)
        return {
            "section": section_name,
            "ok": True,
            "data": to_primitive(data),
            "error": None,
        }
    except ApiException as exc:
        return {
            "section": section_name,
            "ok": False,
            "data": None,
            "error": {
                "type": "ApiException",
                "status": getattr(exc, "status", None),
                "reason": getattr(exc, "reason", None),
                "body": getattr(exc, "body", None),
                "headers": to_primitive(getattr(exc, "headers", None)),
            },
        }
    except Exception as exc:
        return {
            "section": section_name,
            "ok": False,
            "data": None,
            "error": {
                "type": type(exc).__name__,
                "message": str(exc),
            },
        }


def build_report(conversation_id):
    """Collect conversation and recording data into a structured report."""
    api_client = get_api_client()
    conversation_api = PureCloudPlatformClientV2.ConversationsApi(api_client)
    recording_api = PureCloudPlatformClientV2.RecordingApi(api_client)

    report = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "environment": ENV,
        "api_host": API_HOST,
        "conversation_id": conversation_id,
        "sections": {},
    }

    report["sections"]["conversation"] = safe_call(
        "conversation", conversation_api.get_conversation, conversation_id
    )

    recordings_result = safe_call(
        "recordings_summary", recording_api.get_conversation_recordings, conversation_id
    )
    report["sections"]["recordings_summary"] = recordings_result

    per_recording = []
    recordings_list = recordings_result.get("data") if recordings_result.get("ok") else None
    if isinstance(recordings_list, list):
        for item in recordings_list:
            recording_id = item.get("id") if isinstance(item, dict) else None
            recording_entry = {
                "recording_id": recording_id,
                "summary_item": item,
                "details": {},
            }

            if recording_id:
                # Try multiple formats to surface as much metadata/URI info as possible.
                for format_id in ("WEBM", "MP3"):
                    key = f"detail_{format_id.lower()}"
                    recording_entry["details"][key] = safe_call(
                        key,
                        recording_api.get_conversation_recording,
                        conversation_id,
                        recording_id,
                        format_id=format_id,
                    )

            per_recording.append(recording_entry)

    report["sections"]["recordings_detailed"] = per_recording
    return report


def write_text_report(conversation_id, report):
    """Write a human-readable text report with embedded pretty JSON."""
    output_path = os.path.join(OUTPUT_DIR, f"{conversation_id}.txt")
    header = [
        "Genesys Conversation + Recording Export",
        f"Conversation ID: {conversation_id}",
        f"Generated UTC: {report.get('generated_utc')}",
        f"Environment: {report.get('environment')}",
        f"API Host: {report.get('api_host')}",
        "",
        "--- BEGIN RAW DATA (JSON) ---",
        json.dumps(report, indent=2, ensure_ascii=True),
        "--- END RAW DATA (JSON) ---",
        "",
    ]

    with open(output_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(header))

    return output_path


def main():
    if len(sys.argv) != 2:
        print(f"Usage: python {sys.argv[0]} <conversation_id>")
        sys.exit(1)

    conversation_id = sys.argv[1].strip()
    if not conversation_id:
        print("Error: conversation_id cannot be empty")
        sys.exit(1)

    print(f"Collecting data for conversation: {conversation_id}")
    report = build_report(conversation_id)
    output_path = write_text_report(conversation_id, report)
    print(f"Report written to: {output_path}")


if __name__ == "__main__":
    main()