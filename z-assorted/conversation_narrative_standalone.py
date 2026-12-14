"""
Genesys Cloud Conversation Narrative

Usage:
    python conversation_narrative_standalone.py (--connid ID | two of: --ani E164 --dnis E164 --date ISO8601) [--kvp] [--format xlsx|csv|txt] [--trace pcap|json] [--timeline] [--output FILE]

Specify a voice call using either:
a) --connid ID if you have the Genesys Conversation ID of the call
b) any two of --ani E164, --dnis E164, or --date ISO8601.  If date is not provided, the script 
   looks for all matching conversations in the past 30 days and writes info to stdout.  Re-run the script
   with the --connid for the correct interaction.
    
This prints a running, time-ordered narrative of what happened:
  - ANI (caller phone number) and DNIS (number dialed)
  - Each Architect flow involved (name, type, version, exit reason)
  - Each data table lookup performed (which table, which row)  [from flow execution data]
  - Queue(s) the call was sent to
  - User(s) who were alerted / answered the call
  - Transfers, including destination. Internal destinations (flow, queue, user) appear
    in the narrative in sequence, so every flow, data table, queue and person is shown.

With --kvp, participant data (attributes) is listed at the end of each flow.

With --trace pcap|json, the SIP trace is exported beside the report (.pcap, or _siptrace.json).

With --timeline, a timeline PNG is generated (embedded in the xlsx, or saved beside csv/txt).

With --output, a file path & name may be specified.  Otherwise, the files will be placed in z-output/z-assorted (or the current directory if this script is used outside the repo)
and named with the conversation ID.

Interactions older than ten calendar days have no flow execution or SIP trace data: --kvp and
--trace are ignored and the report says the data has EXPIRED.

Data sources:
    - Analytics conversation details (with attributes): participants, sessions, segments, flows
    - Architect flow instances (query + execution data job): data table lookups

This is the standalone version: a single file with no dependency on other scripts in the
repository. Setup:
    1. pip install -r requirements.txt
    2. Provide credentials, either as environment variables or in a .env file (next to this
       script or in the folder you run it from):
           GENESYS_ENV=prod                         # or dev (default: prod)
           PROD_GENESYS_CLOUD_CLIENT_ID=...         # DEV_... if GENESYS_ENV=dev
           PROD_GENESYS_CLOUD_CLIENT_SECRET=...
           PROD_GENESYS_CLOUD_ENVIRONMENT_HOST=https://api.usw2.pure.cloud   # optional

Requirements:
    - Python 3.9+
    - PureCloudPlatformClientV2 SDK, openpyxl, pillow, python-dotenv (optional), tzdata (Windows)
    - OAuth client with: analytics:conversationDetail:view, architect:flowInstance:view (or
      similar Architect execution-data permission), architect:datatable:view,
      routing:queue:view, directory:user:view
"""

import argparse
import csv
import gzip
import io
import json
import os
import re
import sys
import time
import traceback
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import PureCloudPlatformClientV2
from PureCloudPlatformClientV2.rest import ApiException
from PIL import Image, ImageDraw, ImageFont
from openpyxl import Workbook
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from zoneinfo import ZoneInfo


def _default_output_dir() -> Path:
    """z-output/<this script's folder name> beside the repo; falls back to the current directory."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "genesys_auth.py").exists():
            out = parent.parent / "z-output" / here.parent.name
            out.mkdir(parents=True, exist_ok=True)
            return out
    return Path.cwd()


def resolve_output_path(path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else _default_output_dir() / p

try:  # optional: lets credentials live in a .env file instead of real environment variables
    from dotenv import find_dotenv, load_dotenv
except ImportError:  # python-dotenv not installed: environment variables only
    load_dotenv = find_dotenv = None


# --------------------------------------------------------------------------- credentials
DEFAULT_API_HOST = "https://api.usw2.pure.cloud"


@dataclass(frozen=True)
class GenesysConfig:
    env: str
    client_id: str
    client_secret: str
    api_host: str


def load_genesys_config(*, echo_environment=True):
    """
    Load Genesys Cloud settings from environment variables (or a .env file, if python-dotenv
    is installed; it is searched for next to this script, then in the current directory).

    GENESYS_ENV                         'prod' (default) or 'dev'
    <PROD|DEV>_GENESYS_CLOUD_CLIENT_ID
    <PROD|DEV>_GENESYS_CLOUD_CLIENT_SECRET
    <PROD|DEV>_GENESYS_CLOUD_ENVIRONMENT_HOST   optional, default https://api.usw2.pure.cloud
    """
    if load_dotenv:
        load_dotenv(find_dotenv())  # walks up from this script's folder
        load_dotenv(find_dotenv(usecwd=True))  # then from the current directory (never overrides)

    env = os.environ.get("GENESYS_ENV", "prod")
    if env.lower() not in ("dev", "prod"):
        print(f"ERROR: GENESYS_ENV must be 'dev' or 'prod', got '{env}'")
        sys.exit(1)

    prefix = env.upper()
    client_id = os.environ.get(f"{prefix}_GENESYS_CLOUD_CLIENT_ID")
    client_secret = os.environ.get(f"{prefix}_GENESYS_CLOUD_CLIENT_SECRET")
    api_host = os.environ.get(f"{prefix}_GENESYS_CLOUD_ENVIRONMENT_HOST", DEFAULT_API_HOST)

    for value, name in ((client_id, "CLIENT_ID"), (client_secret, "CLIENT_SECRET"),
                        (api_host, "ENVIRONMENT_HOST")):
        if not value:
            print(f"ERROR: {prefix}_GENESYS_CLOUD_{name} not found in environment"
                  + (" or .env file" if load_dotenv else " (python-dotenv not installed, so no .env is read)"))
            sys.exit(1)

    if echo_environment:
        print(f"Using Genesys Cloud environment: {prefix}")
    return GenesysConfig(env=env, client_id=client_id, client_secret=client_secret, api_host=api_host)


UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
FLOW_PURPOSES = {"ivr", "workflow"}
EPOCH = datetime.min.replace(tzinfo=timezone.utc)


_log_buffer = []      # status lines held back until we know the conversation is supported
_log_buffering = True
_silent_exit = False  # set for unsupported media: exit with no output at all
SILENT_MEDIA = {"email", "chat", "message"}  # no results for these


def log(msg):
    """Status chatter goes to stderr so stdout stays a clean narrative."""
    if _log_buffering:
        _log_buffer.append(msg)
    else:
        print(msg, file=sys.stderr)


def release_log():
    """Stop buffering and emit everything held so far."""
    global _log_buffering
    _log_buffering = False
    for m in _log_buffer:
        print(m, file=sys.stderr)
    _log_buffer.clear()


def detect_media(conv):
    """Return 'voice', else the first silent-exit media type present, else the first type found."""
    types = {s.media_type for p in conv.participants or [] for s in p.sessions or [] if s.media_type}
    for preferred in ("voice",) + tuple(sorted(SILENT_MEDIA)):
        if preferred in types:
            return preferred
    return next(iter(sorted(types)), None)


# --------------------------------------------------------------------------- helpers
def to_dt(value):
    """Normalise SDK datetimes / ISO strings to aware UTC datetimes (or None)."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


CHICAGO = ZoneInfo("America/Chicago")
EXPIRED_NOTE = "Flow execution and SIP Trace data has EXPIRED"


def fmt_dt(dt):
    """ISO 8601 in Chicago time, e.g. 2026-11-23T18:34:37.376-06:00"""
    return dt.astimezone(CHICAGO).isoformat(timespec="milliseconds") if dt else ""


def authenticate(config):
    PureCloudPlatformClientV2.configuration.host = config.api_host
    try:
        return PureCloudPlatformClientV2.api_client.ApiClient().get_client_credentials_token(
            config.client_id, config.client_secret
        )
    except Exception as e:  # noqa: BLE001
        log(f"Authentication failed: {e}")
        sys.exit(1)


class Names:
    """Cached id -> display-name lookups."""

    def __init__(self, api_client):
        self.routing = PureCloudPlatformClientV2.RoutingApi(api_client)
        self.users = PureCloudPlatformClientV2.UsersApi(api_client)
        self.architect = PureCloudPlatformClientV2.ArchitectApi(api_client)
        self.cache = {}

    def _get(self, kind, key, fn):
        if not key:
            return None
        if (kind, key) not in self.cache:
            try:
                self.cache[(kind, key)] = fn(key)
            except Exception:  # noqa: BLE001 - deleted/forbidden: fall back to id
                self.cache[(kind, key)] = None
        return self.cache[(kind, key)]

    def queue(self, queue_id):
        name = self._get("queue", queue_id, lambda i: self.routing.get_routing_queue(i).name)
        return name or (queue_id or "unknown queue")

    def user(self, user_id):
        name = self._get("user", user_id, lambda i: self.users.get_user(i).name)
        return name or (user_id or "unknown user")

    def wrapup(self, code_id):
        name = self._get("wrapup", code_id, lambda i: self.routing.get_routing_wrapupcode(i).name)
        return name or code_id

    def table(self, table_id):
        name = self._get("table", table_id, lambda i: self.architect.get_flows_datatable(i).name)
        return name


# --------------------------------------------------------------------------- data fetch
def fetch_conversation(api_client, conversation_id):
    """Get conversation details WITH participant attributes."""
    analytics = PureCloudPlatformClientV2.AnalyticsApi(api_client)
    try:
        base = analytics.get_analytics_conversation_details(conversation_id)
    except ApiException as e:
        log(f"Conversation lookup failed ({e.status}): {e.reason}")
        sys.exit(1)

    start = to_dt(base.conversation_start) or datetime.now(timezone.utc) - timedelta(days=1)
    end = to_dt(base.conversation_end) or datetime.now(timezone.utc)
    interval = f"{(start - timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%S.000Z')}/" \
               f"{(end + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%S.000Z')}"

    body = PureCloudPlatformClientV2.ConversationQuery()
    body.interval = interval
    pred = PureCloudPlatformClientV2.ConversationDetailQueryPredicate()
    pred.type = "dimension"
    pred.dimension = "conversationId"
    pred.operator = "matches"
    pred.value = conversation_id
    flt = PureCloudPlatformClientV2.ConversationDetailQueryFilter()
    flt.type = "and"
    flt.predicates = [pred]
    body.conversation_filters = [flt]
    try:
        resp = analytics.post_analytics_conversations_details_query(body)
        if resp.conversations:
            return resp.conversations[0]
        log("Warning: details query returned no conversation; participant data unavailable "
            "(is the interval/permission right? index may lag for very recent calls).")
    except ApiException as e:
        log(f"Warning: could not fetch participant attributes ({e.status} {e.reason}): "
            f"{str(e.body)[:300]}")
    return base  # no attributes available


E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
DEFAULT_SEARCH_DAYS = 10
MAX_QUERY_DAYS = 7  # the analytics details query rejects intervals longer than this


def parse_search_date(text):
    """
    ISO 8601 -> (start, end) UTC search window.
      date only (2026-03-05)      -> that whole America/Chicago calendar day
      date and time (...T14:30)   -> one hour either side of that moment
    A time with no UTC offset is read as America/Chicago.
    """
    t = text.strip()
    try:
        if len(t) == 10:
            day = datetime.fromisoformat(t).replace(tzinfo=CHICAGO)
            return (day.astimezone(timezone.utc), (day + timedelta(days=1)).astimezone(timezone.utc))
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"'{text}' is not an ISO 8601 date or date-time")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CHICAGO)
    dt = dt.astimezone(timezone.utc)
    return dt - timedelta(hours=1), dt + timedelta(hours=1)


def find_conversation_ids(api_client, ani, dnis, window):
    """Search analytics for conversations matching ANI and/or DNIS inside window=(start, end)."""
    analytics = PureCloudPlatformClientV2.AnalyticsApi(api_client)
    preds = []
    for dim, val in (("ani", ani), ("dnis", dnis)):
        if val:
            p = PureCloudPlatformClientV2.SegmentDetailQueryPredicate()
            p.type, p.dimension, p.operator, p.value = "dimension", dim, "matches", f"tel:{val}"
            preds.append(p)
    flt = PureCloudPlatformClientV2.SegmentDetailQueryFilter()
    flt.type = "and"
    flt.predicates = preds

    now = datetime.now(timezone.utc)
    start, end = window
    end = min(end, now)
    fmt = "%Y-%m-%dT%H:%M:%S.000Z"
    found = {}
    cursor = start
    while cursor < end:
        chunk_end = min(cursor + timedelta(days=MAX_QUERY_DAYS), end)
        page = 1
        while True:
            body = PureCloudPlatformClientV2.ConversationQuery()
            body.interval = f"{cursor.strftime(fmt)}/{chunk_end.strftime(fmt)}"
            body.segment_filters = [flt]
            body.paging = PureCloudPlatformClientV2.PagingSpec()
            body.paging.page_size, body.paging.page_number = 100, page
            try:
                resp = analytics.post_analytics_conversations_details_query(body)
            except ApiException as e:
                log(f"Conversation search failed ({e.status} {e.reason}): {str(e.body)[:300]}")
                sys.exit(1)
            convs = resp.conversations or []
            for c in convs:
                found[c.conversation_id] = to_dt(c.conversation_start)
            if len(convs) < 100:
                break
            page += 1
        cursor = chunk_end
    return sorted(((when, cid) for cid, when in found.items()), key=lambda m: m[0] or EPOCH)


def fetch_flow_instances(api_client, conversation_id):
    """Return [(FlowExecutionDataQueryResult, execution_json_or_None)]."""
    arch = PureCloudPlatformClientV2.ArchitectApi(api_client)
    item = PureCloudPlatformClientV2.CriteriaItem()
    item.key, item.operator, item.value = "ConversationId", "eq", conversation_id
    group = PureCloudPlatformClientV2.CriteriaGroup()
    group.criteria = item
    query = PureCloudPlatformClientV2.CriteriaQuery()
    query.query = [group]
    try:
        instances = arch.post_flows_instances_query(query).entities or []
    except ApiException as e:
        log(f"Warning: flow instance query failed ({e.status}): data table lookups unavailable.")
        return []
    if not instances:
        return []

    req = PureCloudPlatformClientV2.ExecutionDataRequest()
    req.ids = [i.id for i in instances]
    downloads = {}
    try:
        job = arch.post_flows_instances_jobs(req)
        for _ in range(60):
            job = arch.get_flows_instances_job(job.id)
            if str(job.job_state).lower() not in ("pending", "processing", "running", "queued", "created"):
                break
            time.sleep(1)
        for ent in job.entities or []:
            if not ent.failed and ent.download_uri:
                downloads[ent.id] = ent.download_uri
    except ApiException as e:
        log(f"Warning: flow execution data job failed ({e.status}): data table lookups unavailable.")

    out = []
    for inst in instances:
        data = None
        if inst.id in downloads:
            try:
                with urllib.request.urlopen(downloads[inst.id], timeout=60) as r:
                    raw = r.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                data = json.loads(raw)
            except Exception as e:  # noqa: BLE001
                log(f"Warning: could not download execution data for {inst.id}: {e}")
        out.append((inst, data))
    return out


# --------------------------------------------------------------------------- execution data parsing
def short(v, limit=120):
    s = v if isinstance(v, str) else json.dumps(v, default=str)
    return s if len(s) <= limit else s[: limit - 3] + "..."


def parse_execution(data, show_kvp):
    """
    Walk a flow execution-data document.

    Returns (events, attr_events):
      events      - [(datetime, depth, text)] for data table lookups, common modules, data actions
                    and transfer actions
      attr_events - [(datetime, {name: value})] from every Set Participant Data action
    Items look like {"actionDataTableLookup": {...}}; common modules nest a further "execution" list.
    """
    events, attr_events = [], []
    root = data.get("flow", data) if isinstance(data, dict) else {}

    def walk(items, depth):
        for item in items or []:
            if not isinstance(item, dict) or len(item) != 1:
                continue
            kind, v = next(iter(item.items()))
            if not isinstance(v, dict):
                continue
            when = to_dt(v.get("dateTime"))
            inp, out = v.get("inputData") or {}, v.get("outputData") or {}
            name = v.get("actionName", "")

            if kind == "actionDataTableLookup":
                path = (v.get("outputPathId") or "").strip("_") or "?"
                text = (f"DATA TABLE LOOKUP '{name}': table '{inp.get('dataTableName') or inp.get('dataTableId')}'"
                        f", row key '{inp.get('lookupValue')}' -> {path}")
                found = {o["outputName"]: o["value"] for o in out.get("foundOutputs") or []
                         if o.get("value") not in (None, "")}
                if found and show_kvp:
                    text += "\n" + "\n".join(f"      {k} = {short(x)}" for k, x in found.items())
                elif found:
                    text += f"  ({len(found)} non-empty column(s); use --kvp to list)"
                events.append((when, depth, text))
            elif kind == "actionCallCommonModule":
                cm = inp.get("commonModule") or {}
                label = f"'{cm.get('flowName')}' (common module, v{cm.get('flowVersion')})"
                events.append((when, depth, f"COMMON MODULE START {label}"))
                nested = v.get("execution") or []
                walk(nested, depth + 1)
                end = next((to_dt(n["endedCommonModule"].get("dateTime")) for n in nested
                            if isinstance(n, dict) and "endedCommonModule" in n), when)
                events.append((end, depth, f"COMMON MODULE END   {label}"))
            elif kind == "actionSetParticipantData":
                attrs = {a["inputName"]: a.get("value") for a in inp.get("attributes") or []
                         if "inputName" in a}
                if attrs:
                    attr_events.append((when, attrs))
            elif kind == "actionCallData":
                events.append((when, depth, f"DATA ACTION '{name}': {inp.get('actionName')} "
                                            f"({inp.get('categoryName')}) -> "
                                            f"{(v.get('outputPathId') or '?').strip('_')}"))
            elif kind.startswith("actionTransfer"):
                target = (inp.get("targetQueue") or inp.get("targetFlow") or inp.get("targetUser")
                          or inp.get("targetNumber") or inp.get("phoneNumber") or inp.get("destination"))
                tname = target.get("name") if isinstance(target, dict) else target
                events.append((when, depth, f"FLOW TRANSFER ACTION '{name}' ({kind[6:]}) -> "
                                            f"{tname if tname else short(inp)}"))
            elif "execution" in v:  # other containers
                walk(v["execution"], depth + 1)

    walk(root.get("execution"), 0)
    return events, attr_events


# --------------------------------------------------------------------------- narrative
class Timeline:
    def __init__(self):
        self.rows = []

    def add(self, when, text, indent=0, extra=None):
        self.rows.append((when or EPOCH, len(self.rows), indent, text, extra or {}))

    def entries(self):
        """[(datetime-or-None, indent, text, extra)] in time order."""
        return [(w if w != EPOCH else None, i, t, x)
                for w, _, i, t, x in sorted(self.rows, key=lambda r: (r[0], r[1]))]

    def render(self):
        lines = []
        for when, indent, text, _ in self.entries():
            stamp = fmt_dt(when).ljust(29)
            first, *rest = text.split("\n")
            lines.append(f"{stamp}  {'    ' * indent}{first}")
            lines += [f"{' ' * 29}  {'    ' * indent}  {r.strip()}" for r in rest]
        return lines


CATEGORIES = ["CALL START", "CALL END", "MEDIA QUALITY", "FLOW START", "FLOW END", "DATA TABLE LOOKUP",
              "COMMON MODULE START", "COMMON MODULE END", "DATA ACTION", "FLOW TRANSFER ACTION",
              "QUEUE", "AGENT", "TRANSFER", "WRAP-UP", "EXTERNAL", "PCAP", "Participant data"]


HEADER = ["Timestamp (America/Chicago)", "Level", "Category", "Event", "Details", "MOS"]


def table_rows(tl):
    """Tabular form shared by xlsx and csv: [timestamp, level, category, event, details, mos]."""
    rows = []
    for when, indent, text, extra in tl.entries():
        first, *rest = text.split("\n")
        cat = next((c for c in CATEGORIES if first.startswith(c)), "NOTE")
        event = first[len(cat):].lstrip() if cat != "NOTE" else first
        if cat == "Participant data":
            cat, event = "PARTICIPANT DATA", first
        rows.append([fmt_dt(when), indent, cat, event, "\n".join(r.strip() for r in rest),
                     extra.get("mos")])
    return rows


def export_csv(tl, path):
    # utf-8-sig so Excel opens it with the right encoding
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for r in table_rows(tl):
            r[5] = "" if r[5] is None else f"{r[5]:.2f}"
            w.writerow(r)


def export_txt(tl, path, conversation_id, expired=False):
    head = [f"Conversation {conversation_id}"] + ([EXPIRED_NOTE] if expired else [])
    text = "\n".join([*head, "=" * 100, *tl.render()])
    Path(path).write_text(text + "\n", encoding="utf-8")


def export_xlsx(tl, path, conversation_id, timeline_png=None, conversation_url=None, expired=False):
    """
    Write the narrative to an .xlsx: Timestamp | Level | Category | Event | Details | MOS.
    Layout: row 1 = timeline picture (only when --timeline produced one), then
    'Conversation ID >>>' + hyperlinked id, an optional EXPIRED line, the column headers, the data.
    Without a picture there is no blank picture row, so the sheet starts at the ID line.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "Narrative"
    header = HEADER
    pic_row = 1 if timeline_png else 0
    if pic_row:
        ws.append([])  # row 1 holds the picture (added below once column widths are known)
    id_row = pic_row + 1
    ws.append(["Conversation ID >>>", conversation_id])
    ws.cell(id_row, 1).font = Font(bold=True, color="FF0000")
    ws.cell(id_row, 1).alignment = Alignment(horizontal="right")
    link = ws.cell(id_row, 2)
    link.alignment = Alignment(horizontal="left")
    if conversation_url:
        link.hyperlink = conversation_url
        link.font = Font(color="0563C1", underline="single")
    if expired:
        ws.append([EXPIRED_NOTE])
        ws.cell(id_row + 1, 1).font = Font(bold=True, color="FF0000")
    hdr = id_row + (2 if expired else 1)
    ws.append(header)
    for c in ws[hdr]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="305496")
        c.alignment = Alignment(vertical="center")

    for r in table_rows(tl):
        indent = r[1]
        ws.append(r)
        row = ws.max_row
        ws.cell(row, 6).number_format = "0.00"
        ws.cell(row, 6).alignment = Alignment(vertical="top")
        ws.cell(row, 4).alignment = Alignment(indent=indent, wrap_text=True, vertical="top")
        ws.cell(row, 5).alignment = Alignment(wrap_text=True, vertical="top")
        for col in (1, 2, 3):
            ws.cell(row, col).alignment = Alignment(vertical="top")

    # Size columns to content (wrapped text columns capped so the sheet stays readable)
    caps = {1: 32, 2: 7, 3: 24, 4: 90, 5: 80, 6: 8}
    for col, cap in caps.items():
        longest = max((len(line) + (2 * ws.cell(r, 4).alignment.indent if col == 4 else 0)
                       for r in range(1, ws.max_row + 1)
                       for line in str(ws.cell(r, col).value or "").split("\n")), default=8)
        ws.column_dimensions[get_column_letter(col)].width = min(max(longest + 2, len(header[col - 1]) + 2), cap)
    if timeline_png:
        # Fit the picture to the full width of the occupied columns (A..last header column),
        # keeping its aspect ratio. Excel column width w (chars) is about w*7+5 pixels.
        cols_px = sum(int(ws.column_dimensions[get_column_letter(c)].width * 7 + 5)
                      for c in range(1, len(header) + 1))
        try:
            pic = XLImage(io.BytesIO(timeline_png))
            # never wider than the columns; never taller than an Excel row allows (409 pt ~ 545 px)
            scale = min(cols_px / pic.width, 540 / pic.height)
            pic.width, pic.height = int(pic.width * scale), int(pic.height * scale)
            ws.add_image(pic, "A1")
            ws.row_dimensions[1].height = pic.height * 0.75 + 4  # px -> points
        except Exception as e:  # noqa: BLE001 - a bad picture must not cost the whole workbook
            log(f"Timeline could not be embedded in the xlsx: {e}")
            timeline_png = None  # leaves an ordinary blank first row, and re-enables the freeze below
    if not timeline_png:  # freezing below a tall picture row would hog the screen
        ws.freeze_panes = f"A{hdr + 1}"
    ws.auto_filter.ref = f"A{hdr}:{get_column_letter(len(header))}{ws.max_row}"
    wb.properties.title = f"Conversation {conversation_id}"
    wb.save(path)


def session_bounds(session):
    starts = [to_dt(s.segment_start) for s in (session.segments or []) if s.segment_start]
    ends = [to_dt(s.segment_end) for s in (session.segments or []) if s.segment_end]
    return (min(starts) if starts else None), (max(ends) if ends else None)


def participant_start(p):
    starts = [session_bounds(s)[0] for s in (p.sessions or [])]
    starts = [s for s in starts if s]
    return min(starts) if starts else EPOCH


def fmt_kvp(attrs, indent, how=""):
    pad = "    " * indent
    if not attrs:
        return [f"{pad}Participant data: (none) [{how}]"]
    lines = [f"{pad}Participant data ({len(attrs)} item(s)) [{how}]:"]
    lines += [f"{pad}  {k} = {v}" for k, v in sorted(attrs.items())]
    return lines


def describe_destination(conv, names, after, exclude_ids):
    """Describe the first non-customer participant that appears after a transfer."""
    best = None
    for p in conv.participants or []:
        if p.participant_id in exclude_ids or p.purpose in ("customer",):
            continue
        st = participant_start(p)
        if st != EPOCH and st >= after - timedelta(seconds=1) and (best is None or st < best[0]):
            best = (st, p)
    if not best:
        return "destination not recorded"
    p = best[1]
    sess = (p.sessions or [None])[0]
    seg_queue = next((sg.queue_id for s in p.sessions or [] for sg in s.segments or [] if sg.queue_id), None)
    if p.purpose == "external":
        return f"external number {getattr(sess, 'address_other', None) or getattr(sess, 'dnis', None) or '?'}"
    if p.purpose in FLOW_PURPOSES:
        flow = getattr(sess, "flow", None)
        return f"flow '{flow.flow_name}'" if flow and flow.flow_name else "a flow"
    if p.purpose == "acd":
        return f"queue {names.queue(seg_queue)}"
    if p.purpose in ("agent", "user"):
        return f"user {names.user(p.user_id)}" + (f" via queue {names.queue(seg_queue)}" if seg_queue else "")
    return f"{p.purpose} {p.participant_name or ''}".strip()


def build_narrative(conv, instances, names, show_kvp):
    tl = Timeline()
    participants = sorted(conv.participants or [], key=participant_start)
    conv_start = to_dt(conv.conversation_start)

    # --- caller / dialed number
    ani = dnis = None
    for p in participants:
        if p.purpose in ("customer", "external"):
            for s in p.sessions or []:
                if s.media_type == "voice" and (s.ani or s.dnis):
                    ani, dnis = ani or s.ani, dnis or s.dnis
        if ani and dnis:
            break
    strip = lambda n: re.sub(r"^(tel|sip):", "", n) if n else n  # noqa: E731
    tl.add(conv_start, f"CALL START  direction={conv.originating_direction}  "
                       f"ANI (caller)={strip(ani) or 'unknown'}  DNIS (dialed)={strip(dnis) or 'unknown'}")

    # --- match flow instances to flow sessions
    unused = list(instances)

    def claim_instance(flow_id, start):
        cands = [t for t in unused if t[0].flow_id == flow_id]
        if not cands:
            return None
        pick = min(cands, key=lambda t: abs(((to_dt(t[0].start_date_time) or start or EPOCH) -
                                             (start or EPOCH)).total_seconds()))
        unused.remove(pick)
        return pick

    parsed = {}
    all_attr_events = []
    for inst, data in instances:
        if data is not None:
            parsed[inst.id] = parse_execution(data, show_kvp)
            all_attr_events.extend(parsed[inst.id][1])
    all_attr_events.sort(key=lambda e: e[0] or EPOCH)

    def emit_lookups(inst_tuple, fallback_time):
        inst, data = inst_tuple
        if inst.id not in parsed:
            tl.add(fallback_time, "(no execution data available for this flow run - data table "
                                  "lookups unknown; execution data logging may be disabled)", 2)
            return
        events, _ = parsed[inst.id]
        for when, depth, text in events:
            tl.add(when or fallback_time, text, 2 + depth)
        if not any("DATA TABLE LOOKUP" in t for _, _, t in events):
            tl.add(fallback_time, "(no data table lookups in this flow run)", 2)

    def snapshot(upto, fallback_attrs):
        """Participant data as of `upto`, rebuilt from Set Participant Data actions of all flows."""
        if not all_attr_events:
            return fallback_attrs, "final values from analytics (no execution data)"
        state = {}
        for when, attrs in all_attr_events:
            if when and upto and when <= upto:
                state.update(attrs)
        return state, "as of flow end, from Set Participant Data actions"

    # --- walk participants
    for p in participants:
        attrs = dict(getattr(p, "attributes", None) or {})
        for s in p.sessions or []:
            s_start, s_end = session_bounds(s)
            flow = getattr(s, "flow", None)

            if p.purpose == "acd":
                # Queue entry first; an ACD participant may ALSO carry an in-queue flow.
                qid = next((sg.queue_id for sg in s.segments or [] if sg.queue_id), None)
                tl.add(s_start, f"QUEUE       entered {names.queue(qid)}", 1)

            if flow and (p.purpose in FLOW_PURPOSES or flow.flow_id):
                label = f"'{flow.flow_name}' (type={flow.flow_type}, v{flow.flow_version})"
                tl.add(s_start, f"FLOW START  {label}  entry={flow.entry_type or flow.entry_reason or '?'}", 1)
                inst = claim_instance(flow.flow_id, s_start)
                if inst:
                    emit_lookups(inst, s_start)
                else:
                    tl.add(s_start, "(no flow execution data found for this run - lookups unknown; "
                                    "execution logging may be off for this flow)", 2)
                end_bits = [f"exit={flow.exit_reason}"] if flow.exit_reason else []
                if flow.transfer_type or flow.transfer_target_name or flow.transfer_target_address:
                    end_bits.append(f"TRANSFER type={flow.transfer_type} -> "
                                    f"{flow.transfer_target_name or flow.transfer_target_address or '?'}")
                tl.add(s_end, f"FLOW END    {label}  " + "  ".join(end_bits), 1)
                if show_kvp:
                    snap, how = snapshot(s_end, attrs)
                    tl.add(s_end, "\n".join(fmt_kvp(snap, 0, how)), 2)
                continue

            if p.purpose == "acd":
                continue

            if p.purpose in ("agent", "user"):
                who = names.user(p.user_id)
                for sg in s.segments or []:
                    st, en = to_dt(sg.segment_start), to_dt(sg.segment_end)
                    q = f" (queue {names.queue(sg.queue_id)})" if sg.queue_id else ""
                    if sg.segment_type == "alert":
                        tl.add(st, f"AGENT       alerting {who}{q}", 1)
                    elif sg.segment_type == "interact":
                        tl.add(st, f"AGENT       call connected to {who}{q}", 1)
                        if sg.disconnect_type == "transfer":
                            dest = describe_destination(conv, names, en or st, {p.participant_id})
                            tl.add(en, f"TRANSFER    {who} transferred the call -> {dest}", 1)
                        elif en:
                            tl.add(en, f"AGENT       {who} ended interaction "
                                       f"(disconnect={sg.disconnect_type or '?'})", 1)
                    elif sg.segment_type == "wrapup" and sg.wrap_up_code:
                        tl.add(en, f"WRAP-UP     {who} wrap-up code {names.wrapup(sg.wrap_up_code)}", 1)
                continue

            if p.purpose == "external":
                num = s.address_other or s.dnis or s.ani or "?"
                tl.add(s_start, f"EXTERNAL    external party {num} joined "
                                f"(direction={s.direction}) - external transfer/consult destination", 1)
                tl.add(s_end, f"EXTERNAL    external party {num} disconnected "
                              f"(disconnect={next((sg.disconnect_type for sg in s.segments or [] if sg.disconnect_type), '?')})", 1)

    # Flow runs that analytics didn't show as sessions (e.g. in-queue / workflow flows)
    for inst, data in unused:
        label = f"'{inst.flow_name}' (type={inst.flow_type}, v{inst.flow_version})"
        st, en = to_dt(inst.start_date_time), to_dt(inst.end_date_time)
        tl.add(st, f"FLOW START  {label}  (from flow instance data)", 1)
        emit_lookups((inst, data), st)
        tl.add(en, f"FLOW END    {label}", 1)
        if show_kvp:
            snap, how = snapshot(en, {})
            tl.add(en, "\n".join(fmt_kvp(snap, 0, how)), 2)

    # --- media quality (MOS). Genesys reports MOS as timestamped endpoint-stat samples per session,
    # not per segment, so each sample is mapped to the segment whose time window contains it.
    def leg_label(p):
        if p.purpose == "customer":
            return "caller leg"
        if p.purpose in ("agent", "user"):
            return f"agent {names.user(p.user_id)}"
        return f"{p.purpose} '{p.participant_name or ''}'".replace(" ''", "")

    # Samples after the caller disconnects (CALL END) are wrap-up time, so they are omitted.
    call_ends = [session_bounds(s)[1] for p in participants if p.purpose == "customer"
                 for s in p.sessions or []]
    call_end = max((c for c in call_ends if c), default=None)

    for p in participants:
        for s in p.sessions or []:
            segs = [sg for sg in s.segments or [] if sg.segment_start and sg.segment_end]
            for st in s.media_endpoint_stats or []:
                when = to_dt(st.event_time)
                if call_end and when and when > call_end:
                    continue
                seg = next((sg.segment_type for sg in segs
                            if sg.segment_type != "system" and to_dt(sg.segment_start) <= when <= to_dt(sg.segment_end)),
                           None) if when else None
                bits = []
                if st.min_mos is not None:
                    bits.append(f"MOS {st.min_mos:.2f}")
                if st.max_latency_ms is not None:
                    bits.append(f"max latency {st.max_latency_ms} ms")
                if st.received_packets is not None:
                    bits.append(f"rx {st.received_packets} pkts")
                if st.discarded_packets:
                    bits.append(f"discarded {st.discarded_packets}")
                if st.codecs:
                    bits.append("codec " + "/".join(st.codecs))
                tl.add(when, f"MEDIA QUALITY {leg_label(p)}" + (f" [{seg} segment]" if seg else "")
                       + ": " + ", ".join(bits), 1,
                       {"mos": st.min_mos})
    if getattr(conv, "media_stats_min_conversation_mos", None) is not None:
        tl.add(to_dt(conv.conversation_end) or conv_start,
               f"MEDIA QUALITY conversation minimum: MOS {conv.media_stats_min_conversation_mos:.2f}", 0,
               {"mos": conv.media_stats_min_conversation_mos})

    # --- customer disconnect / end
    for p in participants:
        if p.purpose == "customer":
            for s in p.sessions or []:
                _, en = session_bounds(s)
                dc = next((sg.disconnect_type for sg in s.segments or [] if sg.disconnect_type), None)
                tl.add(en, f"CALL END    caller disconnected (disconnect={dc or '?'})")
    return tl


SEGMENT_COLORS = {
    "interact": "#3a8a26", "wrapup": "#7a5208", "ivr": "#8fa8f0", "alert": "#f0a830",
    "hold": "#c0504d", "delay": "#aaaaaa", "dialing": "#6aa5c8", "contacting": "#6aa5c8",
}
DEFAULT_SEGMENT_COLOR = "#8888bb"


def _font(size, bold=False):
    for name in (("arialbd.ttf", "DejaVuSans-Bold.ttf") if bold else ("arial.ttf", "DejaVuSans.ttf")):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size)
    except TypeError:  # very old Pillow
        return ImageFont.load_default()


def export_timeline_png(conv, names, path, conversation_id):
    """Draw a Genesys-style 'Conversation Timeline': one lane per participant, one bar per segment."""
    lanes = []  # (label_lines, [(start, end, type)])
    for p in sorted(conv.participants or [], key=participant_start):
        bars = [(to_dt(sg.segment_start), to_dt(sg.segment_end), sg.segment_type or "")
                for s in p.sessions or [] for sg in s.segments or []
                if sg.segment_start and sg.segment_end and sg.segment_type != "system"]
        if not bars:
            continue
        sess = (p.sessions or [None])[0]
        qid = next((sg.queue_id for s in p.sessions or [] for sg in s.segments or [] if sg.queue_id), None)
        if p.purpose == "customer":
            head, name = "Customer", p.participant_name or re.sub(r"^(tel|sip):", "", sess.ani or "")
        elif p.purpose in ("agent", "user"):
            head, name = "Agent", names.user(p.user_id)
        elif p.purpose == "acd":
            head, name = "ACD", (names.queue(qid) if qid else p.participant_name)
        elif p.purpose == "ivr":
            head, name = "IVR", p.participant_name or (sess.flow.flow_name if sess and sess.flow else "")
        else:
            head, name = p.purpose.title(), p.participant_name or ""
        lanes.append(([l for l in (head, name, {"voice": "Call"}.get(sess.media_type, (sess.media_type or "call").title()) if sess else "")
                      if l], bars))
    if not lanes:
        raise ValueError("no segments to draw")

    all_t = [t for _, bars in lanes for b in bars for t in b[:2]]
    t0, t1 = min(all_t), max(all_t)
    span = max((t1 - t0).total_seconds(), 1.0)

    W, LABEL_W, PAD_R, TOP, LANE_H, AXIS_H = 1800, 300, 12, 46, 66, 64
    plot_l, plot_r = LABEL_W + 12, W - PAD_R - 12
    H = TOP + LANE_H * len(lanes) + AXIS_H
    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    f_title, f_head, f_lbl, f_bar, f_tick = _font(20), _font(13, True), _font(13), _font(13, True), _font(13)

    def x_of(t):
        return plot_l + (t - t0).total_seconds() / span * (plot_r - plot_l)

    d.text((10, 10), "Conversation Timeline", font=f_title, fill="#222222")
    d.text((W - 10 - d.textlength(conversation_id, font=f_lbl), 14), conversation_id, font=f_lbl, fill="#666666")
    grid_bot = TOP + LANE_H * len(lanes)
    d.rectangle([10, TOP, W - PAD_R, grid_bot + AXIS_H - 8], outline="#888888")

    # time ticks aligned to Chicago wall-clock
    local0 = t0.astimezone(CHICAGO).replace(tzinfo=None)
    epoch = datetime(1970, 1, 1)
    sec0 = (local0 - epoch).total_seconds()
    step = next((s for s in (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 21600, 43200)
                 if span / s <= 14), 86400)
    tick = (int(sec0 // step) + 1) * step if sec0 % step else sec0
    while tick <= sec0 + span:
        x = plot_l + (tick - sec0) / span * (plot_r - plot_l)
        d.line([x, TOP, x, grid_bot + 10], fill="#dddddd")
        lbl = (epoch + timedelta(seconds=tick)).strftime("%H:%M:%S" if step < 60 else "%H:%M")
        d.text((x + 3, grid_bot + 14), lbl, font=f_tick, fill="#222222")
        tick += step
    d.text((plot_l - 10, grid_bot + 38), f"{local0:%a, %B} {local0.day}  (America/Chicago)",
           font=f_tick, fill="#222222")

    for i, (label, bars) in enumerate(lanes):
        y0 = TOP + i * LANE_H
        d.line([10, y0, W - PAD_R, y0], fill="#888888")
        line_h = 18
        ty = y0 + (LANE_H - line_h * len(label)) / 2
        for j, text in enumerate(label):
            font = f_head if j == 0 else f_lbl
            d.text(((10 + LABEL_W) / 2 - d.textlength(text, font=font) / 2, ty + j * line_h), text,
                   font=font, fill="#222222" if j < 2 else "#3050a0")
        for s, e, typ in bars:
            xa, xb = x_of(s), max(x_of(e), x_of(s) + 3)
            ya, yb = y0 + LANE_H / 2 - 15, y0 + LANE_H / 2 + 15
            d.rectangle([xa, ya, xb, yb], fill=SEGMENT_COLORS.get(typ, DEFAULT_SEGMENT_COLOR))
            text = typ.title()
            if d.textlength(text, font=f_bar) + 10 < xb - xa:
                d.text((xa + 6, y0 + LANE_H / 2 - 8), text, font=f_bar, fill="white")
            elif xb - xa > 30:  # truncate like the Genesys UI does
                while text and d.textlength(text, font=f_bar) + 8 > xb - xa:
                    text = text[:-1]
                d.text((xa + 5, y0 + LANE_H / 2 - 8), text, font=f_bar, fill="white")
    if hasattr(path, "write"):  # file-like (used to embed in xlsx)
        img.save(path, format="PNG")
    else:
        img.save(path)


def download_pcap(api_client, conv, conversation_id, folder):
    """Request the SIP trace pcap for the conversation and save it as <conversation_id>.pcap."""
    telephony = PureCloudPlatformClientV2.TelephonyApi(api_client)
    start = to_dt(conv.conversation_start) or datetime.now(timezone.utc) - timedelta(days=1)
    end = to_dt(conv.conversation_end) or datetime.now(timezone.utc)
    req = PureCloudPlatformClientV2.SIPSearchPublicRequest()
    req.conversation_id = conversation_id
    req.date_start = start - timedelta(hours=1)
    req.date_end = end + timedelta(hours=1)
    try:
        download_id = telephony.post_telephony_siptraces_download(req).download_id
        url = None
        for _ in range(60):  # file is prepared asynchronously
            try:
                url = telephony.get_telephony_siptraces_download_download_id(download_id).url
            except ApiException as e:
                if e.status not in (202, 404):
                    raise
            if url:
                break
            time.sleep(2)
        if not url:
            log("PCAP: timed out waiting for Genesys to prepare the file.")
            return None
        dest = Path(folder) / f"{conversation_id}.pcap"
        with urllib.request.urlopen(url, timeout=120) as r, open(dest, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        if dest.stat().st_size == 0:
            log("PCAP: Genesys returned an empty file (no SIP trace retained for this call?).")
            dest.unlink()
            return None
        return dest
    except ApiException as e:
        log(f"PCAP: download failed ({e.status} {e.reason}): {str(e.body)[:300]}")
    except Exception as e:  # noqa: BLE001
        log(f"PCAP: download failed: {e}")
    return None


def download_trace_json(api_client, conv, conversation_id, folder):
    """Fetch the SIP trace records for the conversation and save them as <conversation_id>_siptrace.json."""
    telephony = PureCloudPlatformClientV2.TelephonyApi(api_client)
    start = to_dt(conv.conversation_start) or datetime.now(timezone.utc) - timedelta(days=1)
    end = to_dt(conv.conversation_end) or datetime.now(timezone.utc)
    try:
        result = telephony.get_telephony_siptraces(start - timedelta(hours=1), end + timedelta(hours=1),
                                                   conversation_id=conversation_id)
        data = api_client.sanitize_for_serialization(result)
        if not (data or {}).get("data"):
            log("SIP trace JSON: Genesys returned no records for this conversation.")
            return None
        dest = Path(folder) / f"{conversation_id}_siptrace.json"
        dest.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        return dest
    except ApiException as e:
        log(f"SIP trace JSON: request failed ({e.status} {e.reason}): {str(e.body)[:300]}")
    except Exception as e:  # noqa: BLE001
        log(f"SIP trace JSON: request failed: {e}")
    return None


def main():
    ap = argparse.ArgumentParser(description="Narrative of events for a Genesys Cloud conversation")
    ap.add_argument("--connid", metavar="CONVERSATION_ID",
                    help="Method 1: the Conversation ID")
    ap.add_argument("--ani", help="Method 2: caller number, E.164 (e.g. +15551234567)")
    ap.add_argument("--dnis", help="Method 2: number dialed, E.164")
    ap.add_argument("--date", help="Method 2: ISO 8601 date (whole Chicago day) or date-time "
                                   "(+/- 1 hour); default is the past 10 days")
    ap.add_argument("--kvp", action="store_true", help="show participant data at the end of each flow")
    ap.add_argument("--format", "-f", choices=["xlsx", "csv", "txt"], default="xlsx",
                    help="output format: xlsx (Excel, default), csv (comma-separated), txt (plain text)")
    ap.add_argument("--output", "-o",
                    help="file to write (default: conversation_narrative_<id>.<format> in z-output/z-assorted; relative names go there too; "
                         "the extension is forced to match --format)")
    ap.add_argument("--trace", choices=["pcap", "json"],
                    help="also export the SIP trace to the report's folder as <conversation_id>.pcap "
                         "or <conversation_id>_siptrace.json")
    ap.add_argument("--timeline", action="store_true",
                    help="generate the timeline PNG (embedded in the xlsx, or saved beside other formats)")
    ap.add_argument("--debug-dump", metavar="DIR",
                    help="save raw conversation + flow execution JSON to DIR (to inspect/adjust parsing)")
    args = ap.parse_args()

    # Exactly one of: Method 1 (--connid) or Method 2 (two or more of --ani, --dnis, --date)
    given = [n for n in ("ani", "dnis", "date") if getattr(args, n)]
    if args.connid and given:
        ap.error("use either --connid, or --ani/--dnis/--date - not both")
    if not args.connid and len(given) < 2:
        ap.error("specify --connid, or at least two of --ani, --dnis, --date")
    window = None
    if not args.connid:
        for n in ("ani", "dnis"):
            v = getattr(args, n)
            if v and not E164_RE.match(v):
                ap.error(f"--{n} must be E.164, like +15551234567 (got '{v}')")
        if args.date:
            try:
                window = parse_search_date(args.date)
            except ValueError as e:
                ap.error(str(e))
        else:
            now = datetime.now(timezone.utc)
            window = (now - timedelta(days=DEFAULT_SEARCH_DAYS), now)

    config = load_genesys_config(echo_environment=False)
    log(f"Genesys Cloud environment: {config.env.upper()}")
    api_client = authenticate(config)
    names = Names(api_client)

    if args.connid:
        args.conversation_id = args.connid.strip()
    else:
        log("Searching for matching conversations...")
        matches = find_conversation_ids(api_client, args.ani, args.dnis, window)  # [(start, id)]
        if not matches:
            log("No conversations matched the ANI/DNIS/date given.")
            release_log()
            sys.exit(1)
        if len(matches) > 1:
            release_log()
            log(f"{len(matches)} conversations matched; rerun with --connid and one of:")
            print("\n".join(f"{fmt_dt(when)}; {cid}" for when, cid in matches))
            return
        args.conversation_id = matches[0][1]
        log(f"Matched conversation {args.conversation_id}")

    log("Fetching conversation details...")
    conv = fetch_conversation(api_client, args.conversation_id)

    media = detect_media(conv)
    if media in SILENT_MEDIA:
        global _silent_exit
        _silent_exit = True  # email/chat/message: exit without printing anything
        return
    release_log()
    if media != "voice":
        log(f"Warning: media type is '{media}', not voice; the narrative is designed for voice calls.")
    outbound_voice = media == "voice" and str(conv.originating_direction).lower() == "outbound"

    # Flow execution data and SIP traces are retained for ten days only
    started = to_dt(conv.conversation_start)
    expired = bool(started) and (datetime.now(CHICAGO).date() - started.astimezone(CHICAGO).date()).days > 10
    if expired:
        args.kvp, args.trace = False, None  # --kvp and --trace are ignored for expired interactions
        log(EXPIRED_NOTE)
        instances = []
    else:
        log("Fetching flow execution data...")
        instances = fetch_flow_instances(api_client, args.conversation_id)

    if args.debug_dump:
        d = resolve_output_path(args.debug_dump)
        d.mkdir(parents=True, exist_ok=True)
        (d / "conversation.json").write_text(
            json.dumps(api_client.sanitize_for_serialization(conv), indent=2, default=str), encoding="utf-8")
        for inst, data in instances:
            (d / f"flow_{inst.id}.json").write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        log(f"Raw data written to {d}")

    tl = build_narrative(conv, instances, names, args.kvp)
    if args.trace == "pcap" and outbound_voice:
        tl.add(to_dt(conv.conversation_end) or to_dt(conv.conversation_start),
               "PCAP        not available - outbound voice calls have no pcap", 0)
        log("PCAP not available for outbound voice calls.")
    head = [f"Conversation {args.conversation_id}"] + ([EXPIRED_NOTE] if expired else [])
    print("\n".join([*head, "=" * 100, *tl.render()]))
    ext = f".{args.format}"
    out = resolve_output_path(args.output or f"conversation_narrative_{args.conversation_id}{ext}")
    if out.suffix.lower() != ext:
        out = out.with_suffix(ext)
    # xlsx: the timeline is embedded in the workbook. Other formats: saved as a .png beside the report.
    timeline_bytes = None
    if args.timeline and args.format == "xlsx":
        try:
            buf = io.BytesIO()
            export_timeline_png(conv, names, buf, args.conversation_id)
            timeline_bytes = buf.getvalue()
        except Exception as e:  # noqa: BLE001 - never lose the report over a picture
            log(f"Timeline PNG failed: {e}")
    try:
        if args.format == "xlsx":
            # Genesys UI host is the API host with 'api.' -> 'apps.' (e.g. apps.usw2.pure.cloud)
            apps_host = config.api_host.replace("://api.", "://apps.").rstrip("/")
            url = f"{apps_host}/directory/#/analytics/interactions/{args.conversation_id}/admin/details"
            export_xlsx(tl, out, args.conversation_id, timeline_bytes, url, expired)
        elif args.format == "csv":
            export_csv(tl, out)
        else:
            export_txt(tl, out, args.conversation_id, expired)
        log(f"Saved to {out.resolve()}")
    except PermissionError:
        log(f"ERROR: cannot write {out} - is it open in another program?")
        return

    if args.timeline and args.format != "xlsx":
        try:
            png = out.with_suffix(".png")
            export_timeline_png(conv, names, png, args.conversation_id)
            log(f"Saved to {png.resolve()}")
        except Exception as e:  # noqa: BLE001
            log(f"Timeline PNG failed: {e}")

    # Only when --trace is given: export the SIP trace into the same folder as the report
    if args.trace == "pcap" and not outbound_voice:
        log("Requesting PCAP...")
        pcap = download_pcap(api_client, conv, args.conversation_id, out.resolve().parent)
        if pcap:
            log(f"Saved to {pcap}")
    elif args.trace == "json":
        log("Requesting SIP trace JSON...")
        dest = download_trace_json(api_client, conv, args.conversation_id, out.resolve().parent)
        if dest:
            log(f"Saved to {dest}")


if __name__ == "__main__":
    code = 0
    try:
        main()
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except Exception:  # noqa: BLE001 - os._exit below would otherwise swallow the traceback
        traceback.print_exc()
        code = 1
    finally:
        if not _silent_exit:
            release_log()  # error exits before media detection still show their messages
        # Something in the SDK/runtime leaves a non-daemon thread alive that blocks interpreter
        # shutdown. All output is done, so flush and exit hard.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)
