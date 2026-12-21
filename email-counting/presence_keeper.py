#!/usr/bin/env python3
"""
Keep one or more dummy (service) users permanently On Queue in Genesys Cloud.

Eanalyvery --interval seconds each user's presence and routing status are checked.
If the user is not On Queue / IDLE (or INTERACTING), On Queue presence is set
via the API (no user session or notification channel is required) and the
repair is logged.

Uses the client-credentials OAuth client from genesys_auth.py. The client needs
roughly: users:readonly, presence:userPresence:edit (or routing:queueMember:
manage / routing:user:edit), and
presence:presenceDefinition:view.

Usage:
    python presence_keeper.py --user-id <guid> [--user-id <guid> ...]
    python presence_keeper.py --email dummy1@example.com --email dummy2@example.com
    python presence_keeper.py --user-id <guid> --once --dry-run   # check only
    python presence_keeper.py --user-id <guid> --once --quiet     # scheduled-task mode
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from path_bootstrap import ensure_repo_root_on_path

ensure_repo_root_on_path(__file__)
from genesys_auth import load_genesys_config

DEFAULT_INTERVAL = 60
TOKEN_REFRESH_MARGIN = 300
OK_ROUTING_STATUSES = {"IDLE", "INTERACTING", "COMMUNICATING"}


def norm(value: str | None) -> str:
    """Normalize presence names: the API returns e.g. 'On Queue', not 'ON_QUEUE'."""
    return (value or "").strip().upper().replace(" ", "_")


def log(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}", flush=True)


# ── API client ───────────────────────────────────────────────────────────────

class GenesysApi:
    def __init__(self) -> None:
        cfg = load_genesys_config(echo_environment=False)
        self.cfg = cfg
        self.api_host = cfg.api_host.rstrip("/")
        self.login_host = self.api_host.replace("://api.", "://login.", 1)
        self._token = ""
        self._token_expiry = 0.0

    def token(self, force: bool = False) -> str:
        if force or time.time() >= self._token_expiry - TOKEN_REFRESH_MARGIN:
            resp = requests.post(
                f"{self.login_host}/oauth/token",
                auth=(self.cfg.client_id, self.cfg.client_secret),
                data={"grant_type": "client_credentials"},
                timeout=30,
            )
            resp.raise_for_status()
            body = resp.json()
            self._token = body["access_token"]
            self._token_expiry = time.time() + int(body.get("expires_in", 86400))
        return self._token

    def call(self, method: str, path: str, **kwargs) -> requests.Response:
        """Request with one token refresh on 401 and Retry-After handling on 429."""
        refreshed = False
        for attempt in range(6):
            headers = {"Authorization": f"Bearer {self.token()}"}
            resp = requests.request(
                method, f"{self.api_host}{path}", headers=headers, timeout=30, **kwargs
            )
            if resp.status_code == 401 and not refreshed:
                self.token(force=True)
                refreshed = True
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                wait = float(resp.headers.get("Retry-After", min(2 ** attempt, 30)))
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                raise requests.HTTPError(
                    f"{resp.status_code} on {method} {path}: {resp.text}", response=resp
                )
            return resp
        raise requests.HTTPError(
            f"{resp.status_code} on {method} {path} after retries: {resp.text}", response=resp
        )

    # lookups
    def user_id_for_email(self, email: str) -> str:
        body = {
            "pageSize": 1,
            "query": [{"type": "EXACT", "fields": ["email"], "value": email}],
        }
        results = self.call("POST", "/api/v2/users/search", json=body).json().get("results", [])
        if not results:
            raise SystemExit(f"No user found with email {email}")
        return results[0]["id"]

    def on_queue_presence_id(self) -> str | None:
        defs = self.call("GET", "/api/v2/presencedefinitions", params={"pageSize": 100}).json()
        for d in defs.get("entities", []):
            if norm(d.get("systemPresence")) == "ON_QUEUE":
                return d["id"]
        return None

    def user_state(self, user_id: str) -> dict:
        data = self.call(
            "GET", f"/api/v2/users/{user_id}", params={"expand": "presence,routingStatus"}
        ).json()
        return {
            "name": data.get("name", user_id),
            "state": data.get("state"),
            "presence": (data.get("presence") or {}).get("presenceDefinition", {}).get("systemPresence"),
            "routing": (data.get("routingStatus") or {}).get("status"),
        }

    def set_on_queue_presence(self, user_id: str, presence_id: str) -> None:
        self.call(
            "PATCH",
            f"/api/v2/users/{user_id}/presences/purecloud",
            json={"presenceDefinition": {"id": presence_id}},
        )

    def set_routing_idle(self, user_id: str) -> None:
        self.call("PUT", f"/api/v2/users/{user_id}/routingstatus", json={"status": "IDLE"})


# ── Keeper loop ──────────────────────────────────────────────────────────────

# Genesys' built-in "Default Wrap-up Code" (same ID in every org).
DEFAULT_WRAPUP_CODE_ID = "7fb334b0-0e9e-11e4-9191-0800200c9a66"
STUCK_WRAPUP_MIN_AGE_SECONDS = 120
# An email the dummy agent has held this long means the auto-close automation is not working
# (it normally closes within seconds).
STALE_EMAIL_MIN_AGE_SECONDS = 300
ALERT_REPEAT_SECONDS = 3600
ALERT_STATE_FILE = ROOT_DIR.parent / "z-output" / "email-counting" / "alert_state.json"


def alert(key: str, message: str, dry_run: bool = False) -> None:
    """Raise an alert at most once per ALERT_REPEAT_SECONDS for the same key."""
    try:
        state = json.loads(ALERT_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    now = time.time()
    if now - state.get(key, 0) < ALERT_REPEAT_SECONDS:
        return
    log(f"ALERT   {message}")
    if dry_run:
        return
    state[key] = now
    state = {k: v for k, v in state.items() if now - v < 2 * ALERT_REPEAT_SECONDS}
    ALERT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    ALERT_STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


def free_stuck_wrapup(api: GenesysApi, user_id: str, name: str, dry_run: bool) -> None:
    """Apply the default wrap-up code to email participants this user has disconnected but
    never wrapped up (e.g. an automated disconnect that failed on the wrap-up step).
    That state leaves the agent INTERACTING and unable to take new emails. Only participants
    that have been disconnected for STUCK_WRAPUP_MIN_AGE_SECONDS are touched, so a disconnect
    still in progress is left alone."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=24)
    body = {
        "interval": f"{start:%Y-%m-%dT%H:%M:%S.000Z}/{end:%Y-%m-%dT%H:%M:%S.000Z}",
        "order": "desc", "orderBy": "conversationStart",
        "paging": {"pageSize": 50, "pageNumber": 1},
        "conversationFilters": [{"type": "and", "predicates": [
            {"dimension": "conversationEnd", "operator": "notExists"}]}],
        "segmentFilters": [{"type": "and", "predicates": [
            {"dimension": "mediaType", "value": "email"},
            {"dimension": "userId", "value": user_id}]}],
    }
    convs = api.call("POST", "/api/v2/analytics/conversations/details/query", json=body).json()
    for c in convs.get("conversations", []):
        cid = c["conversationId"]
        try:
            live = api.call("GET", f"/api/v2/conversations/emails/{cid}").json()
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                continue
            raise
        for p in live.get("participants", []):
            if (p.get("purpose") == "agent" and (p.get("user") or {}).get("id") == user_id
                    and p.get("state") == "connected" and p.get("connectedTime")):
                held = (end - datetime.fromisoformat(p["connectedTime"].replace("Z", "+00:00"))).total_seconds()
                if held >= STALE_EMAIL_MIN_AGE_SECONDS:
                    alert(f"stale:{cid}", f"Email {cid} has been open at {name} for {int(held // 60)} min; "
                          "the auto-close automation may not be working "
                          "(check trigger 'Close Counting Emails', workflow v5, data actions, OAuth client).",
                          dry_run)
            if (p.get("purpose") != "agent" or (p.get("user") or {}).get("id") != user_id
                    or p.get("state") not in ("disconnected", "terminated")
                    or not p.get("wrapupRequired") or p.get("wrapup")
                    or not p.get("endTime")):
                continue
            ended = datetime.fromisoformat(p["endTime"].replace("Z", "+00:00"))
            if (end - ended).total_seconds() < STUCK_WRAPUP_MIN_AGE_SECONDS:
                continue
            log(f"  STUCK   {name}: conversation {cid} disconnected without wrap-up")
            if dry_run:
                continue
            api.call("PATCH", f"/api/v2/conversations/emails/{cid}/participants/{p['id']}",
                     json={"wrapup": {"code": DEFAULT_WRAPUP_CODE_ID}})
            log(f"  FREED   {name}: applied default wrap-up code to {cid}")

def check_and_repair(api: GenesysApi, user_id: str, presence_id: str | None, dry_run: bool, quiet: bool = False) -> None:
    st = api.user_state(user_id)
    name = st["name"]
    presence_ok = norm(st["presence"]) == "ON_QUEUE"
    routing_ok = st["routing"] in OK_ROUTING_STATUSES

    if presence_ok and st["routing"] == "INTERACTING":
        try:
            free_stuck_wrapup(api, user_id, name, dry_run)
        except requests.RequestException as exc:
            log(f"  WARNING: stuck wrap-up check failed for {name}: {exc}")

    if presence_ok and routing_ok:
        if not quiet:
            log(f"OK      {name}: presence={st['presence']} routing={st['routing']}")
        return

    log(f"REPAIR  {name}: presence={st['presence']} routing={st['routing']} state={st['state']}")
    if dry_run:
        return

    if not presence_ok:
        if presence_id:
            api.set_on_queue_presence(user_id, presence_id)
            log(f"  set presence On Queue for {name}")
        else:
            log("  WARNING: no ON_QUEUE presence definition found; cannot set presence")

    # Setting On Queue presence normally flips routing to IDLE by itself.
    # Re-check before touching routing status directly.
    time.sleep(2)
    st = api.user_state(user_id)
    if norm(st["presence"]) == "ON_QUEUE" and st["routing"] in OK_ROUTING_STATUSES:
        log(f"  FIXED   {name}: presence={st['presence']} routing={st['routing']}")
        return
    try:
        api.set_routing_idle(user_id)
        log(f"  set routing status IDLE for {name}")
    except requests.RequestException as exc:
        log(f"  WARNING: routing status IDLE failed for {name}: {exc}")
    st = api.user_state(user_id)
    log(f"  after repair {name}: presence={st['presence']} routing={st['routing']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--user-id", action="append", default=[], help="User GUID (repeatable)")
    parser.add_argument("--email", action="append", default=[], help="User email (repeatable)")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="Seconds between checks")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit")
    parser.add_argument("--quiet", action="store_true", help="Only log repairs and errors, not OK checks")
    parser.add_argument("--dry-run", action="store_true", help="Report only; make no changes")
    args = parser.parse_args()

    api = GenesysApi()
    user_ids = list(args.user_id) + [api.user_id_for_email(e) for e in args.email]
    if not user_ids:
        parser.error("Provide at least one --user-id or --email")

    presence_id = api.on_queue_presence_id()
    if not args.quiet:
        log(f"Monitoring {len(user_ids)} user(s) every {args.interval}s (host: {api.api_host})")

    try:
        while True:
            try:
                for uid in user_ids:
                    check_and_repair(api, uid, presence_id, args.dry_run, args.quiet)
            except requests.RequestException as exc:
                log(f"API error (will retry): {exc}")
            if args.once:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        log("Stopping")


if __name__ == "__main__":
    main()
