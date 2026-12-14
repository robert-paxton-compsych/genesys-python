#!/usr/bin/env python3
"""
DNIS monthly usage report.

Reads toll-free numbers from numberwang.txt (z-input/interaction-export, one per line) and, for
each of the last 12 full calendar months (US Eastern boundaries), reports per
number:
  - COUNT of ACD calls where the number was the DNIS   (metric: nOffered)
  - MINUTES connected on those calls                    (metric: tTalk)

Uses the conversation aggregates API (one request per month per chunk of
numbers) and runs those requests in a thread pool.

Usage:
    python dnis_monthly_usage.py [--input FILE] [--output FILE]
                                 [--months N] [--include-current-month]
                                 [--workers N] [--chunk-size N]
"""

import argparse
import os
import random
import sys
import threading
import time
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path, get_input_dir, get_output_dir

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

GENESYS_CONFIG = load_genesys_config()

# Metrics: change here if a different definition of "count"/"minutes" is wanted
#   COUNT_METRIC   nOffered (calls offered to ACD) | nConnected (calls connected to an agent)
#   MINUTES_METRIC tTalk (connected talk time)     | tAcd (time interacting in ACD)
COUNT_METRIC = "nOffered"
MINUTES_METRIC = "tAcd"

EASTERN = ZoneInfo("America/New_York")
MAX_WORKERS = 8
CHUNK_SIZE = 50
MAX_RETRIES = 6
BASE_BACKOFF = 1.0
MAX_BACKOFF = 30.0

OUTPUT_DIR = get_output_dir(__file__)
DEFAULT_INPUT = get_input_dir(__file__) / "numberwang.txt"

_thread_local = threading.local()
_api_client = None


def authenticate():
    PureCloudPlatformClientV2.configuration.host = GENESYS_CONFIG.api_host
    try:
        client = PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
            GENESYS_CONFIG.client_id, GENESYS_CONFIG.client_secret
        )
    except ApiException as e:
        print(f"Authentication failed: {e}")
        sys.exit(1)
    return client


def _analytics_api():
    """One AnalyticsApi per worker thread."""
    api = getattr(_thread_local, "api", None)
    if api is None:
        api = PureCloudPlatformClientV2.AnalyticsApi(_api_client)
        _thread_local.api = api
    return api


def load_numbers(path):
    seen, numbers = set(), []
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        digits = "".join(ch for ch in line if ch.isdigit())
        if not digits:
            continue
        if len(digits) == 10:
            digits = "1" + digits
        if digits not in seen:
            seen.add(digits)
            numbers.append(digits)
    return numbers


def month_windows(count, include_current):
    """Return [(label, start_utc_iso, end_utc_iso)] oldest-first, Eastern boundaries."""
    now = datetime.now(EASTERN)
    y, m = now.year, now.month
    if not include_current:
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    months = []
    for _ in range(count):
        months.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    months.reverse()

    windows = []
    for y, m in months:
        start = datetime(y, m, 1, tzinfo=EASTERN)
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        end = datetime(ny, nm, 1, tzinfo=EASTERN)
        fmt = "%Y-%m-%dT%H:%M:%S.000Z"
        windows.append((
            f"{y}-{m:02d}",
            start.astimezone(timezone.utc).strftime(fmt),
            end.astimezone(timezone.utc).strftime(fmt),
        ))
    return windows


def query_chunk(label, start, end, chunk):
    """Aggregate query for one month and one chunk of numbers.
    Returns (label, {number_digits: (count, minutes)})."""
    body = PureCloudPlatformClientV2.ConversationAggregationQuery()
    body.interval = f"{start}/{end}"
    body.group_by = ["dnis"]
    body.metrics = [COUNT_METRIC, MINUTES_METRIC]

    clause = PureCloudPlatformClientV2.ConversationAggregateQueryClause()
    clause.type = "or"
    preds = []
    for n in chunk:
        p = PureCloudPlatformClientV2.ConversationAggregateQueryPredicate()
        p.type = "dimension"
        p.dimension = "dnis"
        p.operator = "matches"
        p.value = f"tel:+{n}"
        preds.append(p)
    clause.predicates = preds
    flt = PureCloudPlatformClientV2.ConversationAggregateQueryFilter()
    flt.type = "and"
    flt.clauses = [clause]
    body.filter = flt

    for attempt in range(MAX_RETRIES + 1):
        try:
            resp = _analytics_api().post_analytics_conversations_aggregates_query(body)
            break
        except ApiException as e:
            retryable = e.status in (429, 500, 502, 503, 504)
            if not retryable or attempt == MAX_RETRIES:
                raise
            wait = min(MAX_BACKOFF, BASE_BACKOFF * 2 ** attempt) + random.random()
            time.sleep(wait)

    out = {}
    for result in resp.results or []:
        group = result.group or {}
        if group.get("mediaType") not in (None, "voice"):
            continue
        digits = "".join(ch for ch in group.get("dnis", "") if ch.isdigit())
        count, ms = 0, 0.0
        for d in result.data or []:
            for metric in d.metrics or []:
                if metric.metric == COUNT_METRIC:
                    count += metric.stats.count or 0
                elif metric.metric == MINUTES_METRIC:
                    ms += metric.stats.sum or 0
        c0, m0 = out.get(digits, (0, 0.0))
        out[digits] = (c0 + count, m0 + ms)
    return label, out


def write_workbook(path, numbers, labels, results):
    wb = Workbook()
    ws = wb.active
    ws.title = "DNIS Monthly Usage"

    header = (
        ["DNIS"]
        + [f"{l} Calls" for l in labels]
        + ["Total Calls"]
        + [f"{l} Minutes" for l in labels]
        + ["Total Minutes"]
    )
    ws.append(header)
    head_fill = PatternFill("solid", fgColor="1F4E78")
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", wrap_text=True)

    n_months = len(labels)
    for n in numbers:
        counts = [results.get((l, n), (0, 0.0))[0] for l in labels]
        mins = [round(results.get((l, n), (0, 0.0))[1] / 60000.0, 2) for l in labels]
        ws.append([n] + counts + [sum(counts)] + mins + [round(sum(mins), 2)])

    for col in range(2, n_months + 3):
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            row[0].number_format = "#,##0"
    for col in range(n_months + 3, 2 * n_months + 4):
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            row[0].number_format = "#,##0.00"

    ws["A1"].alignment = Alignment(horizontal="left")
    for col in range(1, len(header) + 1):
        ws.column_dimensions[get_column_letter(col)].width = 16
    ws.column_dimensions["A"].width = 15
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    for row in ws.iter_rows(min_row=2, max_col=1):
        row[0].number_format = "@"

    wb.save(path)


def main():
    global _api_client
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", default=str(DEFAULT_INPUT))
    ap.add_argument("--output", default=None)
    ap.add_argument("--months", type=int, default=12)
    ap.add_argument("--include-current-month", action="store_true",
                    help="End with the current (partial) month instead of the last full month")
    ap.add_argument("--workers", type=int, default=MAX_WORKERS)
    ap.add_argument("--chunk-size", type=int, default=CHUNK_SIZE)
    args = ap.parse_args()

    numbers = load_numbers(args.input)
    if not numbers:
        print(f"No numbers found in {args.input}")
        sys.exit(1)
    windows = month_windows(args.months, args.include_current_month)
    labels = [w[0] for w in windows]
    chunks = [numbers[i:i + args.chunk_size] for i in range(0, len(numbers), args.chunk_size)]

    print(f"{len(numbers)} numbers, {len(labels)} months ({labels[0]} to {labels[-1]}), "
          f"{len(windows) * len(chunks)} queries, {args.workers} workers")
    print(f"Count metric: {COUNT_METRIC}; minutes metric: {MINUTES_METRIC}")

    _api_client = authenticate()
    wanted = set(numbers)
    results = {}
    errors = []
    total = len(windows) * len(chunks)
    done = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(query_chunk, label, start, end, chunk): (label, ci)
            for (label, start, end) in windows
            for ci, chunk in enumerate(chunks)
        }
        for fut in as_completed(futures):
            label, ci = futures[fut]
            done += 1
            try:
                _, data = fut.result()
                for digits, val in data.items():
                    if digits in wanted:
                        results[(label, digits)] = val
            except Exception as e:  # keep going; report at the end
                errors.append((label, ci, str(e)))
            if done % 10 == 0 or done == total:
                print(f"  {done}/{total} queries complete")

    if errors:
        print(f"\n{len(errors)} queries FAILED; output would be incomplete. First errors:")
        for label, ci, msg in errors[:5]:
            print(f"  {label} chunk {ci}: {msg[:200]}")
        sys.exit(1)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out = args.output or str(OUTPUT_DIR / f"dnis_monthly_usage_{datetime.now():%Y%m%d_%H%M%S}.xlsx")
    write_workbook(out, numbers, labels, results)
    active = len({n for (_, n) in results})
    print(f"\nWrote {out}\n{active} of {len(numbers)} numbers had activity.")


if __name__ == "__main__":
    main()
