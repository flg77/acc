# How to point an OpenAI client at ACC

ACC's web GUI can serve the standard chat-completions API, so a client written
for OpenAI can send its work to a governed collective without changing code:
point its base URL at ACC and give it an ACC key.

This is the surface most likely to be pointed at by something you did not
write. It is **off by default**, it is not mounted at all until you configure a
key, and every key is a requester whose work stops at MEDIUM risk (D-014).

Change: `openspec/changes/20260829-openai-compat-server` (HG-24).

## 1. Make a key and register its digest

A key maps to a **principal** — the subject that is accountable for the work,
and whose memory scope the work runs in. ACC stores the SHA-256 digest of the
key, never the key, so a leaked configuration file does not leak a usable
credential.

```bash
KEY=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
DIGEST=$(printf '%s' "$KEY" | sha256sum | cut -d' ' -f1)
```

Give `$KEY` to the client (its secret store, not a file in its repository).
Give ACC the digest and a subject:

```bash
ACC_COMPAT_API_KEYS=<digest>:reporting-bot
```

Several keys are comma-separated: `<digest1>:reporting-bot,<digest2>:alice-notebook`.
The subject appears in traces and attribution as `compat:<subject>`.

A hand-off stays the key's. When the assistant passes a request to a
specialist, the specialist's turn and the assistant's review of its answer run
in the key's memory scope and under its ceiling, whichever operating mode the
hand-off ran in and whoever approved it. A note the specialist leaves for the
assistant (`[NOTE_FOR_ASSISTANT: …]`) is kept in that scope too.

The variable goes in the web GUI's environment (`.env` for the podman stack, a
Secret on Kubernetes). Restart the web GUI: the router is mounted, or not, at
start-up.

Check it:

```bash
acc-cli doctor --check compat
```

It says whether the endpoint is on and which subjects hold keys. It never prints
a key or a digest. It fails on an entry that is not a lowercase 64-character hex
digest — such an entry can never authenticate anyone, and the usual cause is the
key itself pasted where its digest belongs. If that happened, rotate the key.

## 2. Point the client at ACC

```python
from openai import OpenAI

client = OpenAI(base_url="http://<acc-host>:8080/v1", api_key=KEY)
reply = client.chat.completions.create(
    model="analyst",
    messages=[{"role": "user", "content": "Summarise yesterday's incidents."}],
)
print(reply.choices[0].message.content)
print(reply.usage)          # None when the agent did not report usage
```

`Authorization: Bearer <key>` and `x-api-key: <key>` both work.

If the web GUI sits behind oauth2-proxy, the proxy has to pass `/v1/` through
to it (for example with `--skip-auth-route=^/v1/`): the endpoint does its own
key authentication, and a client library cannot complete a browser login.

## 3. What `model` means

`model` names an ACC **role**, not a model. The client chooses who does the
work; which model that role runs on stays the deployment's decision.
`GET /v1/models` lists the roles.

## 4. What comes back

| Status | Meaning |
|---|---|
| 200 | The completion. `usage` holds this task's token counts. |
| 202 | The work is still running after 120 s. The body carries a `task_id`; poll it (below). The usual reason is a tool call waiting for a person on the oversight queue. |
| 400 | Malformed request, or `stream: true` — streaming is not supported, and says so rather than returning something that silently is not a stream. |
| 401 | No key, or an unknown one. |
| 403 | Refused: the role is HIGH risk or above (this endpoint cannot arrange oversight for it), the collective refused the work while doing it, or the key may not use eval mode (section 7). Nothing is returned that could be mistaken for an answer. |
| 424 | Eval mode only: the collective could not carry the task out (section 7). |
| 503 | No collective is attached, or no keys are configured. |

**`usage`** is the task's own count, summed over every model call it made —
including the follow-up turn that reads tool results. It is `null`, not zeros,
when the agent did not report usage (an agent older than 0.24, or a backend that
does not count tokens). A client that bills on it can tell "free" from
"unknown".

## 5. Polling a 202

```bash
curl -s -H "Authorization: Bearer $KEY" http://<acc-host>:8080/v1/tasks/<task_id>
```

```json
{
  "id": "…",
  "object": "chat.completion.task",
  "status": "awaiting_approval",
  "oversight_id": "ov-…",
  "waiting_on": {"summary": "shell_exec — list the build dir", "risk_level": "MEDIUM", "decide_by": 1790000000},
  "model": "analyst",
  "result": null,
  "expires_at": 1790086400
}
```

| `status` | Meaning |
|---|---|
| `running` | Still working, and no oversight row names this task. |
| `awaiting_approval` | A pending oversight row holds it. `oversight_id` and `waiting_on` say which and what; an operator decides in the TUI, the web GUI or `acc-cli oversight`. `decide_by` appears when the arbiter's heartbeat carries the row's deadline. |
| `completed` | `result` is the full chat-completion body, `usage` included. |
| `refused` | The collective refused it; `result.detail` says why. |
| `expired` | Nobody decided within an hour; the channel stopped waiting. |
| `failed` | The background wait failed; the web GUI log has the task id. |

A caller can poll only its own tasks. Another principal's task id, and an
unknown one, both answer 404 — a 403 would confirm the task exists.

`expires_at` is when the handle itself is forgotten (24 h after the 202). The
handle lives in the web GUI process: a restart loses it, and a second replica
does not see it.

## 6. Continuing a conversation

Send `X-ACC-Session: <id>` to name a thread. With it, ACC sends only the latest
user message and replays earlier turns from its own trace log; without it, the
whole `messages` array is joined into one turn. Never both — that would charge
the same turns twice. A session id names a thread, it does not open one: another
principal's thread replays empty.

## 7. Eval mode

An ordinary request returns the first reply of its task. When the assistant
hands the task to a specialist, that first reply is only the hand-off marker
(`[PROPOSE_ROUTE:…]`); the answer comes two turns later. A person in the TUI
follows the thread. An evaluation harness needs one answer, so it asks for eval
mode:

```json
{
  "model": "assistant",
  "messages": [{"role": "user", "content": "What is 17 * 3?"}],
  "acc": {"mode": "eval", "run_id": "gate-mini-20261111T0831Z", "wait_s": 900}
}
```

With the OpenAI Python client, pass it as `extra_body={"acc": {...}}`.

**Switch it on per key.** Eval mode is refused (403 `policy_violation`) unless
the key's subject is listed:

```bash
ACC_COMPAT_EVAL_SUBJECTS=inspect-evals        # comma list; empty by default
```

**What runs without a person.** The task runs in the `EVAL` operating mode:

| The assistant proposes | In eval mode |
|---|---|
| a hand-off (`route`), and the refine rounds of its review | runs |
| `spawn`, `infuse`, `lifecycle`, `role_update`, `publish`, `kg_share`, a role gap | declined and recorded |

A declined proposal is recorded (`eval_declined` on the bus and in the trace
log) and creates no oversight item and no plan card, so a run leaves the
operator's queue as it found it. A hand-off that ran is recorded in the
oversight history with the approver `eval-policy:<subject>`. Nothing else is
relaxed: the role risk check of this endpoint, the Cat-A/B/C rules and the gate
on tool calls apply as for any other request, and the task carries the key's
requester ceiling. Staff the roles the assistant routes to before the run;
eval mode does not start them.

**What comes back.** The answer once the task has settled:

| The task ended with | Response |
|---|---|
| a reply that handed nothing over | 200, that reply |
| an accepted review of the specialist's answer | 200, the assistant's review reply |
| only declined proposals | 200, the reply without its markers (it may be empty); `acc.declined` lists what was declined |
| an escalated review, or a blocked reply | 403 `policy_violation` with the reason |
| a hand-off to a role no agent holds, or one that could not be sent | 424 `task_failed` with the reason, within seconds |

`content` is the answer only: `PROPOSE_*` markers, the review verdict and
`<reasoning>` blocks are removed. Reasoning a model writes as plain text before
its answer cannot be told apart from the answer and stays.

`usage` is summed over every turn of the task (assistant, specialist, review),
and is `null` when any turn reported none. The body also carries an `acc` field,
on errors too:

```json
"acc": {
  "mode": "eval",
  "turns": [
    {"role": "assistant", "agent_id": "assistant-1", "tokens": 1020},
    {"role": "analyst", "agent_id": "analyst-1", "tokens": 310},
    {"role": "assistant", "agent_id": "assistant-1", "tokens": 505}
  ],
  "executed": ["route"],
  "declined": [],
  "review_rounds": 0,
  "settled_by": "review_accepted"
}
```

**`wait_s`** is how long the request blocks before it falls back to the 202
handle (above 0, at most 3600; 120 when omitted). A harness that cannot poll
sets it to its own timeout. A proxy in front of ACC must allow a response to
take that long.

**`run_id`** names the run (letters, digits and `. _ : -`, at most 128
characters). One run is one memory: its tasks can recall each other and nothing
else, not the operator's sessions and not an earlier run. Without a `run_id`
every request is a run of its own.

## 8. What it does not do

- Streaming.
- Embeddings and the other OpenAI routes.
- HIGH-risk roles — refused until completions have a pre-flight oversight gate.
- The `user` field does not change who is accountable: it is recorded as the
  application's end user on the trace, and the key's principal stays the
  requester.
