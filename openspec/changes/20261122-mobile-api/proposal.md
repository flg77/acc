# 20261122-mobile-api — proposal

## Why

The acc-mobile app (vault proposal 064, repo `flg77/acc-mobile`) lets a person
continue their own ACC sessions and answer pending decisions from a phone. The
WebGUI already holds prompts, threads and oversight, but it has no HTTP way to
list or read sessions, and no notion of whose session is whose: the agent wrote
`prompt_in` without the requester, so every live session read as
`unattributed`.

## What changes

* **`acc/agent.py` `_tracelog_prompt_in`**: when the task names a requester,
  the `prompt_in` record carries `requested_by`. `sessions.index()` already takes
  the owner from the first record that names one, so a WebGUI session is now
  owned by `webgui:<user>`. A task with no requester writes no field.
* **`acc/sessions.py` `get()`**: one session's summary, or None.
* **`acc/webgui/routes_mobile.py`**: the `/api/m` router, mounted only when
  `ACC_WEBGUI_MOBILE` is on. Every endpoint needs an authenticated viewer.
  * `GET /api/m/instance` returns the API version, auth mode, user, role and owner string.
  * `GET /api/m/sessions` lists the caller's sessions, newest first.
  * `GET /api/m/sessions/{id}?after=<seq>` returns the summary plus the prompt and
    reply turns. `seq` is the position in the append-only trace log.
* **Sessions are personal.** Owner must equal `webgui:<user>`. Someone else's
  session answers 404, the same as a missing one. Operator tier does not widen
  this. The full view stays on the WebGUI and the TUI.

## Slice 2 — send a turn

* `POST /api/m/sessions` starts a conversation. The **server names it**
  (`sess-<12 hex>`), so a client cannot pick an id that someone else's session
  already uses.
* `POST /api/m/sessions/{id}/turn` continues one of the caller's sessions.
  Someone else's session gets the same 404 as a missing one, and nothing is
  published.
* Both need operator tier, like `POST /api/prompt`. Both answer **202 with a
  task handle** at once, so the phone never holds a request open. The reply is
  collected in the background for up to an hour, long enough for a gate on the
  oversight queue to be decided.
* `GET /api/m/tasks/{id}` reports one of these statuses:
  * `running`
  * `completed`
  * `refused` (blocked by governance)
  * `expired`
  * `failed`

  The result carries output, block reason, heading and asks. Only the sender can
  poll a handle.
* Handles are in-process, like `/v1`'s (`PendingStore`). A restart loses the
  handle but never the reply, which is in the session's trace log and visible
  through the transcript route.

## Slice 3 — the event stream

* `GET /api/m/events?after=<cursor>&wait=<s>` returns the caller's events after
  the cursor. If there are none yet, it waits up to `wait` seconds (at most 30)
  for one to arrive.
* Event types:
  * `task.progress`: the step, the total and the label, from TASK_PROGRESS.
  * `task.done`: the final status of a handle.
* One counter numbers every event, so the cursor is a single int. A phone that
  drops off the network comes back with its cursor and gets exactly what it
  missed.
* Each person keeps the last 500 events. A client whose cursor is older than
  the oldest event still kept gets `reset: true`, and refetches over REST
  instead of being handed a gap.
* **A long poll, not a WebSocket or SSE.** It resumes by cursor, works through
  any proxy, and needs no client library. A socket can be layered on the same
  `EventLog` later.
* In-process, like the task handles. A restart or a second replica loses the
  buffer, which the client sees as `reset`.
* **Resume is dropped from the mobile API.** `sessions.resume()` starts a
  linked child session, but `thread_continuity.replay_block` does not follow
  `resumed_from`. A resumed session would start without the earlier turns,
  while `POST /sessions/{id}/turn` already continues a session in place with
  full context.

## Slice 4 — decisions

* `GET /api/m/decisions` lists the pending oversight rows raised on the
  caller's own work. The arbiter's heartbeat already carries each row's
  `requester`, which is the same `webgui:<user>` that owns a session. Each row
  shows:
  * the summary and risk level
  * the deadline (`decide_by_ms`)
  * how many approvals are needed and how many it has
  * the question, if the agent asked one
  * the masked evidence
* `POST /api/m/decisions/{id}` approves, rejects or answers one of them. It
  needs operator tier and calls `routes_action.oversight_decision` itself, so
  the queue and the audit record cannot tell it from the Compliance screen. A
  row raised on someone else's work answers 404, the same as a missing one,
  and publishes nothing.
* `ObserverHub.add_snapshot_listener` is a small hook in the drain loop. A
  listener that raises is logged, and the fan-out carries on.
  `routes_mobile.DecisionWatcher` compares each snapshot's pending rows with
  the previous one and sends `decision.raised` / `decision.settled` to the
  requester's stream.
  * A settled row's status and answer come from `oversight_recent_items`. If
    the row left the queue without appearing there, the status is `""`.
  * After a start, the first snapshot raises every row already pending. Clients
    key on `oversight_id`.
* Delegated rows (`20260925-decisions-that-wait-and-move`) come in slice 7.
* The approval records `approver_id=webgui:<user>`, the same as the WebGUI's.
  Slice 6 keeps it (see there) and adds the device.

## Slice 5 — devices and push

* `POST /api/m/devices` takes `{platform: ios|android, push_token, name}` and
  registers the caller's phone. `GET` lists the caller's phones and
  `DELETE /api/m/devices/{id}` removes one.
  * A viewer may register: being told a decision waits is not deciding it.
  * The token is never echoed back.
  * Someone else's device answers 404.
* **One token, one person.** Re-registering refreshes the entry. A token held
  by someone else moves to the caller, which is what happens when a phone signs
  in as a different user.
* At most 10 devices per person. The 11th registration gets a 409.
* `acc/webgui/mobile_push.py` keeps the registry in one JSON file
  (`ACC_WEBGUI_MOBILE_DEVICES`, mode 0600, written atomically). Unlike task
  handles, losing it on a restart would silently stop every notification. An
  unreadable file is refused rather than overwritten.
* **Push carries no content.** When a snapshot raises decisions on someone's
  work, their devices get one notice per snapshot:
  `{platform, token, kind: "decision", count, instance}`. It never carries a
  summary, a prompt or evidence. The app pulls the details over the
  authenticated API once unlocked.
* **ACC holds no APNs or FCM keys.** The notice is POSTed to
  `ACC_WEBGUI_PUSH_URL`, which is the acc-connect relay's push proxy in
  acc-mobile (064 Phase 4), with an optional bearer `ACC_WEBGUI_PUSH_TOKEN`.
  Responses:
  * 2xx: delivered.
  * 410: the token is gone, and the device is removed.
  * Anything else: retried twice (1 s, 4 s), then logged.
* Unset means push is off; the stream still works. A push that never arrives
  changes nothing about the decision, whose deadline is the queue's.

## Slice 6 — a paired phone

* **Pairing.** Signed in the usual way, the app calls `POST /api/m/token` with
  `{device_id, step_up_jwk}` and a `DPoP` proof (RFC 9449). The proof's key, an
  EC P-256 key the phone keeps in the Secure Enclave / Keystore, becomes the
  device's (`dpop_jkt`, its RFC 7638 thumbprint). `step_up_jwk` is a second
  public key the phone can use only after a biometric check. Pairing again
  replaces both keys.
* **The token** is HS256 under its own issuer, signed with
  `ACC_WEBGUI_MOBILE_SECRET`, and names `sub`, `role`, the device and
  `cnf.jkt`. It is sent as `Authorization: DPoP <token>`; the WebGUI's other
  auth reads only `Bearer`, so the token opens `/api/m` and nothing else.
  * Every call carries a fresh proof: method, path, `ath` (the token's hash),
    `iat` within 60 s, and a `jti` used once. `htu` is compared by path,
    because behind a Route the WebGUI does not see the scheme and host the
    phone used, and a token works on one instance only.
  * Every call also looks the device up, so removing it (or pairing it again)
    ends the token at once.
  * One hour, refreshed with itself up to 30 days after the sign-in that
    paired the phone. The role is copied from that sign-in.
  * A paired phone that registers again updates its own entry, so a rotated
    push token keeps the pairing.
* **Step-up.** A paired phone approving a HIGH, CRITICAL or UNACCEPTABLE row
  sends `ACC-Step-Up`, a JWS (`typ: acc-step-up+jwt`) from the biometric key
  over `{oversight_id, decision, answer, iat, jti}`. Without it the answer is
  403 `step_up_required`. A phone paired without the key gets
  `step_up_unavailable` and approves on the WebGUI. Rejecting, and lower
  risks, need nothing.
  * Only paired phones are asked. Whoever signs in to the WebGUI directly can
    approve on its Compliance screen anyway; the step-up guards the unlocked
    phone in someone else's hand.
  * ACC sees a signature, not a fingerprint. That the key is biometric-gated
    is the app's promise until key attestation (App Attest / Play Integrity)
    is checked.
* **The approver stays `webgui:<user>`**, not `mobile:<sub>:<device>` as
  planned. A two-approver row counts distinct `approver_id`s, so a per-device
  id would let one person approve twice. The decision carries
  `approver_device` instead.

## Slice 7 — delegated decisions

* A row is for me when it was raised on my work (`relation: mine`) or its
  **latest** delegation names me or my tier (`relation: delegated`), matched
  as the TUI's panel matches (`acc.tui.acc_prompt.is_for_viewer`, people by
  `person_of`). Each row carries `delegated_to` / `delegated_by`.
* **Visibility, never authority**, as in UX-06: the requester keeps seeing a
  row they handed on, and an operator may decide a row handed to them.
* An operator hands a row on with `decision: DELEGATE`, `delegate_to` (a
  person such as `webgui:alice`, or a tier) and `reason` as the note. It is
  published as `acc-cli oversight delegate` publishes it; the agents record it
  and the row stays pending. Handing on approves nothing, so a paired phone
  needs no step-up for it; the payload carries `approver_device`.
* The stream sends `decision.raised` (with `relation`) to whoever a row newly
  reaches, `decision.delegated` (`to`, `by`) to everyone who had it when it is
  handed on, and `decision.settled` to everyone who had it.
* **A tier is not a list of people.** The WebGUI knows who is at a tier only
  when they sign in, so a row handed to a tier reaches the stream and push of
  people at that tier who registered a phone (the device records the tier at
  registration). `GET /decisions` shows it to everyone at the tier.

## Not in this slice

These are the next slices, in this order:
1. Running the push gateway (acc-mobile `relay/`, built on branch `feat/push-gateway`) with real APNs/FCM credentials on bb3.
2. Key attestation at pairing, so a step-up key is known to be biometric-gated.

## Open

* **A TUI session's owner is not `webgui:<user>`.** Continuing a TUI session on
  the phone (064 G1) needs the person's TUI identity and their WebGUI identity
  linked. This is not decided.
* `sessions.index()` reads every trace file on each list call. That is acceptable
  for the edge and for bb3, and needs an index before it runs at fleet scale.
