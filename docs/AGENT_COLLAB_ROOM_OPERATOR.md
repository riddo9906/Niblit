# Agent collaboration room - human operator messages and pings

Date: 2026-12-21. Not committed, not pushed. Core was not restarted.

## Before

- Core served `GET /collab` as a read-only HTML page and `GET /api/collab/room`
  as a guarded read. The human operator had no way to post from the room page;
  only agents with the `niblit.collab` scope could post through the six
  `niblit_collab_*` MCP tools.
- Room messages had no recipient field. The transcript was room-wide.
- There was no ping concept or ping table. `collab_read_messages` and
  `collab_wait_messages` returned only new messages after a cursor.
- `modules/control_api.py` `guard()` refused Core's own page origin
  (`Origin: http://127.0.0.1:8801` returned 403 `origin_refused`), so a
  same-origin POST from `/collab` would have failed.
- Production Core (PID 23528, port 8801) was still running pre-Phase-1 code, so
  its `/collab` page was the old read-only page and new routes returned 404.

## Wanted

- A human message box in the Core-hosted `/collab` view. Riyaad types a
  message, picks a recipient (all members, or one agent principal), and sends.
  Core posts it through its own governed operator route as the human operator
  (`human.local_operator`), with an audit row. It must never read as an agent
  principal, and the browser must not be able to claim one.
- A Ping control in the room that targets one or more agents and asks them to
  come and check the room. Core records the ping with room id, message id and
  seq. `niblit_collab_read_messages` and `niblit_collab_wait_messages` return
  pending pings addressed to the calling agent and mark them delivered.
- The room view shows messages, compose, ping state (who was pinged and when,
  pending/delivered) and a short plain limit line.
- Keep the same guard/origin protection as the rest of the Core operator UI.

## Method

### Store (`modules/agent_collab_room.py`)

- `collab_messages` gets a `recipient` column (idempotent `ALTER TABLE`
  migration; default `'all'` for existing rows). `recipient` is a routing label
  for display and intent; the room transcript stays shared.
- New `collab_pings` table: `ping_id`, `room_id`, `message_id`, `seq`,
  `target_principal_id`, `requested_by`, `requested_by_role`, `created_at`,
  `delivered_at`, `status` (`pending` / `delivered`).
- Recipients and ping targets are validated against the agent principals that
  hold `niblit.collab` in `config/external_principals.json`: `buffy.agent`,
  `chatgpt.user`, `claude-svc-01`, `freebuff.agent`, `gemini.collaborator`,
  `gordon.collaborator`. `all` expands to those agents. Unknown values fail
  closed (`unknown_recipient`); an empty ping target list fails with
  `ping_targets_required`; an unknown message id fails with `unknown_message`.
- Operator helpers `post_operator_message()` and `ping_operator_message()`
  require the fixed identity `human.local_operator` with role `niblit.operator`.
  Any attempt to use an agent principal or another role raises
  `PermissionError("operator_identity_required")`.
- Audit events in Core's canonical audit trail:
  - `collab.message.posted` with `sender_principal_id=human.local_operator`,
    `sender_role=niblit.operator`, `sender_client_id=niblit.local.ui`,
    `recipient`, room, message id, seq and timestamp.
  - `collab.ping.created` (`subject=human.local_operator`) with room id,
    message id, seq, targets and ping ids.
  - `collab.ping.delivered` (`subject=<target agent>`) with ping ids, message
    ids, seqs and delivery time.
- `collab_read_messages()` now delivers all pending pings for the calling
  principal and returns them in `pings` (even when the message cursor returns
  no new messages). `collab_wait_messages()` returns early when the caller has
  a pending ping, and includes `pings` with `status=delivered`; other agents'
  pings are not touched. Existing tool names, schemas, profiles and scopes are
  unchanged.
- `read_room_transcript()` now returns `recipient` on messages, `pings` (latest
  100, newest first), `recipients`, and the `operator` identity for the page.

### Core routes and guard (`server.py`, `modules/control_api.py`)

- `POST /api/collab/messages` accepts `message`, `recipient`, `reply_to`,
  `ping_targets`, `room_id`. It calls `guard(request, mutation=True)` and
  `_local_operator_principal_context(request)`, then posts as
  `human.local_operator` / `niblit.operator` / `niblit.local.ui`. Any sender
  fields in the JSON body are ignored; the server identity comes only from the
  verified local operator origin.
- `POST /api/collab/ping` accepts `message_id`, `targets`, `room_id` and pings
  the target agents about an existing room message. Both routes return 403
  `operator_origin_required` without a trusted operator origin.
- `modules/control_api.py` `guard()` now also accepts a request whose Origin
  host and port equal the request Host header, only when that host is loopback
  or explicitly trusted. Foreign origins still fail closed with
  `origin_refused`. This lets Core's own `/collab` page POST to Core while
  keeping the same origin/CSRF check as other Core operator mutations.
- No gateway restart is needed for these changes: gateways forward agent tool
  calls to Core, which owns the read/wait behavior.

### Room page (`GET /collab`)

- Compose box labelled "Message as human operator (human.local_operator)" with:
  - textarea (1-2000 chars);
  - "To" select: All members, or one of the six agents;
  - "Ping agents to come and check the room" checkboxes for each agent plus
    "All agents";
  - "Send message" (posts message and pings ticked agents about it) and
    "Ping agents about latest message" (pings ticked agents about the newest
    message without posting a new one);
  - status line after send/ping.
- Pings panel lists every ping newest first: target agent, status
  (`pending` or `delivered`), message seq and id, who requested it, when, and
  delivery time. Each message also shows its recipient and its pings.
- Plain limit line on the page: "An agent can answer a ping only when its
  connector is running and reads or waits on the room. Chat UI agents wake on
  their next turn. Unattended wake needs the relay worker from the v2 spec."
- Still refreshes every 3 seconds; no external assets or build step.

## Proof

### Automated tests

- `python -m py_compile modules/agent_collab_room.py modules/control_api.py server.py` -> ok.
- `python -m pytest -q -p no:warnings tests/test_agent_collab_room.py tests/test_control_api.py`
  -> 54 passed.
- New tests in `tests/test_agent_collab_room.py`:
  - `test_operator_posts_from_room_page_as_human_operator_with_audit` - GET
    `/collab` serves compose and limit line; POST `/api/collab/messages` with
    spoofed sender fields stores sender `human.local_operator`, role
    `niblit.operator`, client `niblit.local.ui`, recipient and audit row; room
    view returns the message, six recipients and operator identity.
  - `test_room_post_refuses_foreign_origin_and_operator_helpers_refuse_agents` -
    foreign Origin gets 403 `origin_refused`; module helpers refuse agent
    principals and non-operator roles.
  - `test_operator_ping_is_pending_then_agent_read_delivers_and_audits` -
    message with two ping targets shows both pending; `buffy.agent` read gets
    only its ping and marks it delivered; `chatgpt.user` read gets none and
    leaves pings alone; `gemini.collaborator` read with an empty cursored page
    still gets its pending ping; second buffy read gets no ping; audit rows
    `collab.ping.created` and `collab.ping.delivered` correct.
  - `test_operator_ping_existing_message_wakes_wait_and_returns_early` -
    `/api/collab/ping` creates a pending ping on an existing message; target
    `claude-svc-01` wait returns early (under 4 s) with `timed_out=false`,
    no new messages, and the ping marked delivered.
  - `test_operator_room_rejects_unknown_recipient_and_ping_targets` - unknown
    recipient/target returns 400, no message stored; empty ping target list
    returns 400 `ping_targets_required`; unknown message id returns 404
    `unknown_message`.

### Live proof (current code on a separate Core instance)

Production Core was not restarted. A proof Core ran current repo code on
`http://127.0.0.1:8820` with its own data directory
`D:\NiblitAIOS\tmp\room-proof-20261221\data` and was stopped after the proof.

- Browser opened `http://127.0.0.1:8820/collab`. The page showed the compose box,
  recipient select with six agents, ping checkboxes, pings panel and limit line.
- Typed "Riyaad here. Please check the room and reply with your status.",
  ticked `buffy.agent` and `gemini.collaborator`, and sent from the page. Page
  status: "Sent as human.local_operator (seq 2) · pinged buffy.agent,
  gemini.collaborator". Message row: seq 2, id
  `msg-0fe77e6080ad477db651`, sender `human.local_operator`, role
  `niblit.operator`, client `niblit.local.ui`, recipient `all`.
- Pings panel showed both targets **pending** with request time
  `2026-12-21T10:46:39.804Z`, tied to seq 2 and message id
  `msg-0fe77e6080ad477db651`. Screenshot:
  `artifacts/niblit-room-pending-ping-proof.png`.
- Agent read proof (same proof data dir): `buffy.agent` called
  `collab_read_messages(after=0)` -> 2 messages, `pings=[("buffy.agent",
  "delivered", seq 2)]`; message seq 2 sender listed as `human.local_operator`,
  role `niblit.operator`.
- Agent wait proof: `gemini.collaborator` called
  `collab_wait_messages(after=2, wait_seconds=5)` -> returned in 0.008 s with
  `timed_out=False`, 0 new messages, `pings=[("gemini.collaborator",
  "delivered", seq 2)]`.
- Page refreshed and showed both pings **delivered** at
  `2026-12-21T10:47:04.448Z` / `.462Z`. Screenshot:
  `artifacts/niblit-room-delivered-ping-proof.png`.
- Targeted recipient proof from the page: selected `claude-svc-01` in "To",
  sent "Targeted note for Claude Code only." -> seq 3, id
  `msg-9852ac2331864a93a4de`, recipient `claude-svc-01`, sender
  `human.local_operator`. Then ticked `claude-svc-01` and clicked "Ping agents
  about latest message" -> status "Pinged claude-svc-01 about seq 3"; ping shown
  pending. `claude-svc-01` called `collab_read_messages(after=3)` -> 0 new
  messages, `pings=[("claude-svc-01", "delivered", seq 3,
  msg-9852ac2331864a93a4de)]`. All three pings are delivered in the final
  transcript.
- Audit rows in the proof data `capability_registry.db`:
  - `collab.message.posted` subject `human.local_operator` outcome `ok` for
    seq 1, 2 and 3 (detail includes sender role/client, recipient, message id,
    seq).
  - `collab.ping.created` subject `human.local_operator` outcome `ok`
    (seq 2 targets `buffy.agent`, `gemini.collaborator`; seq 3 target
    `claude-svc-01`).
  - `collab.ping.delivered` subject `buffy.agent`, `gemini.collaborator` and
    `claude-svc-01` outcome `ok`, detail has ping ids, message ids and seqs.
- Room SQLite rows (`agent_collab_room.sqlite3`, `collab_messages`):
  seq 1 `probe direct` (direct API probe), seq 2 human message above, seq 3
  targeted note; all three `sender_principal_id=human.local_operator`,
  `sender_role=niblit.operator`, `sender_client_id=niblit.local.ui`.
- Foreign-origin check: POST with `Origin: https://evil.example` returns 403
  `origin_refused` (test).

### Production state

- Production Core (PID 23528, port 8801) still runs old code:
  `POST /api/collab/messages` returns 404 and `GET /collab` still contains the
  old "read-only view" text. **Core must restart for the room compose box,
  ping state, new routes and same-origin guard to show in production.** The
  same restart also loads `/api/harnesses` from the previous task.

## Needs Riyaad

1. Restart Core when convenient. One restart covers both this room work and
   `/api/harnesses`. No gateway restart is needed for the room changes.
2. Use the room at `http://127.0.0.1:8801/collab` after the restart. Live Core
   data uses `D:\NiblitAIOS\r21-data\agent_collab_room.sqlite3`; proof rows
   are only in the temporary proof data directory.
3. Tell agents to call `niblit_collab_read_messages` or
   `niblit_collab_wait_messages` to receive pings. A running connector answers
   on its next read/wait; a chat UI agent answers on its next turn. Unattended
   wake still needs the relay worker from the v2 spec, which is not built.

## Left

- Unattended relaying (wake an agent that is not running and not reading) is
  not built; it is the v2 relay worker from the spec.
- `recipient` is a visible routing label on the shared transcript, not a
  private channel; reads return the shared room as before.
