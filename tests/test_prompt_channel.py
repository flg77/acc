"""Unit tests for :class:`acc.channels.tui.TUIPromptChannel`.

Covers the four channel-level invariants the prompt pane (and any
future Slack / Telegram adapter) depends on:

1. ``send`` publishes a TASK_ASSIGN whose payload carries the canonical
   fields + a fresh UUID hex ``task_id``.
2. ``receive`` correlates by ``task_id`` — only the matching
   TASK_COMPLETE resolves the future, neighbouring messages are
   silently routed to other listeners.
3. ``receive`` raises :class:`asyncio.TimeoutError` when no reply
   arrives in time, and cleans up the listener registration.
4. ``target_agent_id=None`` (default) omits the field from the
   payload entirely — back-compat with pre-PR-B agents that never
   knew the field existed.

The observer is mocked end-to-end so these tests run without a live
NATS server.
"""

from __future__ import annotations

import asyncio

import pytest

from acc.channels import PromptResponse, TUIPromptChannel
from acc.signals import SIG_TASK_ASSIGN


class _StubObserver:
    """Minimal NATSObserver stand-in.

    Exposes the surface TUIPromptChannel touches: ``publish``,
    ``register_task_listener``, ``unregister_task_listener``.
    Records every publish so tests can assert on the wire payload.
    """

    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []
        self._listeners: dict[str, asyncio.Future] = {}
        self._progress_listeners: dict[str, list] = {}

    async def publish(self, subject: str, payload: dict) -> None:
        self.published.append((subject, payload))

    def register_task_listener(self, task_id, future) -> None:
        self._listeners[task_id] = future

    def unregister_task_listener(self, task_id) -> None:
        self._listeners.pop(task_id, None)

    # PR-progress: progress listener registry (mirrors NATSObserver
    # surface — channel auto-registers when on_progress callback set).
    def register_task_progress_listener(self, task_id, callback) -> None:
        self._progress_listeners.setdefault(task_id, []).append(callback)

    def unregister_task_progress_listener(self, task_id) -> None:
        self._progress_listeners.pop(task_id, None)

    def deliver(self, task_id: str, data: dict) -> None:
        """Mimic the observer's TASK_COMPLETE fan-out for tests."""
        future = self._listeners.pop(task_id, None)
        if future is not None and not future.done():
            future.set_result(data)


@pytest.mark.asyncio
async def test_send_publishes_task_assign_with_fresh_task_id():
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")

    task_id = await channel.send(
        prompt="hello",
        target_role="coding_agent",
        target_agent_id="coding_agent-deadbeef",
    )

    assert task_id and len(task_id) >= 16  # UUID hex is 32 chars
    assert len(obs.published) == 1
    subject, payload = obs.published[0]
    assert subject == "acc.sol-test.task.assign"
    assert payload["signal_type"] == SIG_TASK_ASSIGN
    assert payload["task_id"] == task_id
    assert payload["target_role"] == "coding_agent"
    assert payload["target_agent_id"] == "coding_agent-deadbeef"
    assert payload["content"] == "hello"
    assert payload["task_description"] == "hello"
    assert payload["from_agent"] == "tui:operator"


@pytest.mark.asyncio
async def test_send_omits_target_agent_id_when_none():
    """Back-compat: None must NOT appear in the payload at all."""
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")

    await channel.send(prompt="hi", target_role="coding_agent")

    payload = obs.published[0][1]
    assert "target_agent_id" not in payload, payload


@pytest.mark.asyncio
async def test_send_threads_workspace_when_set():
    """PR-U2b — a selected project dir lands in ``payload['workspace']``."""
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")

    await channel.send(
        prompt="write a scraper",
        target_role="coding_agent",
        workspace="myproject",
    )

    payload = obs.published[0][1]
    assert payload["workspace"] == "myproject"


@pytest.mark.asyncio
async def test_send_omits_workspace_when_none():
    """No directory selected → no ``workspace`` key (back-compat)."""
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")

    await channel.send(prompt="hi", target_role="coding_agent")

    payload = obs.published[0][1]
    assert "workspace" not in payload, payload


@pytest.mark.asyncio
async def test_send_omits_workspace_when_empty_string():
    """Empty string is falsy → omitted, not sent as ``""``."""
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")

    await channel.send(prompt="hi", target_role="coding_agent", workspace="")

    payload = obs.published[0][1]
    assert "workspace" not in payload, payload


@pytest.mark.asyncio
async def test_receive_correlates_by_task_id():
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")

    tid_a = await channel.send(prompt="A", target_role="coding_agent")
    tid_b = await channel.send(prompt="B", target_role="coding_agent")

    # Deliver in REVERSE order — channel must still match by id.
    obs.deliver(tid_b, {
        "signal_type": "TASK_COMPLETE",
        "agent_id": "coding_agent-1",
        "task_id": tid_b,
        "output": "reply for B",
        "blocked": False,
        "latency_ms": 42.0,
        "episode_id": "ep-b",
    })
    obs.deliver(tid_a, {
        "signal_type": "TASK_COMPLETE",
        "agent_id": "coding_agent-2",
        "task_id": tid_a,
        "output": "reply for A",
        "blocked": False,
        "latency_ms": 17.5,
        "episode_id": "ep-a",
    })

    reply_a = await channel.receive(tid_a, timeout=1.0)
    reply_b = await channel.receive(tid_b, timeout=1.0)

    assert isinstance(reply_a, PromptResponse)
    assert reply_a.output == "reply for A"
    assert reply_a.agent_id == "coding_agent-2"
    assert reply_a.episode_id == "ep-a"
    assert reply_a.task_id == tid_a

    assert reply_b.output == "reply for B"
    assert reply_b.agent_id == "coding_agent-1"


@pytest.mark.asyncio
async def test_receive_timeout_unregisters_listener():
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")

    tid = await channel.send(prompt="X", target_role="coding_agent")

    with pytest.raises(asyncio.TimeoutError):
        await channel.receive(tid, timeout=0.05)

    # Listener registry must be empty — channel cleaned up after timeout.
    assert tid not in obs._listeners
    assert tid not in channel._inflight


@pytest.mark.asyncio
async def test_close_cancels_inflight_futures():
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")

    tid = await channel.send(prompt="X", target_role="coding_agent")
    future = channel._inflight[tid]
    assert not future.done()

    await channel.close()

    assert future.cancelled()
    assert tid not in channel._inflight
    assert tid not in obs._listeners


@pytest.mark.asyncio
async def test_supports_streaming_returns_true():
    """As of PR-progress, TUIPromptChannel honours on_progress."""
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-test")
    assert channel.supports_streaming() is True


def test_payload_to_response_parses_p2_fields():
    """Proposal G P2 — _payload_to_response surfaces tokens / compliance /
    self-verdict; a missing compliance score defaults to -1.0 ("not
    reported"), never a perfect score."""
    from acc.channels.tui import _payload_to_response

    full = _payload_to_response("tk-1", {
        "agent_id": "a1",
        "input_tokens": 200,
        "cache_read_tokens": 50,
        "compliance_health_score": 0.91,
        "eval_outcome": {"verdict": "GOOD"},
    })
    assert full.input_tokens == 200
    assert full.cache_read_tokens == 50
    assert full.compliance_health_score == 0.91
    assert full.eval_verdict == "GOOD"

    bare = _payload_to_response("tk-2", {"agent_id": "a1"})
    assert bare.input_tokens == 0
    assert bare.compliance_health_score == -1.0
    assert bare.eval_verdict == ""


# ---------------------------------------------------------------------------
# EV-02 -- an explicit operating mode, and the per-task event listener
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_omits_the_default_auto_mode():
    """The surfaces pass "AUTO" for both "picked AUTO" and "picked nothing",
    so an unmarked AUTO still means "the role's default": the payload carries
    no mode.  Unchanged behaviour, pinned."""
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-01")
    await channel.send("hi", target_role="assistant")
    await channel.send("hi", target_role="assistant", operating_mode="AUTO")
    assert all("operating_mode" not in payload for _, payload in obs.published)


@pytest.mark.asyncio
async def test_send_passes_an_explicit_auto_mode():
    """A caller that must override a role default with AUTO can say so."""
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-01")
    await channel.send(
        "hi", target_role="assistant", operating_mode="AUTO", explicit_mode=True,
    )
    assert obs.published[0][1]["operating_mode"] == "AUTO"


@pytest.mark.asyncio
async def test_send_passes_a_non_default_mode_as_before():
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-01")
    await channel.send("hi", target_role="assistant", operating_mode="PLAN")
    assert obs.published[0][1]["operating_mode"] == "PLAN"


class _EventObserver(_StubObserver):
    def __init__(self) -> None:
        super().__init__()
        self.event_listeners: dict[str, object] = {}

    def register_task_event_listener(self, task_id, callback) -> None:
        self.event_listeners[task_id] = callback

    def unregister_task_event_listener(self, task_id) -> None:
        self.event_listeners.pop(task_id, None)


@pytest.mark.asyncio
async def test_send_registers_the_event_listener_before_publishing():
    """A settler must not miss an event that arrives right after the publish."""
    registered_at_publish: list[bool] = []

    class _Obs(_EventObserver):
        async def publish(self, subject, payload):
            registered_at_publish.append(payload["task_id"] in self.event_listeners)
            await super().publish(subject, payload)

    obs = _Obs()
    channel = TUIPromptChannel(obs, collective_id="sol-01")
    seen: list[dict] = []
    task_id = await channel.send("hi", target_role="assistant", on_event=seen.append)
    assert registered_at_publish == [True]
    obs.event_listeners[task_id]({"task_id": task_id})
    assert seen == [{"task_id": task_id}]
    await channel.close()
    assert obs.event_listeners == {}


@pytest.mark.asyncio
async def test_send_without_on_event_never_touches_the_event_registry():
    """The TUI and the Web GUI pass no ``on_event``; an observer without the
    registry (every stub written before EV-02) keeps working."""
    obs = _StubObserver()
    channel = TUIPromptChannel(obs, collective_id="sol-01")
    await channel.send("hi", target_role="assistant")
    await channel.close()
