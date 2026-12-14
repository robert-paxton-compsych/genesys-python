#!/usr/bin/env python3
"""Export queue weekly inbound summary since 2025-01-01.

For each queue, this report provides:
1. Average weekly inbound volume across the full date range.
2. The top 3 highest weekly inbound volumes with week indicators.
"""

from __future__ import annotations

import math
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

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
QUEUE_BATCH_SIZE = 50
MAX_RETRIES = 5
BASE_BACKOFF_SECONDS = 1.0
MAX_BACKOFF_SECONDS = 30.0
START_DATE_UTC = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


@dataclass
class QueueInfo:
    queue_id: str
    queue_name: str
    division_id: str | None


def iso_interval(start_dt: datetime, end_dt: datetime) -> str:
    return (
        f"{start_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}/"
        f"{end_dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')}"
    )


def backoff_seconds(attempt: int) -> float:
    return min(BASE_BACKOFF_SECONDS * (2**attempt), MAX_BACKOFF_SECONDS)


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


def get_all_queues(routing_api: PureCloudPlatformClientV2.RoutingApi) -> List[QueueInfo]:
    queues: List[QueueInfo] = []
    page_number = 1

    while True:
        page = routing_api.get_routing_queues(page_size=PAGE_SIZE, page_number=page_number)
        entities = page.entities or []
        if not entities:
            break

        for queue in entities:
            queue_id = getattr(queue, "id", None)
            if not queue_id:
                continue

            queue_name = getattr(queue, "name", None) or queue_id
            division_id = None
            queue_division = getattr(queue, "division", None)
            if queue_division and getattr(queue_division, "id", None):
                division_id = queue_division.id

            queues.append(
                QueueInfo(
                    queue_id=queue_id,
                    queue_name=queue_name,
                    division_id=division_id,
                )
            )

        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    queues.sort(key=lambda q: q.queue_name.casefold())
    return queues


def get_division_map(auth_api: PureCloudPlatformClientV2.AuthorizationApi) -> Dict[str, str]:
    division_map: Dict[str, str] = {}
    page_number = 1

    while True:
        page = auth_api.get_authorization_divisions(page_size=PAGE_SIZE, page_number=page_number)
        entities = page.entities or []
        if not entities:
            break

        for division in entities:
            division_id = getattr(division, "id", None)
            if not division_id:
                continue
            division_map[division_id] = getattr(division, "name", None) or division_id

        if len(entities) < PAGE_SIZE:
            break
        page_number += 1

    return division_map


def chunked(items: List[QueueInfo], size: int) -> Iterable[List[QueueInfo]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def metric_count(metric_obj: PureCloudPlatformClientV2.AggregateMetricData | None) -> float:
    if metric_obj is None:
        return 0.0

    stats = getattr(metric_obj, "stats", None)
    if stats is None:
        return 0.0

    raw_count = getattr(stats, "count", None)
    return float(raw_count) if isinstance(raw_count, (int, float)) else 0.0


def interval_start_label(interval_str: str | None) -> str:
    if not interval_str:
        return ""
    return interval_str.split("/", 1)[0].replace("T00:00:00.000Z", "")


def query_weekly_inbound_for_batch(
    analytics_api: PureCloudPlatformClientV2.AnalyticsApi,
    start_dt: datetime,
    end_dt: datetime,
    queue_batch: List[QueueInfo],
) -> Dict[str, List[Tuple[str, float]]]:
    query = PureCloudPlatformClientV2.ConversationAggregationQuery()
    query.interval = iso_interval(start_dt, end_dt)
    query.granularity = "P1W"
    query.group_by = ["queueId"]
    query.metrics = ["nOffered"]

    root_filter = PureCloudPlatformClientV2.ConversationAggregateQueryFilter()
    root_filter.type = "and"

    inbound_direction = PureCloudPlatformClientV2.ConversationAggregateQueryPredicate()
    inbound_direction.type = "dimension"
    inbound_direction.dimension = "direction"
    inbound_direction.operator = "matches"
    inbound_direction.value = "inbound"

    media_voice = PureCloudPlatformClientV2.ConversationAggregateQueryPredicate()
    media_voice.type = "dimension"
    media_voice.dimension = "mediaType"
    media_voice.operator = "matches"
    media_voice.value = "voice"

    queue_clause = PureCloudPlatformClientV2.ConversationAggregateQueryClause()
    queue_clause.type = "or"
    queue_clause.predicates = []

    for queue in queue_batch:
        queue_predicate = PureCloudPlatformClientV2.ConversationAggregateQueryPredicate()
        queue_predicate.type = "dimension"
        queue_predicate.dimension = "queueId"
        queue_predicate.operator = "matches"
        queue_predicate.value = queue.queue_id
        queue_clause.predicates.append(queue_predicate)

    root_filter.predicates = [inbound_direction, media_voice]
    root_filter.clauses = [queue_clause]
    query.filter = root_filter

    for attempt in range(MAX_RETRIES + 1):
        try:
            response = analytics_api.post_analytics_conversations_aggregates_query(query)
            break
        except ApiException as exc:
            retryable = exc.status in (429, 502, 503, 504)
            if retryable and attempt < MAX_RETRIES:
                delay = backoff_seconds(attempt)
                print(
                    f"Weekly query rate-limited/unavailable (HTTP {exc.status}); "
                    f"retrying in {delay:.1f}s"
                )
                time.sleep(delay)
                continue
            raise

    by_queue: Dict[str, List[Tuple[str, float]]] = {}

    for result in response.results or []:
        group = getattr(result, "group", {}) or {}
        queue_id = group.get("queueId")
        if not queue_id:
            continue

        week_rows: List[Tuple[str, float]] = []
        for bucket in result.data or []:
            interval_str = getattr(bucket, "interval", None)
            week_label = interval_start_label(interval_str)
            offered_count = 0.0

            for metric in bucket.metrics or []:
                if getattr(metric, "metric", None) == "nOffered":
                    offered_count += metric_count(metric)

            week_rows.append((week_label, offered_count))

        by_queue[queue_id] = week_rows

    return by_queue


def weeks_in_range(start_dt: datetime, end_dt: datetime) -> int:
    duration_seconds = max((end_dt - start_dt).total_seconds(), 0.0)
    week_seconds = 7 * 24 * 60 * 60
    return max(1, int(math.ceil(duration_seconds / week_seconds)))


def build_rows(
    queues: List[QueueInfo],
    division_map: Dict[str, str],
    weekly_by_queue: Dict[str, List[Tuple[str, float]]],
    total_weeks: int,
) -> List[Dict[str, object]]:
    rows: List[Dict[str, object]] = []

    for queue in queues:
        week_data = weekly_by_queue.get(queue.queue_id, [])
        total_volume = sum(volume for _, volume in week_data)
        avg_weekly = total_volume / total_weeks if total_weeks > 0 else 0.0

        ranked = sorted(
            week_data,
            key=lambda item: (-item[1], item[0]),
        )

        top1 = ranked[0] if len(ranked) > 0 else ("", 0.0)
        top2 = ranked[1] if len(ranked) > 1 else ("", 0.0)
        top3 = ranked[2] if len(ranked) > 2 else ("", 0.0)

        division_name = "Unassigned"
        if queue.division_id:
            division_name = division_map.get(queue.division_id, queue.division_id)

        rows.append(
            {
                "Queue Name": queue.queue_name,
                "Division": division_name,
                "Average Weekly Inbound Volume": round(avg_weekly, 2),
                "Top Week 1": top1[0],
                "Top Week 1 Volume": int(round(top1[1])),
                "Top Week 2": top2[0],
                "Top Week 2 Volume": int(round(top2[1])),
                "Top Week 3": top3[0],
                "Top Week 3 Volume": int(round(top3[1])),
            }
        )

    return rows


def autosize_columns(worksheet) -> None:
    for col_idx, column_cells in enumerate(worksheet.columns, start=1):
        max_len = 0
        for cell in column_cells:
            value = "" if cell.value is None else str(cell.value)
            max_len = max(max_len, len(value))
        worksheet.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 2, 60)


def export_xlsx(rows: List[Dict[str, object]], output_file: Path) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Weekly Queue Summary"

    headers = [
        "Queue Name",
        "Division",
        "Average Weekly Inbound Volume",
        "Top Week 1",
        "Top Week 1 Volume",
        "Top Week 2",
        "Top Week 2 Volume",
        "Top Week 3",
        "Top Week 3 Volume",
    ]
    worksheet.append(headers)

    for row in rows:
        worksheet.append(
            [
                row["Queue Name"],
                row["Division"],
                row["Average Weekly Inbound Volume"],
                row["Top Week 1"],
                row["Top Week 1 Volume"],
                row["Top Week 2"],
                row["Top Week 2 Volume"],
                row["Top Week 3"],
                row["Top Week 3 Volume"],
            ]
        )

    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions

    for row_idx in range(2, worksheet.max_row + 1):
        worksheet.cell(row=row_idx, column=3).number_format = "#,##0.00"
        worksheet.cell(row=row_idx, column=5).number_format = "#,##0"
        worksheet.cell(row=row_idx, column=7).number_format = "#,##0"
        worksheet.cell(row=row_idx, column=9).number_format = "#,##0"

    autosize_columns(worksheet)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_file)


def main() -> None:
    api_client = authenticate()
    analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)
    routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)
    authorization_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)

    start_dt = START_DATE_UTC
    end_dt = datetime.now(timezone.utc)
    total_weeks = weeks_in_range(start_dt, end_dt)

    print("Retrieving queues...")
    queues = get_all_queues(routing_api)
    print(f"Found {len(queues)} queues")

    print("Retrieving divisions...")
    division_map = get_division_map(authorization_api)

    print("Querying weekly inbound volume by queue...")
    weekly_by_queue: Dict[str, List[Tuple[str, float]]] = {}
    batches = list(chunked(queues, QUEUE_BATCH_SIZE))

    for batch_index, queue_batch in enumerate(batches, start=1):
        print(f"  Batch {batch_index}/{len(batches)} ({len(queue_batch)} queues)")
        batch_results = query_weekly_inbound_for_batch(
            analytics_api,
            start_dt,
            end_dt,
            queue_batch,
        )
        weekly_by_queue.update(batch_results)

    rows = build_rows(queues, division_map, weekly_by_queue, total_weeks)

    cfg = load_genesys_config(echo_environment=False)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = (
        get_output_dir(__file__)
        / f"queue_weekly_inbound_summary_since_2025_{cfg.env.lower()}_{timestamp}.xlsx"
    )

    export_xlsx(rows, output_file)
    print(f"Export complete: {output_file}")


if __name__ == "__main__":
    main()
