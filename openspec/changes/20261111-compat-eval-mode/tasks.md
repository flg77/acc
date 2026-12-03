# 20261111-compat-eval-mode — tasks

Vault backlog EV-02 (`20-backlog/evals`), lane B1 of EV-01, with the 2026-11-10 amendment.

- [x] `send()`: `explicit_mode` and `on_event`; `NATSObserver.register_task_event_listener`
- [x] `MODE_EVAL`; `decide_dispatch` table with `DISPATCH_DECLINE`; a test for every kind
- [x] agent under `EVAL`: `eval_declined`, approver `eval-policy:<subject>`, no oversight item or plan card, fast failure for an unstaffed or unpublishable hand-off, an escalation that asks nobody
- [x] hand-off carries the mode and the requester to the specialist and the review turn
- [x] `TASK_COMPLETE`: `proposals_executed`, `proposals_declined`, `review_of`
- [x] `TaskSettler` and `clean_answer`; a test per settle row
- [x] compat: `acc.mode`, `ACC_COMPAT_EVAL_SUBJECTS`, settled dispatch, summed `usage`, the `acc` field, `wait_s`, 424 `task_failed`
- [x] memory scope per `run_id`
- [x] regression: a request without `acc.mode` is unchanged (bus payload, first reply, response body)
- [x] `docs/howto-openai-compat.md` section 7
- [ ] PR
- [ ] lighthouse: deploy, set `ACC_COMPAT_EVAL_SUBJECTS`, staff the roles the assistant routes to, run the `gate-mini` suite for `acc/assistant@gpt-oss-120b`; answers are no longer markers and the oversight queue length is unchanged
- [ ] lab-gitops: `acc_agent` sends `acc.mode` and stores the `acc` field
