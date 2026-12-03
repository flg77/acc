"""TUI implementation of :class:`acc.channels.PromptChannel`.

Constructed by the prompt-pane screen with a connected
:class:`acc.tui.client.NATSObserver`; the channel is the only object
in the loop that knows how to translate operator gestures into
TASK_ASSIGN payloads + correlate the matching TASK_COMPLETE replies
by ``task_id``.

Lifecycle::

    channel = TUIPromptChannel(observer, collective_id="sol-01")
    task_id = await channel.send(
        prompt="Generate a unit test for FizzBuzz",
        target_role="coding_agent",
    )
    reply = await channel.receive(task_id, timeout=60)
    await channel.close()

Why the channel — not the screen — owns the future-map: future
``SlackPromptChannel`` / ``TelegramPromptChannel`` adapters won't
have a Textual screen at all.  Putting the correlation state on the
channel means every implementation reuses the same surface; the
screen stays a pure view.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

from acc.channels.base import PromptResponse
from acc.tui.actor import tui_attribution as _tui_attribution
from acc.signals import SIG_TASK_ASSIGN, subject_task_assign

if TYPE_CHECKING:
    from acc.tui.client import NATSObserver

logger = logging.getLogger("acc.channels.tui")


class TUIPromptChannel:
    """Concrete PromptChannel backed by a TUI-attached NATSObserver.

    Args:
        observer: Connected :class:`acc.tui.client.NATSObserver`.  The
            channel uses ``observer.publish`` to send TASK_ASSIGN and
            ``observer.register_task_listener`` /
            ``unregister_task_listener`` for reply correlation.
        collective_id: Collective the prompt should land in.  Used as
            the NATS subject component.
        from_agent: Optional sender id stamped onto the TASK_ASSIGN
            payload (audit trail).  Defaults to ``"tui:operator"``.

    Thread-safety: not thread-safe — the observer's NATS client is
    asyncio-single-loop, and ``register_task_listener`` mutates a
    plain dict.  Use one channel per asyncio task.
    """

    channel_id = "tui"

    def __init__(
        self,
        observer: "NATSObserver",
        *,
        collective_id: str,
        from_agent: str = "tui:operator",
        attribution: "dict[str, Any] | None" = None,
    ) -> None:
        self._observer = observer
        self._collective_id = collective_id
        self._from_agent = from_agent
        # HG-40.1b item 4 -- the requester a surface stamps on its tasks.
        # None = resolve the person at the keyboard (the TUI); a surface that
        # authenticates its own users (the Web GUI) passes theirs.
        self._attribution = attribution
        # Track futures we created so close() can cancel any that the
        # operator-facing screen never awaited (e.g. screen unmount
        # mid-flight).
        self._inflight: dict[str, asyncio.Future[dict]] = {}
        # Tasks sent with ``on_event``; close() releases their listeners.
        self._event_tasks: set[str] = set()

    def _release_event_listener(self, task_id: str) -> None:
        if task_id in self._event_tasks:
            self._event_tasks.discard(task_id)
            self._observer.unregister_task_event_listener(task_id)

    # ------------------------------------------------------------------
    # PromptChannel surface
    # ------------------------------------------------------------------

    async def send(
        self,
        prompt: str,
        *,
        target_role: str,
        target_agent_id: str | None = None,
        on_progress=None,
        operating_mode: str = "AUTO",
        workspace: str | None = None,
        session_id: str | None = None,
        end_user: str | None = None,
        attachments: list[str] | None = None,
        explicit_mode: bool = False,
        on_event=None,
    ) -> str:
        """Build + publish a TASK_ASSIGN derived from *prompt*.

        Generates a fresh UUID hex ``task_id``, registers the listener
        BEFORE the publish call (so a fast TASK_COMPLETE arriving
        between the two cannot race the registration), then awaits
        the observer publish.

        Args:
            prompt: Free-form operator request — placed in both
                ``content`` (the canonical TASK_ASSIGN content field
                CognitiveCore reads) and ``task_description`` (the
                older field some downstream consumers read).
            target_role: Required.  Routes the task to one role.
            target_agent_id: When set, restricts execution to that
                specific agent within ``target_role``.  Default
                ``None`` preserves broadcast-by-role.
            on_progress: Optional callback receiving every
                ``TASK_PROGRESS`` payload that carries the freshly
                minted ``task_id``.  Fires synchronously from the
                observer's routing path; callback should be quick.
                When set, ``supports_streaming()`` returns True and
                the prompt pane uses this to surface live "agent
                thinking" lines.  ``None`` disables streaming.
            explicit_mode: Send *operating_mode* even when it is ``"AUTO"``.
                The surfaces pass ``"AUTO"`` both for "the operator picked
                AUTO" and for "nothing was picked", so an unmarked AUTO is
                omitted and the role's default applies; a caller that must
                override a role default with AUTO sets this.
            on_event: Optional callback receiving every ``TASK_COMPLETE``
                and ``ASSISTANT_PROPOSAL_OUTCOME`` that carries the task's
                id -- a delegated task completes several times under one
                id (:mod:`acc.channels.settler`).  Registered before the
                publish, released by :meth:`close`.

        Returns:
            Hex string ``task_id`` for use with :meth:`receive`.
        """
        task_id = uuid.uuid4().hex
        future: asyncio.Future[dict] = asyncio.get_event_loop().create_future()
        self._observer.register_task_listener(task_id, future)
        self._inflight[task_id] = future
        if on_progress is not None:
            # Register BEFORE publish so a fast progress event isn't
            # missed.  The observer auto-cleans on TASK_COMPLETE so
            # no explicit unregister needed in receive() — only on
            # close() when the operator unmounts mid-flight.
            self._observer.register_task_progress_listener(
                task_id, on_progress,
            )
        if on_event is not None:
            self._observer.register_task_event_listener(task_id, on_event)
            self._event_tasks.add(task_id)

        payload = {
            "signal_type": SIG_TASK_ASSIGN,
            "task_id": task_id,
            "collective_id": self._collective_id,
            # `20260906-acc-instance` -- the person at the keyboard, the way a
            # channel adapter stamps an admitted requester.  Empty when no
            # principal could be resolved (the task stays unattributed).
            **(self._attribution if self._attribution is not None else _tui_attribution()),
            "from_agent": self._from_agent,
            "target_role": target_role,
            "ts": time.time(),
            "task_type": "prompt",
            "task_description": prompt,
            "content": prompt,
        }
        # Only include the optional field when it carries a real
        # value.  Sending ``"target_agent_id": null`` would force every
        # downstream `data.get("target_agent_id")` call site to handle
        # both None and the missing-key case; tighter to omit.
        if target_agent_id:
            payload["target_agent_id"] = target_agent_id
        # PR-L (D-003) — per-session operating mode.  Only emit when
        # the operator picked something other than the default so we
        # don't bloat every TASK_ASSIGN on the bus.  Unknown values
        # normalise to AUTO on the agent side via
        # ``acc.operating_modes.normalise``.
        if operating_mode and (explicit_mode or operating_mode != "AUTO"):
            payload["operating_mode"] = str(operating_mode)
        # PR-U2b — the trusted workspace project (relative to the
        # /workspace mount) the agent should resolve fs_read/fs_write
        # paths under.  Omitted when no directory was selected.
        if workspace:
            payload["workspace"] = str(workspace)
        # OpenSpec ``20260918-mlflow-shaped-spans`` — the end user an
        # application was serving (the compat endpoint's ``user`` field).  A
        # label for the trace; attribution and ceilings never read it.
        if end_user:
            payload["end_user"] = str(end_user)
        # RP-02 Phase 1 — the conversation this prompt continues.  Only the
        # id travels: prior turns are replayed server-side from the durable
        # tracelog, so naming a thread is all a client can do.  Omitted when
        # absent, which leaves the agent's existing task_id fallback (and
        # therefore today's one-turn behaviour) exactly as it was.
        if session_id:
            payload["session_id"] = str(session_id)
        # `20260830-attachment-delivery-path` -- images by reference (sha256),
        # never bytes: the agent re-reads them from the shared store.  Omitted
        # when there are none, like session_id.
        if attachments:
            payload["attachments"] = [str(ref) for ref in attachments]

        try:
            await self._observer.publish(
                subject_task_assign(self._collective_id), payload,
            )
        except Exception:
            # Publish failed — clean up the listener so a stale future
            # doesn't sit in the registry forever.
            self._observer.unregister_task_listener(task_id)
            self._observer.unregister_task_progress_listener(task_id)
            self._inflight.pop(task_id, None)
            self._release_event_listener(task_id)
            raise

        logger.info(
            "tui_channel: sent task_id=%s target_role=%s target_aid=%s",
            task_id, target_role, target_agent_id,
        )
        return task_id

    async def receive(
        self,
        task_id: str,
        timeout: float = 60.0,
    ) -> PromptResponse:
        """Block until TASK_COMPLETE for *task_id* arrives, or timeout.

        Raises:
            asyncio.TimeoutError: No matching reply within *timeout*
                seconds.  The listener registration is cleaned up
                automatically before re-raising.
        """
        future = self._inflight.get(task_id)
        if future is None:
            # Caller passed an unknown task_id (perhaps a stale id from
            # a previous session).  Surface as TimeoutError after a
            # zero-length wait so the caller's error path is uniform.
            raise asyncio.TimeoutError(
                f"unknown task_id {task_id!r} — never registered, "
                f"or already received"
            )

        try:
            data = await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            self._observer.unregister_task_listener(task_id)
            self._inflight.pop(task_id, None)
            raise

        # Future delivered — remove from in-flight tracking.  The
        # observer already popped the registry entry on delivery.
        self._inflight.pop(task_id, None)
        return _payload_to_response(task_id, data)

    def supports_streaming(self) -> bool:
        """TUIPromptChannel surfaces TASK_PROGRESS via the optional
        ``on_progress`` kwarg on :meth:`send`.  Returning True lets
        callers branch on the capability — the prompt pane uses this
        to gate the "live thinking" rendering."""
        return True

    async def close(self) -> None:
        """Cancel every in-flight future and clear the registry.

        Idempotent — calling on an already-closed channel is safe.
        Used by :class:`acc.tui.screens.prompt.PromptScreen` when the
        operator navigates away mid-prompt.
        """
        for task_id, future in list(self._inflight.items()):
            self._observer.unregister_task_listener(task_id)
            self._observer.unregister_task_progress_listener(task_id)
            if not future.done():
                future.cancel()
        self._inflight.clear()
        for task_id in list(self._event_tasks):
            self._release_event_listener(task_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _payload_to_response(task_id: str, data: dict) -> PromptResponse:
    """Convert a TASK_COMPLETE payload dict into a :class:`PromptResponse`.

    Defensive against missing fields — agents on older versions may
    omit fields we expect.  Defaults match the dataclass defaults.
    """
    invocations = data.get("invocations") or []
    if not isinstance(invocations, list):
        invocations = []
    # Proposal G P2 — per-task token + compliance + self-verdict when the
    # agent reported them.  compliance defaults to -1.0 ("not reported") so a
    # missing field never reads as a perfect score.
    eo = data.get("eval_outcome")
    eval_verdict = str(eo.get("verdict", "") or "") if isinstance(eo, dict) else ""
    raw_compliance = data.get("compliance_health_score")
    raw_usage = data.get("usage")
    usage = None
    if isinstance(raw_usage, dict):
        try:
            usage = {
                key: int(raw_usage.get(key, 0) or 0)
                for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            }
        except (TypeError, ValueError):
            usage = None
    return PromptResponse(
        task_id=task_id,
        agent_id=str(data.get("agent_id", "")),
        output=str(data.get("output", "")),
        episode_id=str(data.get("episode_id", "")),
        blocked=bool(data.get("blocked", False)),
        block_reason=str(data.get("block_reason", "")),
        latency_ms=float(data.get("latency_ms", 0.0) or 0.0),
        invocations=list(invocations),
        reasoning=str(data.get("reasoning", "")),
        input_tokens=int(data.get("input_tokens", 0) or 0),
        cache_read_tokens=int(data.get("cache_read_tokens", 0) or 0),
        compliance_health_score=(
            float(raw_compliance) if raw_compliance is not None else -1.0
        ),
        eval_verdict=eval_verdict,
        usage=usage,
        asks=data.get("asks") if isinstance(data.get("asks"), dict) else None,
        heading=data.get("heading") if isinstance(data.get("heading"), dict) else None,
    )
