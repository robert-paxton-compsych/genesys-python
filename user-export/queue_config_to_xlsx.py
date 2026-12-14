#!/usr/bin/env python3
"""Export Genesys Cloud queue configuration to XLSX (one row per queue).

Captures fields from the General, Routing, Members, Voice, and Callback tabs.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_output_dir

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

    print(f"Authentication successful (host: {cfg.api_host})")
    return api_client


# ── Retry helper ─────────────────────────────────────────────────────────────

def backoff_seconds(attempt: int) -> float:
    return min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)


def api_call_with_retry(func, *args, **kwargs):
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


# ── Queue retrieval ──────────────────────────────────────────────────────────

def get_all_queues(routing_api) -> List[Any]:
    """Fetch all queues with full detail using expand."""
    queues: List[Any] = []
    page_number = 1

    while True:
        page = api_call_with_retry(
            routing_api.get_routing_queues,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = page.entities or []
        if not entities:
            break
        queues.extend(entities)
        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    queues.sort(key=lambda q: (getattr(q, "name", "") or "").casefold())
    print(f"Retrieved {len(queues)} queues")
    return queues


def get_queue_member_count(routing_api, queue_id: str) -> int:
    """Get total member count for a queue (page 1 with size 1 for total only)."""
    try:
        result = api_call_with_retry(
            routing_api.get_routing_queue_members,
            queue_id,
            page_size=1,
            page_number=1,
        )
        return getattr(result, "total", 0) or 0
    except ApiException:
        return 0


def get_queue_wrapup_codes(routing_api, queue_id: str) -> List[str]:
    """Get wrapup code names assigned to a queue."""
    codes: List[str] = []
    page_number = 1
    while True:
        try:
            result = api_call_with_retry(
                routing_api.get_routing_queue_wrapupcodes,
                queue_id,
                page_size=PAGE_SIZE,
                page_number=page_number,
            )
        except ApiException:
            break
        entities = result.entities or []
        if not entities:
            break
        for entity in entities:
            name = getattr(entity, "name", None)
            if name:
                codes.append(name)
        if len(entities) < PAGE_SIZE:
            break
        page_number += 1
    return codes


# ── Division map ─────────────────────────────────────────────────────────────

def get_division_map(auth_api) -> Dict[str, str]:
    division_map: Dict[str, str] = {}
    page_number = 1
    while True:
        page = api_call_with_retry(
            auth_api.get_authorization_divisions,
            page_size=PAGE_SIZE,
            page_number=page_number,
        )
        entities = page.entities or []
        if not entities:
            break
        for div in entities:
            div_id = getattr(div, "id", None)
            if div_id:
                division_map[div_id] = getattr(div, "name", None) or div_id
        if len(entities) < PAGE_SIZE:
            break
        page_number += 1
    return division_map


# ── Field extraction helpers ─────────────────────────────────────────────────

def safe_attr(obj, *attrs):
    """Nested attribute access returning None on failure."""
    current = obj
    for attr in attrs:
        if current is None:
            return None
        current = getattr(current, attr, None)
    return current


def format_ms_as_seconds(ms_value) -> str:
    if ms_value is None:
        return ""
    try:
        return str(int(ms_value) // 1000)
    except (TypeError, ValueError):
        return str(ms_value)


def format_service_level(sl) -> str:
    if sl is None:
        return ""
    pct = getattr(sl, "percentage", None)
    dur = getattr(sl, "duration_ms", None)
    parts = []
    if pct is not None:
        parts.append(f"{pct}%")
    if dur is not None:
        parts.append(f"{int(dur)//1000}s")
    return " / ".join(parts) if parts else ""


def format_bullseye(bullseye) -> str:
    if bullseye is None:
        return ""
    rings = getattr(bullseye, "rings", None)
    if not rings:
        return ""
    ring_descs = []
    for i, ring in enumerate(rings, 1):
        groups = getattr(ring, "member_groups", None) or []
        expansion = getattr(ring, "expansion_criteria", None) or []
        group_names = [getattr(g, "name", None) or getattr(g, "id", "") for g in groups]
        desc = f"Ring {i}"
        if group_names:
            desc += f": {', '.join(group_names)}"
        if expansion:
            exp_strs = []
            for ec in expansion:
                exp_type = getattr(ec, "type", None) or ""
                exp_threshold = getattr(ec, "threshold", None)
                exp_strs.append(f"{exp_type}={exp_threshold}" if exp_threshold else exp_type)
            if exp_strs:
                desc += f" [{'; '.join(exp_strs)}]"
        ring_descs.append(desc)
    return " | ".join(ring_descs)


def format_routing_rules(rules) -> str:
    if not rules:
        return ""
    parts = []
    for rule in rules:
        op = getattr(rule, "operator", "") or ""
        threshold = getattr(rule, "threshold", "")
        wait = getattr(rule, "wait_seconds", "")
        parts.append(f"{op} {threshold} wait {wait}s")
    return " | ".join(parts)


def format_conditional_group_routing(cgr) -> str:
    if cgr is None:
        return ""
    rules = getattr(cgr, "rules", None)
    if not rules:
        return ""
    parts = []
    for rule in rules:
        metric = getattr(rule, "metric", "") or ""
        op = getattr(rule, "operator", "") or ""
        val = getattr(rule, "condition_value", "") or ""
        wait = getattr(rule, "wait_seconds", "") or ""
        groups = getattr(rule, "groups", None) or []
        group_names = [getattr(g, "name", None) or getattr(g, "id", "") for g in groups]
        desc = f"{metric} {op} {val} wait {wait}s"
        if group_names:
            desc += f" -> {', '.join(group_names)}"
        parts.append(desc)
    return " | ".join(parts)


def format_member_groups(member_groups) -> str:
    if not member_groups:
        return ""
    parts = []
    for mg in member_groups:
        name = getattr(mg, "name", None) or getattr(mg, "id", "")
        mg_type = getattr(mg, "type", "") or ""
        parts.append(f"{name} ({mg_type})" if mg_type else name)
    return ", ".join(parts)


# ── Row building ─────────────────────────────────────────────────────────────

HEADERS = [
    # General
    "Queue Name",
    "Division",
    "Description",
    "Peer ID",
    "ACW Wrapup Prompt",
    "ACW Timeout (s)",
    "Scoring Method",
    "On-Hold Prompt",
    "Whisper Prompt",
    "Enable Audio Monitoring",
    "Enable Transcription",
    "Suppress In-Queue Call Recording",
    "Auto Answer Only",
    "Enable Manual Assignment",
    "Calling Party Name",
    "Calling Party Number",
    # Routing
    "Skill Evaluation Method",
    "Routing Rules",
    "Conditional Group Routing",
    "Bullseye Rings",
    "Agent Owned Callbacks",
    "Agent Owned Max Delay (hrs)",
    "Agent Owned Max Hours",
    "Direct Routing Wait for Agent",
    "Direct Routing Wait (s)",
    "Last Agent Routing Mode",
    # Members
    "Member Count",
    "Member Groups",
    "Wrapup Codes",
    # Voice
    "Voice Alerting Timeout (s)",
    "Voice SL Target",
    "Voice Auto Answer",
    "Queue Flow",
    # Callback
    "Callback Alerting Timeout (s)",
    "Callback SL Target",
    "Callback Auto Answer",
]


def build_row(queue, division_map: Dict[str, str], member_count: int, wrapup_codes: List[str]) -> List[Any]:
    div_id = safe_attr(queue, "division", "id")
    division_name = division_map.get(div_id, "") if div_id else ""

    acw = getattr(queue, "acw_settings", None)
    acw_prompt = getattr(acw, "wrapup_prompt", "") if acw else ""
    acw_timeout = format_ms_as_seconds(getattr(acw, "timeout_ms", None)) if acw else ""

    media = getattr(queue, "media_settings", None)
    voice_media = getattr(media, "call", None) if media else None
    cb_media = getattr(media, "callback", None) if media else None

    voice_alerting = getattr(voice_media, "alerting_timeout_seconds", "") if voice_media else ""
    voice_sl = format_service_level(getattr(voice_media, "service_level", None)) if voice_media else ""
    voice_auto_answer = getattr(voice_media, "enable_auto_answer", "") if voice_media else ""

    cb_alerting = getattr(cb_media, "alerting_timeout_seconds", "") if cb_media else ""
    cb_sl = format_service_level(getattr(cb_media, "service_level", None)) if cb_media else ""
    cb_auto_answer = getattr(cb_media, "enable_auto_answer", "") if cb_media else ""

    agent_owned = getattr(queue, "agent_owned_routing", None)
    ao_enabled = getattr(agent_owned, "enable_agent_owned_callbacks", "") if agent_owned else ""
    ao_max_delay = getattr(agent_owned, "max_owned_callback_delay_hours", "") if agent_owned else ""
    ao_max_hours = getattr(agent_owned, "max_owned_callback_hours", "") if agent_owned else ""

    direct = getattr(queue, "direct_routing", None)
    dr_wait_for_agent = getattr(direct, "wait_for_agent", "") if direct else ""
    dr_wait_seconds = getattr(direct, "agent_wait_seconds", "") if direct else ""

    queue_flow = safe_attr(queue, "queue_flow", "name") or ""

    on_hold = safe_attr(queue, "on_hold_prompt", "name") or ""
    whisper = safe_attr(queue, "whisper_prompt", "name") or ""

    return [
        getattr(queue, "name", "") or "",
        division_name,
        getattr(queue, "description", "") or "",
        getattr(queue, "peer_id", "") or "",
        acw_prompt,
        acw_timeout,
        getattr(queue, "scoring_method", "") or "",
        on_hold,
        whisper,
        getattr(queue, "enable_audio_monitoring", ""),
        getattr(queue, "enable_transcription", ""),
        getattr(queue, "suppress_in_queue_call_recording", ""),
        getattr(queue, "auto_answer_only", ""),
        getattr(queue, "enable_manual_assignment", ""),
        getattr(queue, "calling_party_name", "") or "",
        getattr(queue, "calling_party_number", "") or "",
        # Routing
        getattr(queue, "skill_evaluation_method", "") or "",
        format_routing_rules(getattr(queue, "routing_rules", None)),
        format_conditional_group_routing(getattr(queue, "conditional_group_routing", None)),
        format_bullseye(getattr(queue, "bullseye", None)),
        ao_enabled,
        ao_max_delay,
        ao_max_hours,
        dr_wait_for_agent,
        dr_wait_seconds,
        getattr(queue, "last_agent_routing_mode", "") or "",
        # Members
        member_count,
        format_member_groups(getattr(queue, "member_groups", None)),
        ", ".join(wrapup_codes),
        # Voice
        voice_alerting,
        voice_sl,
        voice_auto_answer,
        queue_flow,
        # Callback
        cb_alerting,
        cb_sl,
        cb_auto_answer,
    ]


# ── Excel output ─────────────────────────────────────────────────────────────

def autosize_columns(worksheet) -> None:
    for col_idx, column_cells in enumerate(worksheet.columns, start=1):
        max_len = 0
        for cell in column_cells:
            value = "" if cell.value is None else str(cell.value)
            max_len = max(max_len, len(value))
        worksheet.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 2, 60)


def export_xlsx(rows: List[List[Any]], output_file: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Queue Config"

    worksheet.append(HEADERS)
    for row in rows:
        worksheet.append(row)

    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    autosize_columns(worksheet)

    output_file.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_file)
    print(f"Saved: {output_file}")


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    api_client = authenticate()
    routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)
    auth_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)

    division_map = get_division_map(auth_api)
    queues = get_all_queues(routing_api)

    rows: List[List[Any]] = []
    for i, queue in enumerate(queues, 1):
        queue_id = getattr(queue, "id", None)
        queue_name = getattr(queue, "name", "") or queue_id
        print(f"  [{i}/{len(queues)}] {queue_name}")

        member_count = getattr(queue, "member_count", None) or 0
        wrapup_codes = get_queue_wrapup_codes(routing_api, queue_id)
        rows.append(build_row(queue, division_map, member_count, wrapup_codes))

    cfg = load_genesys_config(echo_environment=False)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    output_file = get_output_dir(__file__) / f"queue_config_{cfg.env}_{timestamp}.xlsx"
    export_xlsx(rows, output_file)


if __name__ == "__main__":
    main()
