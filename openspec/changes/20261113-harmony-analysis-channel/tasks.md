# 20261113-harmony-analysis-channel — tasks

## Phase 1

### 1.1 The channel decides
- [x] Failing tests first: analysis dropped, final kept, commentary kept, no control tokens unchanged
- [x] `strip_control_tokens`: the channel named after `<|channel|>` decides for the next `<|message|>`
- [x] A reply with nothing but analysis returns the analysis text (decision recorded in the proposal)

### 1.2 Docs
- [x] CHANGELOG entry under Unreleased

### Verification
- [x] `tests/test_harmony_analysis_channel.py`, `tests/test_marker_channel.py` and the backend suites green
- [x] Replies without an `analysis` channel compared old against new on 200,000 generated token strings (ad hoc, not a committed test): identical
- [x] `_split_reasoning` reads the kept text as before (`tests/test_reasoning_trace.py`)
- [x] Full sweep, classified against origin/main: the same 8 tests fail on both, none in the backend
- [ ] PR
- [ ] Live check on a gpt-oss route (operator's call): capture one raw reply, confirm it has the `analysis` / `final` shape, and that the answer arrives without the reasoning

## Deferred
- [ ] Analysis text into the reasoning trace
- [ ] A plain "(no answer)" for an empty reply; then drop the analysis-only fallback
