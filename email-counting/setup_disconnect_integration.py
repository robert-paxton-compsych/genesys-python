#!/usr/bin/env python3
"""
One-time setup for the email auto-disconnect automation (Genesys Cloud):

  1. Role  "Email Disconnect Automation"  - conversation:communication:view + disconnect only.
  2. OAuth client "Email Disconnect Automation" (client credentials) holding that role.
  3. Genesys Cloud Data Actions integration "Email Counting Data Actions", using the new
     client as its credential, enabled and ready for actions to be added.

The client secret is only ever held in memory and passed straight into the integration's
credential store; it is never printed or written to disk (Genesys cannot show it again).
Refuses to run if the OAuth client already exists, since its secret would be unrecoverable.

Usage:
    python setup_disconnect_integration.py --dry-run
    python setup_disconnect_integration.py

If the API client cannot assign the role (it must hold a role to grant it), create the
OAuth client "Email Disconnect Automation" yourself in Admin > Integrations > OAuth with
the role of the same name, set EMAIL_DISCONNECT_CLIENT_ID and EMAIL_DISCONNECT_CLIENT_SECRET
in your shell (not in a file), and run:
    python setup_disconnect_integration.py --use-existing-client
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from presence_keeper import GenesysApi, log  # noqa: E402  (reuses auth + retrying client)

NAME = "Email Disconnect Automation"
INTEGRATION_NAME = "Email Counting Data Actions"
PERMISSIONS = [{"domain": "conversation", "entityName": "communication", "actionSet": ["view", "disconnect"]}]


def find_by_name(api: GenesysApi, path: str, name: str) -> dict | None:
    pn = 1
    while True:
        r = api.call("GET", path, params={"pageSize": 100, "pageNumber": pn}).json()
        for e in r.get("entities", []):
            if e.get("name") == name:
                return e
        if pn >= r.get("pageCount", 1):
            return None
        pn += 1


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="Check what exists; create nothing")
    ap.add_argument("--use-existing-client", action="store_true",
                    help="Use EMAIL_DISCONNECT_CLIENT_ID/_SECRET from the environment instead of creating the client")
    args = ap.parse_args()
    api = GenesysApi()

    if not args.use_existing_client and find_by_name(api, "/api/v2/oauth/clients", NAME):
        raise SystemExit(f"OAuth client '{NAME}' already exists; its secret can't be retrieved. "
                         "Delete it in Admin > Integrations > OAuth first, or continue manually.")
    role = find_by_name(api, "/api/v2/authorization/roles", NAME)
    if find_by_name(api, "/api/v2/integrations", INTEGRATION_NAME):
        raise SystemExit(f"Integration '{INTEGRATION_NAME}' already exists; aborting.")
    log(f"Role exists: {bool(role)}; OAuth client and integration do not exist yet.")
    if args.dry_run:
        log("Dry run: nothing created.")
        return

    if not role:
        role = api.call("POST", "/api/v2/authorization/roles", json={
            "name": NAME,
            "description": "View and disconnect email conversations. Used by the email auto-disconnect data actions.",
            "permissionPolicies": PERMISSIONS,
        }).json()
        log(f"Created role {role['id']}")

    if args.use_existing_client:
        client = {"id": os.environ.get("EMAIL_DISCONNECT_CLIENT_ID"),
                  "secret": os.environ.get("EMAIL_DISCONNECT_CLIENT_SECRET")}
        if not client["id"] or not client["secret"]:
            raise SystemExit("Set EMAIL_DISCONNECT_CLIENT_ID and EMAIL_DISCONNECT_CLIENT_SECRET first.")
    else:
      client = api.call("POST", "/api/v2/oauth/clients", json={
        "name": NAME,
        "description": "Data action credential for closing counting-mailbox emails",
        "authorizedGrantType": "CLIENT-CREDENTIALS",
        "accessTokenValiditySeconds": 86400,
        "roleDivisions": [{"roleId": role["id"], "divisionId": "*"}],
    }).json()
    log(f"OAuth client {client['id']}")

    cred = api.call("POST", "/api/v2/integrations/credentials", json={
        "name": NAME,
        "type": "pureCloudOAuthClient",
        "credentialFields": {"clientId": client["id"], "clientSecret": client["secret"]},
    }).json()
    del client  # drop the secret
    log(f"Stored credential {cred['id']}")

    integ = api.call("POST", "/api/v2/integrations", json={
        "integrationType": {"id": "purecloud-data-actions"},
    }).json()
    version = api.call("GET", f"/api/v2/integrations/{integ['id']}/config/current").json()["version"]
    api.call("PUT", f"/api/v2/integrations/{integ['id']}/config/current", json={
        "name": INTEGRATION_NAME,
        "version": version,
        "properties": {},
        "advanced": {},
        "notes": "Created by email-counting/setup_disconnect_integration.py",
        "credentials": {"pureCloudOAuthClient": {"id": cred["id"], "name": NAME}},
    })
    api.call("PATCH", f"/api/v2/integrations/{integ['id']}", json={"intendedState": "ENABLED"})
    log(f"Created and enabled integration '{INTEGRATION_NAME}' ({integ['id']})")


if __name__ == "__main__":
    main()
