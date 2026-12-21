#!/usr/bin/env python3
"""
Create (as drafts) the two data actions used by the email auto-disconnect workflow,
in the "Email Counting Data Actions" integration:

  - Get Email Agent Participant : conversationId -> agentParticipantIds[]
  - Disconnect Email Participant: conversationId + participantId -> disconnects it

Usage:
    python create_data_actions.py                    # create missing drafts
    python create_data_actions.py --publish          # publish the drafts afterwards
    python create_data_actions.py --test <conversationId>   # run the draft actions' test
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from presence_keeper import GenesysApi, log  # noqa: E402

INTEGRATION_ID = "81dc42a0-2a64-4f5f-8b34-a799426d9eac"
CATEGORY = "Email Counting Data Actions"
HEADERS = {"UserAgent": "PureCloudIntegrations/1.0", "Content-Type": "application/json"}

ACTIONS = {
    "Get Email Agent Participant": {
        "contract": {
            "input": {"inputSchema": {
                "type": "object", "required": ["conversationId"],
                "properties": {"conversationId": {"type": "string"}},
                "additionalProperties": True}},
            "output": {"successSchema": {
                "type": "object",
                "properties": {"agentParticipantIds": {"type": "array", "items": {"type": "string"}}},
                "additionalProperties": True}},
        },
        "config": {
            "request": {
                "requestUrlTemplate": "/api/v2/conversations/emails/${input.conversationId}",
                "requestType": "GET",
                "headers": HEADERS,
                "requestTemplate": "${input.rawRequest}",
            },
            "response": {
                "translationMap": {
                    "agentParticipantIds":
                        "$.participants[?(@.purpose=='agent' && @.state!='disconnected' && @.state!='terminated')].id"
                },
                "translationMapDefaults": {"agentParticipantIds": "[]"},
                "successTemplate": "{\"agentParticipantIds\": ${agentParticipantIds}}",
            },
        },
    },
    "Disconnect Email Participant": {
        "contract": {
            "input": {"inputSchema": {
                "type": "object", "required": ["conversationId", "participantId", "wrapupCodeId"],
                "properties": {"conversationId": {"type": "string"}, "participantId": {"type": "string"},
                               "wrapupCodeId": {"type": "string"}},
                "additionalProperties": True}},
            "output": {"successSchema": {
                "type": "object", "properties": {"disconnected": {"type": "boolean"}},
                "additionalProperties": True}},
        },
        "config": {
            "request": {
                "requestUrlTemplate":
                    "/api/v2/conversations/emails/${input.conversationId}/participants/${input.participantId}",
                "requestType": "PATCH",
                "headers": HEADERS,
                "requestTemplate":
                    "{\"state\": \"disconnected\", \"wrapup\": {\"code\": \"${input.wrapupCodeId}\"}}",
            },
            "response": {
                "translationMap": {},
                "translationMapDefaults": {},
                "successTemplate": "{\"disconnected\": true}",
            },
        },
    },
}


def existing_drafts(api: GenesysApi) -> dict[str, dict]:
    """Actions in our category by name, from both the draft and published lists
    (a published action no longer appears among drafts)."""
    out: dict[str, dict] = {}
    for path in ("/api/v2/integrations/actions", "/api/v2/integrations/actions/drafts"):
        pn = 1
        while True:
            r = api.call("GET", path, params={"pageSize": 100, "pageNumber": pn, "category": CATEGORY}).json()
            for a in r.get("entities", []):
                if a["id"].startswith("custom_"):
                    out[a["name"]] = a
            if pn >= r.get("pageCount", 1):
                break
            pn += 1
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--test", metavar="CONVERSATION_ID")
    args = ap.parse_args()
    api = GenesysApi()

    drafts = existing_drafts(api)
    for name, spec in ACTIONS.items():
        if name in drafts:
            log(f"Exists, skipping: {name} ({drafts[name]['id']}). To change a published action, "
                "create a draft from it (POST /api/v2/integrations/actions/{id}/draft) and republish.")
            continue
        a = api.call("POST", "/api/v2/integrations/actions/drafts", json={
            "name": name, "category": CATEGORY, "integrationId": INTEGRATION_ID,
            "secure": False, **spec}).json()
        drafts[name] = a
        log(f"Created draft: {name} ({a['id']})")

    if args.test:
        a = drafts["Get Email Agent Participant"]
        r = api.call("POST", f"/api/v2/integrations/actions/{a["id"]}/draft/test",
                     json={"conversationId": args.test}).json()
        log("Test 'Get Email Agent Participant': " + json.dumps(r)[:600])

    if args.publish:
        for name, a in drafts.items():
            r = api.call("POST", f"/api/v2/integrations/actions/{a["id"]}/draft/publish",
                         json={"version": a.get("version", 1)}).json()
            log(f"Published: {name} -> {r.get('id')}")


if __name__ == "__main__":
    main()
