# 20261113-compat-key-attribution — tasks

Follow-up to `20261111-compat-eval-mode` (its "Not in this change", first item).

- [x] confirm the defect: an ordinary compat TASK_ASSIGN carries the web GUI process's principal (`tui`, operator, CRITICAL, scope `tui`)
- [x] failing test first: `tests/test_compat_key_attribution.py` (the task on the bus, the ceiling, the memory scope, thread replay, what the agent's core does with the task)
- [x] `_make_dispatch` passes `attribution` to `WebPromptChannel`
- [x] `test_its_task_carries_nothing_new` in `tests/test_compat_eval_mode.py` updated on purpose (renamed `test_its_task_carries_nothing_of_eval_mode`; the reason is in the test)
- [x] CHANGELOG entry with the upgrade note
- [x] PR #610, stacked on #609
- [x] operator decision (2026-11-13): the hand-off to a specialist carries the key's attribution for every compat task, not only in eval mode
- [x] failing test first, then `_handle_assistant_proposals` sets the `carry` on a compat task's `route`: run at once, approved from the queue, confirmed in a plan card, parked for a spawn, the review turn, a refine round; other surfaces unchanged
- [x] operator decision (2026-11-13): a specialist's notes for the assistant take the scope of the task that produced them (they went to `local`, for compat and eval hand-offs too)
- [x] failing test first, then `_send_notes_to_assistant` sets `scope=scope_key(task)`: the review turn reads the note, another key and unattributed work do not, adoption writes into the key's shared notes, an eval run's note stays in the run, an unattributed hand-off's note stays in `local`
- [ ] operator decision: hand-offs of the other attributed surfaces (Slack, webhook, subscription, Web GUI, TUI) still name no requester
- [ ] lighthouse: after deploy, one ordinary request per key; the task in the signal log names `compat:<subject>` with ceiling MEDIUM, a hand-off the assistant makes for it names the same requester on the specialist's task, and a second key naming the first key's `X-ACC-Session` gets no earlier turns
