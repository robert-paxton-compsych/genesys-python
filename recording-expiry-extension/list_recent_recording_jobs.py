import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
import datetime
from datetime import timezone
import sys
import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_output_dir

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config()
env = GENESYS_CONFIG.env

# --- Configuration ---
GENESYS_CLOUD_REGION = "us-east-1"
CLIENT_ID = GENESYS_CONFIG.client_id
CLIENT_SECRET = GENESYS_CONFIG.client_secret
API_HOST = GENESYS_CONFIG.api_host
OUTPUT_FILE = str(get_output_dir(__file__) / "open-jobs.txt")

# --- Calculate the date range for the past 2 weeks ---
end_date = datetime.datetime.now(timezone.utc)
start_date = end_date - datetime.timedelta(days=2)
interval = f"{start_date.strftime('%Y-%m-%dT%H:%M:%S.000Z')}/{end_date.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"

def list_recent_recording_jobs():
    """
    Lists all recording jobs submitted in the past 2 weeks and writes them to open-jobs.txt.
    """
    try:
        PureCloudPlatformClientV2.configuration.host = API_HOST
        api_client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(CLIENT_ID, CLIENT_SECRET)
        recording_api = PureCloudPlatformClientV2.RecordingApi(api_client)
        all_jobs = []
        page = 1
        page_size = 100
        while True:
            jobs_response = recording_api.get_recording_jobs(page_size=page_size, page_number=page)
            jobs = jobs_response.entities
            if not jobs:
                break
            all_jobs.extend(jobs)
            if len(jobs) < page_size:
                break
            page += 1
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            f.write(f"Recording jobs submitted in the past 2 weeks (interval: {interval}):\n\n")
            for job in all_jobs:
                date_created = job.date_created
                if date_created >= start_date and date_created <= end_date:
                    f.write(f"Job ID: {job.id}\n")
                    f.write(f"  State: {job.state}\n")
                    #f.write(f"  Action: {job.action}\n")
                    f.write(f"  Created Date: {date_created}\n")
                    #f.write(f"  Percent Complete: {job.percent_complete}\n")
                    #f.write(f"  Failure Reason: {job.failure_reason}\n")
                    f.write("-\n")
        print(f"Results written to {OUTPUT_FILE}")
    except ApiException as e:
        print(f"Error retrieving recording jobs: {e}")

if __name__ == "__main__":
    list_recent_recording_jobs()
