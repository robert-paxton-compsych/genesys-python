#!/usr/bin/env python3
"""Export ACD skills to XLSX with agent counts by division.

Output contains:
- Skill Name
- Skill Division
- One column per division showing count of agents homed in that division
  who have the skill at a level greater than 0
"""

import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Set
from collections import defaultdict
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
import pandas as pd

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

PAGE_SIZE = 100
MAX_RETRIES = 5
BASE_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0


# ── Authentication ───────────────────────────────────────────────────────────

def authenticate() -> PureCloudPlatformClientV2.api_client.ApiClient:
    cfg = load_genesys_config(echo_environment=False)
    PureCloudPlatformClientV2.configuration.host = cfg.api_host
    try:
        api_client = (
            PureCloudPlatformClientV2.api_client.ApiClient()
            .get_client_credentials_token(cfg.client_id, cfg.client_secret)
        )
    except ApiException as exc:
        print(f"Authentication failed: {exc}")
        sys.exit(1)

    print(f"[OK] Authenticated to {cfg.api_host}")
    return api_client


# ── Retry helper ─────────────────────────────────────────────────────────────

def backoff_seconds(attempt: int) -> float:
    return min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)


def api_call_with_retry(func, *args, **kwargs):
    """Call an API function with exponential backoff retry logic."""
    for attempt in range(MAX_RETRIES + 1):
        try:
            return func(*args, **kwargs)
        except ApiException as exc:
            if exc.status in (429, 502, 503, 504) and attempt < MAX_RETRIES:
                delay = backoff_seconds(attempt)
                print(f"  Rate-limited/unavailable (HTTP {exc.status}); retrying in {delay:.1f}s")
                time.sleep(delay)
                continue
            raise


# ── Division retrieval ────────────────────────────────────────────────────────

def get_all_divisions(auth_api) -> Dict[str, str]:
    """Fetch all divisions; return map of {division_id: division_name}."""
    divisions: Dict[str, str] = {}
    page_number = 1

    print("Fetching divisions...")
    while True:
        page = api_call_with_retry(
            auth_api.get_authorization_divisions,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = page.entities or []
        if not entities:
            break
        for entity in entities:
            div_id = getattr(entity, "id", None)
            div_name = getattr(entity, "name", None)
            if div_id and div_name:
                divisions[div_id] = div_name
        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    print(f"[OK] Retrieved {len(divisions)} divisions")
    return divisions


# ── Skill retrieval ──────────────────────────────────────────────────────────

def get_all_skills(routing_api) -> List[Dict[str, Any]]:
    """Fetch all skills; return list of dicts with id, name, division."""
    skills: List[Dict[str, Any]] = []
    page_number = 1

    print("Fetching skills...")
    while True:
        page = api_call_with_retry(
            routing_api.get_routing_skills,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = page.entities or []
        if not entities:
            break
        for entity in entities:
            skill_id = getattr(entity, "id", None)
            skill_name = getattr(entity, "name", None)
            
            if skill_id and skill_name:
                skills.append({
                    "id": skill_id,
                    "name": skill_name,
                })
        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    skills.sort(key=lambda s: s["name"].lower())
    print(f"[OK] Retrieved {len(skills)} skills")
    return skills


# ── User/Agent retrieval and skill proficiency ────────────────────────────────

_progress_lock = threading.Lock()
_progress_count = 0
_progress_total = 0

def update_progress():
    """Thread-safe progress update."""
    global _progress_count
    with _progress_lock:
        _progress_count += 1
        count = _progress_count
        total = _progress_total
    if count % 50 == 0 or count == total:
        print(f"  Progress: {count}/{total}", flush=True)
        if count == total:
            print()


def _get_user_skills_worker(user_id: str, div_id: str, users_api) -> tuple:
    """Worker function to fetch skills for a single user (for threading)."""
    skills_dict = {}
    try:
        response = api_call_with_retry(users_api.get_user_routingskills, user_id)
        if hasattr(response, 'entities') and response.entities:
            for skill in response.entities:
                skill_id = getattr(skill, "id", None)
                proficiency = getattr(skill, "proficiency", 0)
                if skill_id is not None and proficiency > 0:
                    skills_dict[skill_id] = proficiency
    except ApiException:
        pass
    finally:
        update_progress()
    
    return user_id, div_id, skills_dict


def get_all_agents_with_skills(users_api) -> Dict[str, Dict[str, Any]]:
    """
    Fetch all users and their routing skills (using concurrent requests).
    Returns: {user_id: {"division_id": str, "skills": {skill_id: proficiency}}}
    """
    global _progress_count, _progress_total
    
    # First pass: Get all users with their division
    print("Fetching all users and divisions...")
    all_users = []
    page_number = 1
    
    while True:
        page = api_call_with_retry(
            users_api.get_users,
            page_size=PAGE_SIZE,
            page_number=page_number,
            expand=["division"],
        )
        entities = page.entities or []
        if not entities:
            break
        for user in entities:
            user_id = getattr(user, "id", None)
            if user_id:
                division = getattr(user, "division", None)
                div_id = None
                if division:
                    div_id = getattr(division, "id", None)
                all_users.append((user_id, div_id))
        if len(entities) < PAGE_SIZE:
            break
        page_number += 1
    
    print(f"[OK] Retrieved {len(all_users)} users")
    
    # Second pass: Fetch skills for each user concurrently
    print("Fetching routing skills for each user (concurrent)...")
    agents = {}
    _progress_count = 0
    _progress_total = len(all_users)
    
    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = {
            executor.submit(_get_user_skills_worker, user_id, div_id, users_api): (user_id, div_id)
            for user_id, div_id in all_users
        }
        
        for future in as_completed(futures):
            user_id, div_id, skills_dict = future.result()
            agents[user_id] = {
                "division_id": div_id,
                "skills": skills_dict,
            }
    
    agents_with_skills = sum(1 for a in agents.values() if a['skills'])
    print(f"[OK] Retrieved {len(agents)} total users, {agents_with_skills} with skills")
    return agents


# ── Matrix building ──────────────────────────────────────────────────────────

def build_skill_division_matrix(
    skills: List[Dict[str, Any]],
    divisions: Dict[str, str],
    agents: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Build rows for the output: one row per skill.
    For each skill, count how many agents homed in each division have skill level > 0.
    """
    rows = []
    
    print("Building skill-division matrix...")
    for skill in skills:
        skill_id = skill["id"]
        row = {
            "Skill Name": skill["name"],
        }
        
        # Count agents per division who have this skill
        for div_id, div_name in sorted(divisions.items(), key=lambda x: x[1]):
            count = 0
            for agent_id, agent_info in agents.items():
                agent_div_id = agent_info["division_id"]
                agent_skills = agent_info["skills"]
                
                # Agent must be homed in this division AND have skill with level > 0
                if agent_div_id == div_id and skill_id in agent_skills:
                    count += 1
            
            row[div_name] = count
        
        rows.append(row)
    
    return rows


# ── XLSX export ──────────────────────────────────────────────────────────────

def export_to_xlsx(rows: List[Dict[str, Any]], divisions: Dict[str, str]):
    """Export data to XLSX file."""
    if not rows:
        print("No data to export")
        return

    # Create workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Skills"

    # Build column order: Skill Name, then sorted divisions
    division_names = sorted(divisions.values())
    columns = ["Skill Name"] + division_names

    # Write header
    for col_idx, col_name in enumerate(columns, start=1):
        ws.cell(row=1, column=col_idx, value=col_name)

    # Write data rows
    for row_idx, row_data in enumerate(rows, start=2):
        for col_idx, col_name in enumerate(columns, start=1):
            value = row_data.get(col_name, 0)
            ws.cell(row=row_idx, column=col_idx, value=value)

    # Auto-adjust column widths
    for col_idx, col_name in enumerate(columns, start=1):
        max_len = len(str(col_name)) + 2
        for row_idx in range(2, len(rows) + 2):
            cell_value = ws.cell(row=row_idx, column=col_idx).value
            if cell_value:
                max_len = max(max_len, len(str(cell_value)) + 2)
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max_len, 50)

    # Save file
    output_dir = Path(__file__).parent.parent / "output" / "skills-by-division"
    output_dir.mkdir(parents=True, exist_ok=True)
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = output_dir / f"skills_agent_count_by_division_{timestamp}.xlsx"
    
    wb.save(output_file)
    print(f"[OK] Exported to {output_file}")
    return output_file


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    print("=" * 80)
    print("ACD Skills Agent Count by Division Export")
    print("=" * 80)

    # Authenticate
    api_client = authenticate()
    
    # Get API instances
    auth_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)
    routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)
    users_api = PureCloudPlatformClientV2.UsersApi(api_client)

    # Fetch data
    divisions = get_all_divisions(auth_api)
    skills = get_all_skills(routing_api)
    agents = get_all_agents_with_skills(users_api)

    # Build matrix
    rows = build_skill_division_matrix(skills, divisions, agents)

    # Export to XLSX
    output_file = export_to_xlsx(rows, divisions)

    print("=" * 80)
    print(f"Export complete: {len(skills)} skills, {len(divisions)} divisions, {len(agents)} agents")
    print("=" * 80)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"Fatal error: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc(file=sys.stderr)
        sys.exit(1)
