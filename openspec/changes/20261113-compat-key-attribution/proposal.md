# 20261113-compat-key-attribution — proposal

Stacked on `20261111-compat-eval-mode`, which found this and left it alone on
purpose ("Not in this change").

## Why

A key of the OpenAI-compatible endpoint maps to a principal. `Caller.attribution()`
describes it: `compat:<subject>`, source `compat_endpoint`, tier `requester`, ceiling
MEDIUM (D-014). `docs/howto-openai-compat.md` and the docstring of `chat_completions`
promise the same. The task on the bus said something else:

* `_make_dispatch` (`acc/webgui/routes_compat.py`) received the attribution and did
  not pass it to `WebPromptChannel`. With no requester given,
  `TUIPromptChannel.send` stamps `tui_attribution()`: the principal of the web GUI
  server process (`identity.current()`). On a host that is the OS account the web GUI
  runs as, and `_system_principal()` makes it an operator.
* So an ordinary compat task carried `requester_source: tui`, `requester_tier:
  operator`, `requester_ceiling: CRITICAL`, and `memory_scope.scope_key` gave it the
  pooled scope `tui`.

What followed from that, for every key:

* **One memory for everyone.** All keys, and the operator at the TUI, shared episode
  recall. A key's episodes were distillable into the durable notes the operator's
  prompts read, which `is_distillable` exists to prevent for unattended ingress.
* **Threads were not private.** Replay by `X-ACC-Session` filters on the scope, and
  the scope was the same for all keys: a key that named another key's session id, or
  a TUI session's, got its turns.
* **No requester ceiling.** D-014 refuses work above the ceiling outright. At
  CRITICAL nothing was above it: a HIGH proposal (`infuse`, `role_update`, `publish`,
  `plan`, `kg_share`) was handled like the operator's own (held in a plan card,
  queued, or run, as the role's operating mode decided), and a capability call above
  MEDIUM ran or went to the oversight gate instead of being refused.
* **The record named the wrong party.** The episode's requester, the trace's
  `user.id` (when the client sent no `user`), the requester on an oversight row and
  on the work board were the server account, not the key.

Eval mode (`20261111-compat-eval-mode`) already stamps the key principal for eval
requests. This change does it for every request.

## What changes

* `_make_dispatch` passes `attribution=attribution` to `WebPromptChannel`, as
  `_dispatch_eval` does. One line of behaviour; the next six items are what it
  switches on in code that already exists.
* **The hand-off carries the key's principal in every operating mode** (operator,
  2026-11-13). `_dispatch_route` already stamps what a route's `carry` holds, on the
  specialist's task and, through the hand-over block, on the review turn and on a
  refine round; until now only eval mode set a `carry`. `_handle_assistant_proposals`
  (`acc/agent.py`) now sets it on every `route` of a task whose `requester_source` is
  `compat_endpoint`, before anything stores the proposal. So it holds however the
  hand-off gets out: run at once, approved from the oversight queue, confirmed in an
  ASK_ONCE plan card, or parked until its role is spawned. Only the attribution keys
  travel; the mode and the per-run scope remain eval mode's.
* **A specialist's notes for the assistant take the scope of the task** (operator,
  2026-11-13). `_send_notes_to_assistant` (`acc/agent.py`) publishes each
  `[NOTE_FOR_ASSISTANT: …]` line as a lesson, and the assistant adopts it into its
  shared notes for the lesson's scope (`_adopt_lesson`, kept until six hours after the
  last note was added). The lesson carried the task's ceiling and the default scope
  `local`. It now carries `scope_key` of the task. For a hand-off that names no
  requester that is still `local`. For a carried one (a compat task, and an eval run
  since `20261111-compat-eval-mode`) it is the key's or the run's scope, so the note
  is read by that hand-off's review turn and by later requests in the same scope, and
  no longer by the assistant's unattributed work. This changes eval mode as well:
  a run's notes stay in the run.
* **TASK_ASSIGN of a compat request** carries `requested_by: compat:<subject>`,
  `requester_subject`, `requester_source: compat_endpoint`, `requester_key_id` (the
  first 12 hex characters of the key's SHA-256 digest, as eval tasks already carry),
  `requester_tier: requester`, `requester_ceiling: MEDIUM`. It no longer carries
  `requester_channel` or `requester_scope`.
* **Memory**: the scope is `compat_endpoint@compat:<subject>`, isolated per key.
  Recall, memory notes and peer lessons are read from that scope only. Episodes in
  it are never distilled into durable notes.
* **Thread replay**: a session replays only the turns written under the key's own
  scope. Another key's thread and the operator's replay empty.
* **Ceiling MEDIUM**: a proposal above it is refused in `cognitive_core` and named
  in the reasoning trace, never queued. A capability call above it is refused in
  `capability_dispatch`, never gated. Memory notes, peer lessons and knowledge-graph
  facts above MEDIUM are not read into the prompt.
* **Records**: the episode's `requester`, the trace's `user.id` (without a `user`
  field), the requester and ceiling on an oversight row, the work board and the RDF
  provenance name `compat:<subject>`.
* **Per-person credentials**: an `auth: oauth` MCP serves the credential of the
  task's requester (`credentials.live.serving`). That was the server account's and is
  now `compat:<subject>`'s, which has none until one is minted for it.

## What an existing caller sees after the upgrade

* **Its earlier history is gone from recall.** Episodes written before the upgrade
  keep the scope `tui`; a scope is applied when an episode is written and never
  re-derived (`acc/memory_scope.py`). The key starts with an empty memory. The
  operator at the TUI keeps those episodes.
* **A thread started before the upgrade starts again.** Its recorded turns carry the
  scope `tui`, so the first request after the upgrade with the same `X-ACC-Session`
  replays nothing. Turns from then on replay as before.
* **It no longer reads the operator's memory**, or another key's: no "prior episode"
  from a TUI session, no durable note distilled from the operator's work.
* **Work above MEDIUM is refused.** A role that proposed `infuse` or `role_update`
  for a compat request used to produce a plan card or an oversight item; the proposal
  is now dropped with the reason in the reasoning trace. A HIGH or CRITICAL tool call
  used to run, or to wait on the oversight queue behind a 202 handle, as the role's
  grants and operating mode decided; it is now refused before either, and the reply
  says so in the tool's outcome. `route`, `spawn`, `role_gap` and the lifecycle
  proposals are at or below MEDIUM by default and behave as before.
* **A specialist it is handed to works under the same limits.** The specialist's
  turn used to be unattributed: scope `local`, its role's grants the only limit. It
  now recalls and stores in the key's scope, and its tool calls and proposals above
  MEDIUM are refused. A hand-off that relied on a HIGH tool of the specialist's role
  (a shell or deploy skill, say) gets a refusal in that tool's outcome instead. The
  review turn is held to the same scope and ceiling.
* **An `auth: oauth` MCP has no credential for the key** until an operator connects
  one for `compat:<subject>` (`acc-cli oauth connect <provider> --for
  compat:<subject>`). Until then the call fails with that instruction.
* **Nothing changes in the response shape**, the status codes, the poll route (it
  already keyed on `compat:<subject>`), the EU AI Act refusal for HIGH-risk roles, or
  eval mode.

## What does not change

* The TUI and the Web GUI. A web session passes `user`, never `attribution`.
* Eval mode. It already carried the key principal, with a scope per run inside the
  key's scope; an ordinary request and an eval run of the same key still do not share
  a memory.
* `Caller.attribution()`. The fix uses it as it is.

## Not in this change

* **Hand-offs of the other surfaces.** A hand-off of a TUI, Web GUI, Slack, voice,
  webhook or subscription task still names no requester: the specialist's turn is
  unattributed, as before. The operator's decision was about the compat endpoint, and
  carrying it elsewhere changes more (a TUI hand-off's episode would move from `local`
  to `tui`, a Slack requester's specialist would be held to MEDIUM). Not decided.
* **An adopted note in an isolated scope.** Reflection never distils an isolated
  scope's episodes into notes (`is_distillable`). Adoption of a specialist's note is a
  different path and now writes into the key's scope: only that key's requests read
  it, and what a key can put there is what a specialist wrote while serving it.
  Whether isolated scopes should adopt peer notes at all is left as it is.
* **The lesson's `source_requesters`** stays empty, as before. Only the scope follows
  the task.
* No migration of earlier episodes or trace-log turns into the key's scope. Nothing
  recorded which key sent them: they all carry the server account.
* No per-key ceiling. Every key is a requester at the tier default; narrowing one key
  further is an admission (`Grant.ceiling`) the endpoint does not read.
