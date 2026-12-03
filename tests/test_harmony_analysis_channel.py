"""The harmony ``analysis`` channel is the model's reasoning, not its answer.

gpt-oss writes one message per channel::

    <|channel|>analysis<|message|>{reasoning}<|end|>
    <|start|>assistant<|channel|>final<|message|>{answer}

``strip_control_tokens`` kept every ``<|message|>`` segment whatever channel it
belonged to, so that reply came out as ``{reasoning}{answer}`` -- ``We have a
simple multiplication. We will compute 17*3 = 51.51`` -- on every surface that
reads the backend's reply.  The channel name now decides what is kept.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from acc.backends.llm_openai_compat import OpenAICompatBackend, strip_control_tokens
from acc.capability_dispatch import parse_invocations
from acc.cognitive_core import _split_reasoning

ANALYSIS = "We have a simple multiplication. We will compute 17*3 = 51."
REPLY = (
    f"<|channel|>analysis<|message|>{ANALYSIS}<|end|>"
    "<|start|>assistant<|channel|>final<|message|>51"
)
USAGE = {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}


# ---------------------------------------------------------------------------
# the channel decides
# ---------------------------------------------------------------------------


def test_an_analysis_segment_is_dropped():
    assert "multiplication" not in strip_control_tokens(REPLY)


def test_a_final_segment_is_kept():
    assert strip_control_tokens(REPLY) == "51"


def test_a_commentary_segment_is_kept():
    """Commentary carries the tool markers -- the reason the function exists."""
    raw = (
        "<|channel|>analysis<|message|>I should look the weather up.<|end|>"
        '<|start|>assistant<|channel|>commentary<|message|>[MCP: w.get_weather {"city": "NY"}]<|call|>'
    )
    kept = strip_control_tokens(raw)
    assert kept == '[MCP: w.get_weather {"city": "NY"}]'
    assert [i.target for i in parse_invocations(kept)] == ["w.get_weather"]


def test_a_commentary_header_with_a_recipient_is_still_commentary():
    """The channel is the first word of its header; harmony may add a recipient."""
    raw = (
        "<|channel|>analysis<|message|>Call the tool.<|end|>"
        "<|start|>assistant<|channel|>commentary to=functions.get_weather "
        '<|constrain|>json<|message|>{"city": "NY"}<|call|>'
    )
    assert strip_control_tokens(raw) == '{"city": "NY"}'


def test_text_before_the_first_token_is_kept_when_analysis_follows():
    raw = "51<|start|>assistant<|channel|>analysis<|message|>Checking: 17*3 = 51.<|end|>"
    assert strip_control_tokens(raw) == "51"


def test_a_message_without_a_channel_is_kept_after_an_analysis_message():
    """A channel belongs to its own message, not to the ones after it."""
    raw = "<|channel|>analysis<|message|>Thinking.<|end|><|start|>assistant<|message|>51<|end|>"
    assert strip_control_tokens(raw) == "51"


def test_text_without_control_tokens_is_returned_unchanged():
    assert strip_control_tokens("analysis: 17*3 = 51") == "analysis: 17*3 = 51"
    assert strip_control_tokens(ANALYSIS + "\n51") == ANALYSIS + "\n51"


# ---------------------------------------------------------------------------
# a reply with nothing but analysis
# ---------------------------------------------------------------------------


def test_a_reply_with_only_analysis_falls_back_to_the_analysis_text():
    """Decided, not accidental: the reasoning is the model's only text.

    An empty ``content`` does not stay empty downstream -- ``_extract_output_text``
    replaces it with a dump of ``{"content": "", "usage": {...}}``, which the
    operator and a scorer then read as the answer.  The reasoning is the better
    of two wrong answers, and it is what this reply returned before.
    """
    raw = f"<|channel|>analysis<|message|>{ANALYSIS}<|end|>"
    assert strip_control_tokens(raw) == ANALYSIS


def test_an_empty_final_also_falls_back_to_the_analysis_text():
    """Cut off right after the final header: still nothing else to show."""
    raw = f"<|channel|>analysis<|message|>{ANALYSIS}<|end|><|start|>assistant<|channel|>final<|message|>"
    assert strip_control_tokens(raw) == ANALYSIS


# ---------------------------------------------------------------------------
# through the backend, and into the reasoning trace
# ---------------------------------------------------------------------------


def _client(content: str):
    resp = MagicMock(status_code=200)
    resp.json.return_value = {"choices": [{"message": {"content": content}}], "usage": USAGE}
    mock = MagicMock()
    mock.return_value.__aenter__ = AsyncMock(return_value=MagicMock(post=AsyncMock(return_value=resp)))
    mock.return_value.__aexit__ = AsyncMock(return_value=False)
    return mock


async def _complete(content: str) -> dict:
    with patch("httpx.AsyncClient", _client(content)):
        return await OpenAICompatBackend(base_url="http://gw:8022/v1", model="m").complete("sys", "usr")


@pytest.mark.asyncio
async def test_the_backend_reply_is_the_final_answer():
    assert await _complete(REPLY) == {"content": "51", "usage": USAGE}


@pytest.mark.asyncio
async def test_a_json_object_on_the_final_channel_is_the_models_dict():
    """With the reasoning in front of it the object did not parse and came back as text."""
    raw = (
        "<|channel|>analysis<|message|>Return the object.<|end|>"
        '<|start|>assistant<|channel|>final<|message|>{"answer": 51}'
    )
    assert await _complete(raw) == {"answer": 51, "usage": USAGE}


def test_a_reasoning_block_in_the_final_answer_still_splits():
    """``_split_reasoning`` reads ``<reasoning>`` tags in the kept text, not channels."""
    raw = (
        "<|channel|>analysis<|message|>Hidden.<|end|>"
        "<|start|>assistant<|channel|>final<|message|><reasoning>Plan: multiply.</reasoning>51"
    )
    assert _split_reasoning(strip_control_tokens(raw)) == ("Plan: multiply.", "51")
