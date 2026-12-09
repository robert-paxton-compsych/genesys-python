#!/usr/bin/env python3
"""
Genesys Cloud carrier-sizing extract (month-by-month, last 24 full months).

Output XLSX (output/carrier-sizing/) columns (exactly five):
    Month, TFN #, TFN Time, Outbound #, Outbound Time

  TFN #          inbound voice conversations whose dialed number (DNIS) is toll-free
  TFN Time       total carrier-leg time of those calls, in MINUTES (1 decimal)
  Outbound #     outbound voice calls + outbound callbacks (conversations)
  Outbound Time  total carrier-leg time of those, in MINUTES (1 decimal)

"Carrier-leg time" = sum of all segment durations (IVR, queue, alert, talk, hold,
dialing, etc.) on the customer/external participant's voice/callback session,
i.e. the time a trunk channel was occupied. Each call is counted once.

Setup:
    pip install requests python-dotenv openpyxl
    Credentials come from genesys_auth.py (.env: GENESYS_ENV plus
    {DEV|PROD}_GENESYS_CLOUD_CLIENT_ID / _CLIENT_SECRET / _ENVIRONMENT_HOST).
    The OAuth client's role needs analytics:conversationDetail:view.

Usage:
    python genesys_carrier_sizing.py [--months 24] [--workers 4] [--out file.xlsx]
"""
import argparse
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import requests
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

from genesys_auth import load_genesys_config

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(SCRIPT_DIR, "output", "carrier-sizing")

TOLL_FREE_NPAS = {"800", "833", "844", "855", "866", "877", "888"}


# ---------------------------------------------------------------- helpers
def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def is_toll_free(dnis):
    """dnis looks like 'tel:+18005551212' (or sip:...). True for US/CA toll-free."""
    if not dnis:
        return False
    m = re.match(r"^(?:tel:)?\+?1?(\d{10})(?:\D|$)", dnis.strip())
    return bool(m) and m.group(1)[:3] in TOLL_FREE_NPAS


def month_ranges(n_months):
    """Last n FULL calendar months (UTC), oldest first, as (label, start, end)."""
    now = datetime.now(timezone.utc)
    y, m = now.year, now.month
    months = []
    for _ in range(n_months):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        months.append((y, m))
    months.reverse()
    out = []
    for y, m in months:
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        out.append((f"{y}-{m:02d}",
                    datetime(y, m, 1, tzinfo=timezone.utc),
                    datetime(ny, nm, 1, tzinfo=timezone.utc)))
    return out


# ---------------------------------------------------------------- API client
class Genesys:
    def __init__(self, api_host, cid, secret):
        # api_host from genesys_auth, e.g. https://api.usw2.pure.cloud
        if "://" not in api_host:
            api_host = "https://" + api_host
        self.api = api_host.rstrip("/")
        login = self.api.replace("://api.", "://login.", 1)
        self.s = requests.Session()
        r = requests.post(f"{login}/oauth/token",
                          data={"grant_type": "client_credentials"},
                          auth=(cid, secret), timeout=60)
        r.raise_for_status()
        self.s.headers["Authorization"] = f"Bearer {r.json()['access_token']}"

    def call(self, method, path, **kw):
        for attempt in range(8):
            r = self.s.request(method, self.api + path, timeout=120, **kw)
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", 2 ** attempt)))
                continue
            if r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            r.raise_for_status()
            return r.json() if r.content else {}
        raise RuntimeError(f"Giving up on {method} {path}")

    def details_job(self, start, end, label="", progress=print):
        """Yield every voice/callback conversation that started in [start, end)."""
        iv = f"{start:%Y-%m-%dT%H:%M:%S.000Z}/{end:%Y-%m-%dT%H:%M:%S.000Z}"
        body = {
            "interval": iv,
            "segmentFilters": [{
                "type": "or",
                "predicates": [
                    {"dimension": "mediaType", "value": "voice"},
                    {"dimension": "mediaType", "value": "callback"},
                ],
            }],
        }
        job = self.call("POST", "/api/v2/analytics/conversations/details/jobs", json=body)
        jid = job["jobId"]
        progress(f"{label}: job submitted, waiting for Genesys to build it")
        delay = 1
        while True:
            st = self.call("GET", f"/api/v2/analytics/conversations/details/jobs/{jid}")
            if st["state"] == "FULFILLED":
                break
            if st["state"] in ("FAILED", "CANCELLED", "EXPIRED"):
                raise RuntimeError(f"Job {jid} {st['state']}: {st}")
            time.sleep(delay)
            delay = min(delay * 1.5, 10)   # back off, but start polling quickly
        cursor = None
        fetched = pages = 0
        while True:
            params = {"pageSize": 1000}
            if cursor:
                params["cursor"] = cursor
            page = self.call("GET", f"/api/v2/analytics/conversations/details/jobs/{jid}/results",
                             params=params)
            convs = page.get("conversations", [])
            fetched += len(convs)
            pages += 1
            if pages % 10 == 0:
                progress(f"{label}: {fetched:,} conversations downloaded")
            yield from convs
            cursor = page.get("cursor")
            if not cursor:
                break


# ---------------------------------------------------------------- classification
def external_leg(conv):
    """Return (dnis_list, seconds) for the customer/external participants' voice/callback sessions."""
    dnis, secs = [], 0.0
    for p in conv.get("participants", []):
        if p.get("purpose") not in ("customer", "external"):
            continue
        for sess in p.get("sessions", []):
            if sess.get("mediaType") not in ("voice", "callback"):
                continue
            if sess.get("dnis"):
                dnis.append(sess["dnis"])
            for seg in sess.get("segments", []):
                try:
                    secs += (parse_ts(seg["segmentEnd"]) - parse_ts(seg["segmentStart"])).total_seconds()
                except (KeyError, ValueError):
                    pass
    return dnis, secs


def process_month(gc, label, start, end, progress):
    """Run one month's job and return (label, tfn_n, tfn_sec, out_n, out_sec)."""
    tfn_n = tfn_s = out_n = out_s = scanned = 0
    for conv in gc.details_job(start, end, label, progress):
        scanned += 1
        direction = conv.get("originatingDirection")
        if direction not in ("inbound", "outbound"):
            continue
        dnis, secs = external_leg(conv)
        if direction == "inbound":
            if any(is_toll_free(d) for d in dnis):
                tfn_n += 1
                tfn_s += secs
        else:
            out_n += 1
            out_s += secs
    return label, tfn_n, tfn_s, out_n, out_s


def write_xlsx(path, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "Carrier Sizing"
    ws.append(["Month", "TFN #", "TFN Time", "Outbound #", "Outbound Time"])
    for c in ws[1]:
        c.font = Font(bold=True)
        c.alignment = Alignment(horizontal="center")
    for r in rows:
        ws.append(r)
    for row in ws.iter_rows(min_row=2):
        row[1].number_format = row[3].number_format = "#,##0"
        row[2].number_format = row[4].number_format = "#,##0.0"
    for col, w in zip("ABCDE", (10, 12, 14, 14, 16)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    wb.save(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", type=int, default=24)
    ap.add_argument("--workers", type=int, default=4,
                    help="months processed in parallel (lower if you see 429s)")
    ap.add_argument("--out", default=None, help="override output .xlsx path")
    a = ap.parse_args()

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    out_path = a.out or os.path.join(
        OUTPUT_DIR, f"carrier_sizing_{datetime.now():%Y%m%d_%H%M%S}.xlsx")

    cfg = load_genesys_config()
    gc = Genesys(cfg.api_host, cfg.client_id, cfg.client_secret)

    months = month_ranges(a.months)
    total = len(months)
    lock = threading.Lock()
    done = [0]
    t0 = time.time()

    def progress(msg):
        with lock:
            print(f"[{time.time() - t0:6.0f}s] {msg}", flush=True)

    print(f"Extracting {total} months ({months[0][0]} to {months[-1][0]}), "
          f"{a.workers} in parallel", flush=True)

    results = {}
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        futs = {ex.submit(process_month, gc, lb, st, en, progress): lb for lb, st, en in months}
        for f in as_completed(futs):
            label, tn, ts, on, os_ = f.result()   # raises if a month failed
            done[0] += 1
            results[label] = [label, tn, round(ts / 60, 1), on, round(os_ / 60, 1)]
            progress(f"[{done[0]}/{total}] {label} done: TFN {tn:,} / {ts/60:,.1f} min   "
                     f"Outbound {on:,} / {os_/60:,.1f} min")

    rows = [results[lb] for lb, _, _ in months]
    write_xlsx(out_path, rows)
    print(f"\nWrote {out_path}  (total {time.time() - t0:.0f}s)")


if __name__ == "__main__":
    main()
