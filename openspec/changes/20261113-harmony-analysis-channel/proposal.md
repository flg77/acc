# 20261113-harmony-analysis-channel — proposal

Follows `20260913-the-marker-channel` (MC-04), which introduced
`strip_control_tokens`.

## Why

gpt-oss speaks the harmony format and writes one message per channel: its
reasoning on `analysis`, tool calls and preambles on `commentary`, the answer on
`final`.

```
<|channel|>analysis<|message|>We have a simple multiplication. We will compute 17*3 = 51.<|end|><|start|>assistant<|channel|>final<|message|>51
```

`strip_control_tokens` (`acc/backends/llm_openai_compat.py`) keeps the text
before the first control token plus every segment that follows a `<|message|>`,
whatever channel the segment belongs to. That reply comes out as

```
We have a simple multiplication. We will compute 17*3 = 51.51
```

the model's reasoning, then its answer. An exact-match scorer fails it, an
operator reads the reasoning as part of the reply, and a JSON object on the
`final` channel no longer parses, so it arrives as text.

Evaluation runs through the compat endpoint logged this for the assistant role
on gpt-oss-120b:

```
We have a simple multiplication. Prior episode similar. We'll compute 17*3 = 51.\n51
```

The defect is reproduced on the constructed reply above. It is the likely source
of the logged answer, but that is not proven: no raw reply was captured, and the
log has a line break between the reasoning and the answer where the function
joins segments without one. Either the raw reply had the line break inside a
segment, or it did not have this shape.

## What changes

### Phase 1 (this ship)

* **The channel name decides what is kept.** The channel is the first word after
  `<|channel|>` and belongs to the one `<|message|>` that follows it. A message
  on `analysis` is dropped. A message on any other channel, or on none, is kept
  as before, and so is the text before the first control token.
* **A reply with nothing but analysis returns the analysis text.** An empty reply
  does not stay empty: `_extract_output_text` (`acc/cognitive_core.py`) replaces
  it with a dump of the response dict, `{"content": "", "usage": {...}}`, and the
  TUI, the web GUI and the compat endpoint show that as the answer. The reasoning
  is the model's only text and is what this reply returned before, so no reply
  that produced text now produces none. The cost: in this one case the reasoning
  still stands in for the answer, unmarked.

### Deferred

* Showing the analysis text in the reasoning trace (`CognitiveResult.reasoning`)
  instead of dropping it. The backend would have to return it beside the content.
* A plain "(no answer)" for an empty reply instead of the dump of the response
  dict. With that in place the analysis-only fallback could go.
* Channel names that arrive without their control tokens
  (`analysis...assistantfinal...`), which some servers produce when they strip
  special tokens.

## Impact

* **Affected code:** `acc/backends/llm_openai_compat.py` (`strip_control_tokens`,
  one capture group added to `_CONTROL_TOKEN_RE`), `CHANGELOG.md`.
* **New env knobs:** none.
* **Tests:** `tests/test_harmony_analysis_channel.py` (12).
* **Backward compatibility:** the function serves every reply of the
  openai-compatible backend, so the change reaches the TUI, the web GUI and the
  compat endpoint, not only evals. A reply that names no `analysis` channel is
  unchanged. A reply that does loses the analysis text whenever anything else is
  left to return. `_split_reasoning` works on `<reasoning>` tags in the kept
  text and is not touched.

## What stays open after Phase 1

* The link to the logged answer. A live check captures one raw gpt-oss reply and
  compares it with the stripped one.
* Reasoning that reaches `content` with no channel in front of it (the text
  before the first control token) is kept: nothing names its channel.
