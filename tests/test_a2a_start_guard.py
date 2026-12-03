"""The A2A server start guard (acc.agent.Agent._maybe_start_a2a_server).

On bb3 (2026-11-06) an RHOAI AI Hub corpus set ACC_A2A_PORT on an image
without aiohttp; the guard only caught an ImportError from importing
acc.a2a.server, whose aiohttp import is lazy, so build_app() raised and every
agent crash-looped instead of running without an agent card.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from types import SimpleNamespace

from acc.agent import Agent


def _agent() -> SimpleNamespace:
    return SimpleNamespace(
        config=SimpleNamespace(agent=SimpleNamespace(role="assistant", collective_id="c")),
        _cognitive_core=object(),
        _active_role=object(),
        agent_id="assistant-0",
    )


def test_missing_aiohttp_skips_the_server_instead_of_crashing(monkeypatch, caplog):
    monkeypatch.setenv("ACC_A2A_PORT", "8000")
    # None in sys.modules makes `import aiohttp...` raise ImportError.
    monkeypatch.setitem(sys.modules, "aiohttp", None)
    monkeypatch.setitem(sys.modules, "aiohttp.web", None)

    with caplog.at_level(logging.WARNING, logger="acc.agent"):
        runner = asyncio.run(Agent._maybe_start_a2a_server(_agent()))

    assert runner is None
    assert "'a2a' extra isn't installed" in caplog.text


def test_server_starts_after_a_dormant_agent_is_promoted():
    """bb3, 2026-11-10: a pack persona boots DORMANT (no role yet), is promoted
    when its package lands, and must then serve its agent card."""
    started = []

    async def _start(self=None):
        started.append(1)
        return "runner"

    agent = SimpleNamespace(
        _cognitive_core=None, _active_role=None, _a2a_runner=None, _a2a_attempted=False,
        _maybe_start_a2a_server=_start,
    )

    # Dormant: nothing to serve, and nothing is tried (or logged) per tick.
    asyncio.run(Agent._ensure_a2a_server(agent))
    assert started == [] and agent._a2a_attempted is False

    # Promoted: the next heartbeat tick starts it, exactly once.
    agent._cognitive_core, agent._active_role = object(), object()
    asyncio.run(Agent._ensure_a2a_server(agent))
    asyncio.run(Agent._ensure_a2a_server(agent))
    assert started == [1] and agent._a2a_runner == "runner"


def test_a_failed_start_does_not_take_the_heartbeat_down(caplog):
    async def _boom():
        raise OSError("address already in use")

    agent = SimpleNamespace(
        _cognitive_core=object(), _active_role=object(), _a2a_runner=None, _a2a_attempted=False,
        _maybe_start_a2a_server=_boom,
    )
    with caplog.at_level(logging.ERROR, logger="acc.agent"):
        asyncio.run(Agent._ensure_a2a_server(agent))
        asyncio.run(Agent._ensure_a2a_server(agent))  # not retried every tick

    assert agent._a2a_runner is None
    assert caplog.text.count("runs without an agent card") == 1
