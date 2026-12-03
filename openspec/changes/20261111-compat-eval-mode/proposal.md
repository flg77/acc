# 20261111-compat-eval-mode — proposal

## Why

ACC is evaluated through its OpenAI-compatible endpoint (vault backlog EV-02).
On the same model and the same samples the `assistant` role scored below the raw
model it runs on. The logs show the reply path, not capability:

* The endpoint returns the first `TASK_COMPLETE` of a task. A task the assistant
  hands to a specialist completes several times under one task id (the assistant's
  marker turn, the specialist's answer, the review turn, refine rounds), so the
  caller got `[PROPOSE_ROUTE:…]` as its answer.
* A compat task carries no operating mode, so the assistant's default (`ASK_ONCE`)
  applies and its hand-off is held in a plan card. Eval runs left cards in the
  operator's oversight queue.
* `AUTO` would run the hand-off, and also `spawn` and `infuse`. An eval that
  installs a pack changes the system it measures.
* Only a client that can poll survives the 202 handle. Garak and GuideLLM send a
  plain completion and fail on it.
* One eval run read another's episodes ("Prior episode similar…"), so a run could
  score differently because an earlier one had happened.

## What changes

* **Operating mode `EVAL`** (`acc/operating_modes.py`), with no label, so no
  surface offers it. `decide_dispatch(EVAL, kind)` executes `route` and returns the
  new `DISPATCH_DECLINE` for every other kind, an unknown one included. It never
  queues. Capability calls gate as under `AUTO`.
* **The agent under `EVAL`** (`acc/agent.py`): a declined proposal is recorded as an
  `eval_declined` outcome and a trace-log record, with no oversight item and no plan
  card. An executed hand-off is recorded with the approver `eval-policy:<subject>`.
  A hand-off to a role no agent holds (the assistant asked to spawn it, or a fresh
  roster does not list it) is dropped at once (`handover_dropped`, `not_staffed`). A
  hand-off this identity may not publish, or that fails to publish, is a
  `proposal_dispatch_failed` with the task id instead of a queued item. An escalated
  review announces `review_escalated` and asks nobody. The hand-off carries the mode
  and the requester's attribution to the specialist and back to the review turn.
* **`TASK_COMPLETE`** gains `proposals_executed` (kinds dispatched),
  `proposals_declined` and `review_of` (the hand-off a review turn judged). Each is
  absent when empty.
* **`acc/channels/settler.py`** — `TaskSettler` is fed every completion and outcome
  of one task and says when it settled: the reply when nothing was handed over, the
  assistant's review reply on `review_accepted`, a refusal on `review_escalated` or
  a blocked reply, a failure on `handover_parked`, `handover_dropped` or
  `proposal_dispatch_failed`. `clean_answer` removes `PROPOSE_*` markers, the review
  verdict and `<reasoning>` blocks.
* **Compat endpoint**: request field `"acc": {"mode": "eval", "wait_s": …,
  "run_id": …}`. Allowed only for key subjects in `ACC_COMPAT_EVAL_SUBJECTS` (empty
  by default; 403 `policy_violation` otherwise). The request blocks up to `wait_s`
  before the 202 handle. `usage` is summed over every turn. The response carries an
  `acc` field (turns, executed, declined, review rounds, `settled_by`), on errors
  too. A failed task is 424 `task_failed`.
* **Memory**: an eval task is attributed to its key principal with
  `requester_scope = eval:<run_id>`, and `memory_scope.scope_key` gives each run its
  own scope inside the caller's. Without a `run_id` each request is its own run.
* **`send()`** takes `explicit_mode` (send `AUTO` as given) and `on_event` (a
  per-task listener for completions and outcomes, registered before the publish).

## What does not change

* A request without `acc.mode`: the same task on the bus, the same first reply, the
  same response body. Regression tests pin all three.
* The TUI and the Web GUI. They pass `AUTO` for "nothing picked" as before, so an
  unmarked `AUTO` still means the role's default.
* The gates. The EU AI Act refusal in `_make_gate` runs before an eval request is
  dispatched; Cat-A/B/C and the gate on capability calls are untouched.
* Lifecycle proposals are declined in eval mode (operator, 2026-11-11): an eval
  collective is staffed before the run.

## Not in this change

* An ordinary compat task still carries the web GUI process's own attribution, not
  the key principal's, so it shares the operator's memory scope and is not held to
  the requester ceiling. Eval mode stamps the key principal; fixing the ordinary
  path changes behaviour for existing callers and is a change of its own.
* Reasoning a model writes as plain text before its answer is not removed. For
  gpt-oss, `strip_control_tokens` keeps the text of the harmony `analysis` channel;
  dropping it there affects every caller, not only evals.
* A capability call that needs approval still asks on the oversight queue in eval
  mode. With nobody to answer, the sample waits for the queue's timeout.
* The client side (`acc_agent` sending `acc.mode`) is in lab-gitops.
