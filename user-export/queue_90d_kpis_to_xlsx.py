#!/usr/bin/env python3
"""Export 90-day inbound queue KPIs from Genesys Cloud to XLSX.

Output columns:
    - Queue Name
    - Division
    - Inbound Volume
    - AHT
    - Abandon %
    - Peak Offered (30m)

Notes:
    - Inbound Volume is derived from metric nOffered for inbound voice interactions.
    - AHT is computed as total tHandle / nConnected and exported in seconds.
    - Abandon % is computed as ((nOffered - nConnected) / nOffered) * 100.
"""

from __future__ import annotations

import math
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from openpyxl import Workbook
from openpyxl.styles import numbers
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
WINDOW_DAYS = 90
PEAK_SCAN_WINDOW_DAYS = 7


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
    # Deterministic exponential backoff to avoid adding random dependency.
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
    for index in range(0, len(items), size):
        yield items[index : index + size]


def metric_stats(metric_obj: PureCloudPlatformClientV2.AggregateMetricData | None) -> Dict[str, float]:
    if metric_obj is None:
        return {"sum": 0.0, "count": 0.0}

    stats = getattr(metric_obj, "stats", None)
    if stats is None:
        return {"sum": 0.0, "count": 0.0}

    raw_sum = getattr(stats, "sum", None)
    raw_count = getattr(stats, "count", None)

    return {
        "sum": float(raw_sum) if isinstance(raw_sum, (int, float)) else 0.0,
        "count": float(raw_count) if isinstance(raw_count, (int, float)) else 0.0,
    }


def query_queue_batch(
    analytics_api: PureCloudPlatformClientV2.AnalyticsApi,
    interval: str,
    queue_batch: List[QueueInfo],
) -> Dict[str, Dict[str, float]]:
    query = PureCloudPlatformClientV2.ConversationAggregationQuery()
    query.interval = interval
    query.group_by = ["queueId"]
    query.metrics = ["nOffered", "tHandle"]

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
                    f"Batch query rate-limited/unavailable (HTTP {exc.status}); "
                    f"retrying in {delay:.1f}s"
                )
                time.sleep(delay)
                continue
            raise

    metrics_by_queue: Dict[str, Dict[str, float]] = {}

    for result in response.results or []:
        group = getattr(result, "group", {}) or {}
        queue_id = group.get("queueId")
        if not queue_id:
            continue

        row_metrics = {
            "nOffered_count": 0.0,
            "tHandle_sum": 0.0,
            "tHandle_count": 0.0,
        }

        for bucket in result.data or []:
            for metric in bucket.metrics or []:
                metric_name = getattr(metric, "metric", None)
                if metric_name == "nOffered":
                    stats = metric_stats(metric)
                    row_metrics["nOffered_count"] += stats["count"]
                elif metric_name == "tHandle":
                    stats = metric_stats(metric)
                    row_metrics["tHandle_sum"] += stats["sum"]
                    row_metrics["tHandle_count"] += stats["count"]

        metrics_by_queue[queue_id] = row_metrics

    return metrics_by_queue


def query_queue_peak_offered_30m_batch(
    analytics_api: PureCloudPlatformClientV2.AnalyticsApi,
    start_dt: datetime,
    end_dt: datetime,
    queue_batch: List[QueueInfo],
) -> Dict[str, float]:
    peak_by_queue: Dict[str, float] = {}
    window_start = start_dt

    while window_start < end_dt:
        window_end = min(window_start + timedelta(days=PEAK_SCAN_WINDOW_DAYS), end_dt)

        query = PureCloudPlatformClientV2.ConversationAggregationQuery()
        query.interval = iso_interval(window_start, window_end)
        query.granularity = "PT30M"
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
                        f"Peak scan rate-limited/unavailable (HTTP {exc.status}); "
                        f"retrying in {delay:.1f}s"
                    )
                    time.sleep(delay)
                    continue
                raise

        for result in response.results or []:
            group = getattr(result, "group", {}) or {}
            queue_id = group.get("queueId")
            if not queue_id:
                continue

            current_peak = peak_by_queue.get(queue_id, 0.0)

            for bucket in result.data or []:
                for metric in bucket.metrics or []:
                    if getattr(metric, "metric", None) != "nOffered":
                        continue
                    offered_count = metric_stats(metric)["count"]
                    if offered_count > current_peak:
                        current_peak = offered_count

            peak_by_queue[queue_id] = current_peak

        window_start = window_end

    return peak_by_queue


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
    worksheet.title = "Queue KPIs"

    headers = [
        "Queue Name",
        "Division",
        "Inbound Volume",
        "AHT",
        "Abandon %",
        "Peak Offered (30m)",
    ]
    worksheet.append(headers)

    for row in rows:
        worksheet.append(
            [
                row["Queue Name"],
                row["Division"],
                row["Inbound Volume"],
                row["AHT"],
                row["Abandon %"],
                row["Peak Offered (30m)"],
            ]
        )

    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions

    for row_idx in range(2, worksheet.max_row + 1):
        worksheet.cell(row=row_idx, column=3).number_format = "#,##0"
        worksheet.cell(row=row_idx, column=4).number_format = "0.00"
        worksheet.cell(row=row_idx, column=5).number_format = "0.00%"
        worksheet.cell(row=row_idx, column=6).number_format = "#,##0"

    autosize_columns(worksheet)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_file)


def build_rows(
    queues: List[QueueInfo],
    division_map: Dict[str, str],
    metrics_by_queue: Dict[str, Dict[str, float]],
    peak_offered_30m_by_queue: Dict[str, float],
) -> List[Dict[str, object]]:
    rows: List[Dict[str, object]] = []

    for queue in queues:
        metrics = metrics_by_queue.get(queue.queue_id, {})
        n_offered = float(metrics.get("nOffered_count", 0.0) or 0.0)
        answered = float(metrics.get("tHandle_count", 0.0) or 0.0)
        t_handle_sum_ms = float(metrics.get("tHandle_sum", 0.0) or 0.0)

        inbound_volume = int(round(n_offered))
        if answered > 0:
            aht_seconds = t_handle_sum_ms / answered / 1000.0
        else:
            aht_seconds = 0.0

        abandoned_count = max(n_offered - answered, 0.0)
        abandon_ratio = (abandoned_count / n_offered) if n_offered > 0 else 0.0

        if not math.isfinite(aht_seconds):
            aht_seconds = 0.0
        if not math.isfinite(abandon_ratio):
            abandon_ratio = 0.0

        division_name = "Unassigned"
        if queue.division_id:
            division_name = division_map.get(queue.division_id, queue.division_id)

        peak_offered_30m = float(peak_offered_30m_by_queue.get(queue.queue_id, 0.0) or 0.0)

        rows.append(
            {
                "Queue Name": queue.queue_name,
                "Division": division_name,
                "Inbound Volume": inbound_volume,
                "AHT": round(aht_seconds, 2),
                "Abandon %": round(abandon_ratio, 6),
                "Peak Offered (30m)": int(round(peak_offered_30m)),
            }
        )

    return rows


def main() -> None:
    api_client = authenticate()
    analytics_api = PureCloudPlatformClientV2.AnalyticsApi(api_client)
    routing_api = PureCloudPlatformClientV2.RoutingApi(api_client)
    authorization_api = PureCloudPlatformClientV2.AuthorizationApi(api_client)

    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(days=WINDOW_DAYS)
    interval = iso_interval(start_dt, end_dt)

    print("Retrieving queues...")
    queues = get_all_queues(routing_api)
    print(f"Found {len(queues)} queues")

    print("Retrieving divisions...")
    division_map = get_division_map(authorization_api)

    print("Querying queue aggregate metrics...")
    metrics_by_queue: Dict[str, Dict[str, float]] = {}
    peak_offered_30m_by_queue: Dict[str, float] = {}

    batches = list(chunked(queues, QUEUE_BATCH_SIZE))
    for batch_index, queue_batch in enumerate(batches, start=1):
        print(f"  Batch {batch_index}/{len(batches)} ({len(queue_batch)} queues)")
        batch_metrics = query_queue_batch(analytics_api, interval, queue_batch)
        metrics_by_queue.update(batch_metrics)
        batch_peaks = query_queue_peak_offered_30m_batch(
            analytics_api,
            start_dt,
            end_dt,
            queue_batch,
        )
        peak_offered_30m_by_queue.update(batch_peaks)

    rows = build_rows(
        queues,
        division_map,
        metrics_by_queue,
        peak_offered_30m_by_queue,
    )

    cfg = load_genesys_config(echo_environment=False)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = (
        get_output_dir(__file__)
        / f"queue_kpis_90d_{cfg.env.lower()}_{timestamp}.xlsx"
    )

    export_xlsx(rows, output_file)
    print(f"Export complete: {output_file}")


if __name__ == "__main__":
    main()
