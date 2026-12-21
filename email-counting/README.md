# Email counting: auto-answer and auto-close

Emails to four counting mailboxes (`*@absenceresources.pure.cloud`) must **enter a queue and be
closed immediately**, so Genesys Cloud counts them for arrival profiles and nothing else. A dummy
agent answers them and an automation closes them within seconds.

## How it works

```
Email -> inbound route (one per mailbox) -> inbound email flow -> Transfer to ACD (queue)
      -> dummy agent auto-answers (auto-answer on queue)
      -> trigger fires on user.start -> workflow "UTIL - Close Counting Email"
      -> data action: look up agent participant -> data action: disconnect + default wrap-up
```

Alongside that, `presence_keeper.py` runs every minute as a scheduled task. It keeps the dummy
agent On Queue (it drops to Offline now and then) and watches for failures.

Closing takes about 1-3 seconds per email. Handle-time metrics for these queues are meaningless;
keep the queues out of operational reports.

## What exists in Genesys Cloud

| Item | Name / ID |
|---|---|
| Dummy agent | Z-Dummy Emailperson, `e4f3e1ff-5dd5-4bb6-909b-e5eedc5c55e7` |
| Queues (dummy agent is a member of each) | FMLA-AR-Handled `7f5bb030-03ea-4285-ba29-0a96c609d33f`; FMLA-Prefiltered `c8664c3b-8831-4222-bb78-9238b1f41231`; FMLA-Test-AR-Handled `392c6fe3-e4e5-4e6a-831d-d89fac1d5a5d`; FMLA-Test-Prefiltered `51fdb40e-06d2-4e81-b9c1-90c4a023ca7a` |
| Queue settings | Auto-answer on, default wrap-up code, ACW optional |
| Role | Email Disconnect Automation `c1004375-2b77-42b7-8583-231c2ade13b0` (conversation:communication view+disconnect, conversation:participant wrapup, routing:wrapupCode view) |
| OAuth client | Email Disconnect Automation `658f8e6b-51c1-40c8-837a-8270121b18e2` (client credentials, holds the role above, all divisions). Its secret lives only in the integration's credential store. |
| Integration | Email Counting Data Actions `81dc42a0-2a64-4f5f-8b34-a799426d9eac` (credential `e27a848b-61ed-4b79-80a5-7b17fa1fd61f`) |
| Data actions | Get Email Agent Participant `custom_-_5f6cdab2-a5c3-4518-8f02-ccab957e23cf`; Disconnect Email Participant `custom_-_fef2f5b6-03f0-45a0-b233-577d8ac4166b` |
| Workflow | UTIL - Close Counting Email `444fd8ce-6978-4869-8cd9-e756b2ddd598` (division FMLA, currently v5) |
| Trigger | Close Counting Emails `2d8056b5-1197-47dd-9041-286638fe6756` |
| Default wrap-up code | Genesys built-in "Default Wrap-up Code" `7fb334b0-0e9e-11e4-9191-0800200c9a66` |

**The trigger** is on `v2.detail.events.conversation.{id}.user.start`, data format
`TopLevelPrimitives`, event lifetime 60 s, with all of these conditions:

- `mediaType` Equal `EMAIL` (upper case; the event uses an enum)
- `queueId` In the four queue IDs
- `userId` Equal the dummy agent

The `userId` condition is a safety lock. Without it the trigger matches every agent's email in the
org and the workflow would close real customer emails. Never remove it.

**The workflow** takes one input, `Flow.conversationId`. It calls Get Email Agent Participant, ends
if the result is empty, then calls Disconnect Email Participant with the first participant and the
default wrap-up code. The workflow lives only in Architect; export it (Archy or the UI) if you want
a copy in source control.

## Scripts (this folder)

| Script | Purpose |
|---|---|
| `presence_keeper.py` | Keeps the dummy agent On Queue, frees an agent stuck in wrap-up, alerts on emails held too long |
| `register_presence_keeper_task.ps1` | Registers/removes the Windows scheduled task that runs the keeper every minute |
| `setup_disconnect_integration.py` | One-time setup of the role and the integration (already done; see warning below) |
| `create_data_actions.py` | Creates and publishes the two data actions (already done; skips if they exist) |

All of them use the client-credentials client from `genesys_auth.py` (`.env`). The `.env` client
needs read access to users, presence definitions, analytics and conversations, plus permission to
set user presence and to update conversation participants.

### The presence keeper

```
uv run python email-counting/presence_keeper.py --user-id <guid> --once --dry-run   # check only
uv run python email-counting/presence_keeper.py --user-id <guid> --once --quiet     # scheduled mode
uv run python email-counting/presence_keeper.py --user-id <guid> --interval 30      # long-running loop
```

Each pass checks presence and routing status, then:

- **Not On Queue / IDLE:** PATCHes On Queue presence (`/api/v2/users/{id}/presences/purecloud`).
  Genesys sets the routing status to IDLE itself. No user session or notification channel is
  needed; the early design assumed one and it was not.
- **INTERACTING:** looks at the dummy agent's open emails. An email disconnected without a
  wrap-up code for over 2 minutes gets the default code applied (`STUCK` / `FREED` log lines). An
  email held (connected) for over 5 minutes raises an `ALERT` line, because the automation closes
  emails in seconds.

Alerts are limited to one per stuck email per hour, with state in
`z-output/email-counting/alert_state.json`.

### Scheduled task

- Name: **Genesys Presence Keeper**; runs every 1 minute as the registering Windows user, **only
  while that user is logged on** (no stored password).
- Log: `C:\1-vscode\z-output\email-counting\presence_keeper.log` (repairs, `STUCK`/`FREED` and
  `ALERT` lines only; OK checks are not logged).
- Manage: `Start-ScheduledTask`, `Get-ScheduledTaskInfo -TaskName "Genesys Presence Keeper"`, or
  `.\register_presence_keeper_task.ps1 -Unregister`.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Emails stay open at the dummy agent | The automation is down. Check in order: trigger enabled and criteria unchanged; workflow published; the data actions published; OAuth client/role intact (disconnect needs `conversation:participant:wrapup`). Close an open email by hand with the data actions (`POST /api/v2/integrations/actions/{id}/execute`). |
| Dummy agent stuck `INTERACTING`, no open email | Wrap-up missing; the keeper frees this after 2 minutes. Manual fix: PATCH the agent participant with `{"wrapup": {"code": "<default code>"}}`. |
| Dummy agent Offline | Keeper repairs within a minute. If the scheduled task is not running, run it manually or check the task. |
| Nothing arrives at the agent | Agent not On Queue, not a queue member, auto-answer off, or the inbound route/flow is not transferring to the queue. |

## Lessons from building it (so they are not repeated)

- Presence names come back as `On Queue`, not `ON_QUEUE`; compare after normalizing.
- A disconnect through the API does **not** apply a wrap-up code the way the UI does. Without a
  code in the same request the agent stays INTERACTING and stops receiving email. The wrap-up
  needs its own role permission (`conversation:participant:wrapup`).
- Trigger condition values are case-sensitive. `mediaType` is `EMAIL`, not `email`.
- In Architect, an input typed in the data-action input box can be stored as a literal. Check that
  the exported YAML shows `exp:` for variable references, not `lit:`.
- Re-running `setup_disconnect_integration.py` creates a duplicate credential and integration.
  The setup is done; do not rerun it.
- Published data actions cannot be edited in place. Create a draft from the published action
  (`POST /api/v2/integrations/actions/{id}/draft`), change it, and publish again.

## Not yet tested

- A burst of simultaneous emails (assumed one workflow run each).
- The stuck-wrap-up repair and the stale-email `ALERT` against a real failure. Both only run on
  failure and have not happened yet.

## Moving to AWS (planned)

- Replace the scheduled task with a container running the keeper in loop mode
  (`--interval 30`) or a scheduled invocation each minute with `--once --quiet`.
- Move the client ID/secret from `.env` into the platform's secrets store.
- Send logs to CloudWatch (or equivalent). A metric filter on `ALERT` gives real notifications;
  today the alerts only go to the log file.
- Alert state is a local file and can be ephemeral; at worst an ongoing alert repeats after a
  restart.
- The keeper needs outbound HTTPS only (`login.usw2.pure.cloud`, `api.usw2.pure.cloud`).
