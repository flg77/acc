"""ACC TUI NATS observer client.

Subscribes to ``acc.{collective_id}.>`` as a read-mostly observer.
All dashboard state is derived from NATS payloads — no Redis or LanceDB access.

Signal handler registry
-----------------------
Each handler method is decorated with ``@handles(*signal_types)`` which populates
the module-level ``_HANDLERS`` dict at class-definition time.  ``_handle_message``
performs a single O(1) dict lookup — no if/elif chain (REQ-TUI-010).

All 11 ACC signal types are handled (REQ-TUI-009):
  HEARTBEAT, TASK_COMPLETE, ALERT_ESCALATE          (ACC-6a)
  TASK_PROGRESS, QUEUE_STATUS, BACKPRESSURE, PLAN,  (ACC-10)
  KNOWLEDGE_SHARE, EVAL_OUTCOME, CENTROID_UPDATE,
  EPISODE_NOMINATE

Unknown signal types are silently ignored (REQ-TUI-011).

Usage::

    queue: asyncio.Queue[CollectiveSnapshot] = asyncio.Queue(maxsize=50)
    observer = NATSObserver(
        nats_url="nats://localhost:4222",
        collective_id="sol-01",
        update_queue=queue,
    )
    await observer.connect()
    await observer.subscribe()
    # Drain queue to get snapshots
    snapshot = await queue.get()
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from copy import deepcopy
from typing import Any

import msgpack

from acc.tui.models import AgentSnapshot, CollectiveSnapshot, PlanSnapshot

logger = logging.getLogger("acc.tui.client")

# ---------------------------------------------------------------------------
# Signal handler registry
# ---------------------------------------------------------------------------
# Populated by the @handles() decorator at class-definition time.
# Maps signal_type string → method name on NATSObserver.
_HANDLERS: dict[str, str] = {}


def handles(*signal_types: str):
    """Class-method decorator that registers the method in _HANDLERS.

    Usage::

        @handles("HEARTBEAT")
        def _route_heartbeat(self, agent_id: str, data: dict) -> None: ...
    """
    def decorator(fn):
        for st in signal_types:
            _HANDLERS[st] = fn.__name__
        return fn
    return decorator


class NATSObserver:
    """NATS subscriber that maintains a live ``CollectiveSnapshot``.

    Args:
        nats_url: NATS server URL (e.g. ``nats://localhost:4222``).
        collective_id: Collective to observe.
        update_queue: ``asyncio.Queue`` to publish snapshot copies on each update.
        nkey_seed_path: Optional path to the ``tui`` NKey seed file
            (proposal 013).  When set, the observer authenticates as
            the read-only operator surface.  ``None`` keeps the legacy
            credential-less connection.
    """

    def __init__(
        self,
        nats_url: str,
        collective_id: str,
        update_queue: asyncio.Queue,
        nkey_seed_path: str | None = None,
    ) -> None:
        self._nats_url = nats_url
        self._nkey_seed_path = nkey_seed_path or None
        self._collective_id = collective_id
        self._queue = update_queue
        self._snapshot = CollectiveSnapshot(collective_id=collective_id)
        self._nc: Any = None  # nats.aio.client.Client
        self._subscription: Any = None
        # 1.5 -- per-task_id follow-up callbacks (continuation replies).
        self._task_followup_listeners: dict[str, list] = {}
        self._task_event_listeners: dict[str, Any] = {}
        # PR-B — per-task_id Future registry.  Channels (TUIPromptChannel
        # and friends) call ``register_task_listener`` with a fresh
        # Future before publishing TASK_ASSIGN, then await the Future to
        # resolve when the matching TASK_COMPLETE arrives.  Cleanup is
        # the channel's responsibility via ``unregister_task_listener``.
        self._task_listeners: dict[str, asyncio.Future[dict]] = {}

        # PR-progress — per-task_id callback registry for TASK_PROGRESS
        # events.  Fires from within the NATS routing path (sync), so
        # the callbacks themselves must be quick and non-async — the
        # canonical impl just appends to a list/queue and lets a
        # downstream consumer re-render.  Channels register / deregister
        # via ``register_task_progress_listener`` / ``unregister_task_progress_listener``.
        self._task_progress_listeners: dict[str, list] = {}

        # Commit-6 — operator-visible routing health.  Counts every
        # signal type routed since the process started; a periodic log
        # line emits the current running totals so a stalled
        # subscription is diagnosable from ``acc-tui.log`` alone
        # (without spinning up a separate NATS subscriber).  Keys are
        # signal_type strings; the special key ``__decode_err__``
        # captures msgpack/json decode failures.
        self._signal_counters: dict[str, int] = {}
        self._last_signal_log_ts: float = 0.0

        # PR-1 cluster — per-cluster_id callback registry.  When the
        # arbiter fans a single PLAN step out as N TASK_ASSIGN payloads
        # (PR-2), each carries the same ``cluster_id``.  The TUI
        # cluster panel (PR-4) registers a callback per cluster_id and
        # receives every TASK_PROGRESS / TASK_COMPLETE that belongs to
        # the cluster — driving the live topology view without needing
        # to know individual member task_ids in advance.  Same sync /
        # exception-isolated semantics as the per-task progress
        # registry above.
        self._cluster_listeners: dict[str, list] = {}

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Connect to the NATS server.

        When a ``tui`` NKey seed path was supplied (proposal 013), the
        observer authenticates with it; a missing seed file fails
        closed rather than connecting anonymously.
        """
        import nats  # deferred import — optional dependency
        opts: dict[str, Any] = {}
        if self._nkey_seed_path is not None:
            import os  # noqa: PLC0415

            if not os.path.isfile(self._nkey_seed_path):
                raise FileNotFoundError(
                    f"NKey auth requested but `tui` seed file not found "
                    f"at {self._nkey_seed_path!r} — generate it with "
                    f"`scripts/acc-nkeys generate`"
                )
            opts["nkeys_seed"] = self._nkey_seed_path
        self._nc = await nats.connect(self._nats_url, **opts)
        logger.info("nats_observer: connected to %s", self._nats_url)

    async def close(self) -> None:
        """Drain and close the NATS connection."""
        if self._nc is not None:
            await self._nc.drain()
            logger.info("nats_observer: connection closed")

    async def subscribe(self) -> None:
        """Subscribe to ``acc.{collective_id}.>`` and start routing messages."""
        subject = f"acc.{self._collective_id}.>"
        self._subscription = await self._nc.subscribe(subject, cb=self._handle_message)
        logger.info("nats_observer: subscribed to %s", subject)

    # ------------------------------------------------------------------
    # PR-B — per-task_id correlation registry
    # ------------------------------------------------------------------

    def register_task_listener(
        self, task_id: str, future: "asyncio.Future[dict]",
    ) -> None:
        """Bind *future* to TASK_COMPLETE messages carrying *task_id*.

        Called by a :class:`acc.channels.PromptChannel` BEFORE
        publishing TASK_ASSIGN so the Future is in the registry by the
        time TASK_COMPLETE comes back.  The Future resolves to the
        full TASK_COMPLETE payload dict.

        Calling twice with the same task_id replaces the previous
        Future — the old one is left dangling for the caller's
        timeout handler to cancel.  In practice each task_id is
        unique (UUID hex) so collisions don't happen.
        """
        self._task_listeners[task_id] = future
        logger.info(
            "register_task_listener: task_id=%s (registry size=%d)",
            task_id[:12], len(self._task_listeners),
        )

    def unregister_task_listener(self, task_id: str) -> None:
        """Drop a registration without delivering anything.

        Channels call this from a timeout / cancellation path so a
        stale Future doesn't keep a slot in the registry.  Idempotent —
        unregistering an unknown id is a no-op.
        """
        self._task_listeners.pop(task_id, None)

    # ------------------------------------------------------------------
    # PR-progress — per-task_id TASK_PROGRESS callback registry
    # ------------------------------------------------------------------

    def register_task_progress_listener(self, task_id: str, callback) -> None:
        """Bind *callback* to TASK_PROGRESS messages carrying *task_id*.

        Multiple callbacks can register for the same task_id (each one
        appended to a list); they all fire in registration order on
        each matching event.

        The callback receives the full TASK_PROGRESS payload dict and
        runs inside the observer's NATS routing path — it must be
        synchronous and quick.  Long-running work (re-render, persist)
        should be queued for an asyncio task to consume later.

        Channels call this AFTER publishing TASK_ASSIGN (so a fast
        progress event landing between the publish and the registration
        is the only race we'd miss — acceptable; agents typically take
        ≥ 100 ms to emit the first progress event).  Cleanup is the
        channel's responsibility via
        :meth:`unregister_task_progress_listener`.
        """
        self._task_progress_listeners.setdefault(task_id, []).append(callback)

    def unregister_task_progress_listener(self, task_id: str) -> None:
        """Drop ALL registered callbacks for *task_id*.  Idempotent."""
        self._task_progress_listeners.pop(task_id, None)

    # ------------------------------------------------------------------
    # 1.5 -- per-task_id follow-up listeners (continuation replies)
    # ------------------------------------------------------------------

    def register_task_followup_listener(self, task_id: str, callback) -> None:
        """Bind *callback* to every LATER TASK_COMPLETE carrying *task_id*.

        The one-shot Future a channel registers is consumed by the first
        reply; an infuse continuation re-uses the original task_id, so
        its reply had nowhere to land.  The Prompt pane registers this
        after the first reply and releases it on the next send or
        ``/done``.  Same sync / quick-callback contract as the progress
        listeners.
        """
        self._task_followup_listeners.setdefault(task_id, []).append(callback)

    def unregister_task_followup_listener(self, task_id: str) -> None:
        """Release the thread for *task_id*.  Idempotent."""
        self._task_followup_listeners.pop(task_id, None)

    # ------------------------------------------------------------------
    # EV-02 -- per-task_id event listener (every completion + outcome)
    # ------------------------------------------------------------------

    def register_task_event_listener(self, task_id: str, callback) -> None:
        """Bind *callback* to every TASK_COMPLETE and every
        ASSISTANT_PROPOSAL_OUTCOME carrying *task_id*.

        A delegated task completes several times under one id (the
        assistant's first reply, the specialist's answer, the review turn),
        and how it ended is told by outcome events, not by a completion.
        The compat endpoint's eval mode registers this to settle on the
        outcome (:mod:`acc.channels.settler`).  One callback per task; same
        sync / quick-callback contract as the progress listeners.
        """
        self._task_event_listeners[task_id] = callback

    def unregister_task_event_listener(self, task_id: str) -> None:
        """Release the listener for *task_id*.  Idempotent."""
        self._task_event_listeners.pop(task_id, None)

    def _fan_out_task_event(self, data: dict) -> None:
        callback = self._task_event_listeners.get(str(data.get("task_id") or ""))
        if callback is None:
            return
        try:
            callback(data)
        except Exception:  # noqa: BLE001 -- one bad listener must not stop routing
            logger.exception(
                "task_event: listener failed for %s", str(data.get("task_id"))[:12],
            )

    # ------------------------------------------------------------------
    # PR-1 cluster — per-cluster_id event fan-out
    # ------------------------------------------------------------------

    def register_cluster_listener(self, cluster_id: str, callback) -> None:
        """Bind *callback* to every signal carrying *cluster_id*.

        Drives the TUI cluster panel (PR-4): one registration per
        rendered cluster, callback fires on TASK_PROGRESS *and*
        TASK_COMPLETE so the panel sees member state transitions
        without per-task_id bookkeeping.  Multiple callbacks per
        cluster_id are supported (panel + analytics sink, say).

        Same sync / quick-callback contract as
        :meth:`register_task_progress_listener` — exceptions are caught
        per-callback so one buggy listener cannot starve the others.
        """
        self._cluster_listeners.setdefault(cluster_id, []).append(callback)

    def unregister_cluster_listener(self, cluster_id: str) -> None:
        """Drop ALL registered callbacks for *cluster_id*.  Idempotent.

        Called when the panel removes a cluster row (after the 30 s
        grace window the arbiter applies post-completion).
        """
        self._cluster_listeners.pop(cluster_id, None)

    def _fan_out_cluster(self, data: dict) -> None:
        """Internal — invoke every cluster-listener for *data*'s cluster_id.

        No-op when the payload omits ``cluster_id`` (legacy single-agent
        traffic).  Wraps each callback in try/except so one panel's
        bug never silences another listener.

        PR-4 — also folds the event into ``snapshot.cluster_topology``
        so the cluster panel renders without needing every screen to
        register a listener of its own.
        """
        cluster_id = str(data.get("cluster_id", "") or "")
        if not cluster_id:
            return

        self._update_cluster_topology(cluster_id, data)

        for cb in list(self._cluster_listeners.get(cluster_id, [])):
            try:
                cb(data)
            except Exception:
                logger.exception(
                    "nats_observer: cluster listener raised "
                    "(cluster_id=%s)", cluster_id,
                )

    def _update_cluster_topology(self, cluster_id: str, data: dict) -> None:
        """Fold one cluster-tagged signal into the topology snapshot.

        ``data`` may be a TASK_PROGRESS or TASK_COMPLETE payload.  We
        infer the member agent_id, step label, and status from each
        canonical field.  Skill name is parsed out of the step label
        when it appears in the ``Calling skill:<name>`` form
        (capability_dispatch convention from PR #20) so the panel can
        render the active skill per-member without a separate query.
        """
        row = self._snapshot.cluster_topology.setdefault(cluster_id, {
            "cluster_id": cluster_id,
            "target_role": "",
            "subagent_count": 0,
            "members": {},
            "created_at": time.time(),
            "finished_at": None,
            "reason": "",
        })

        agent_id = str(data.get("agent_id", "") or "")
        if not agent_id:
            return

        member = row["members"].setdefault(agent_id, {
            "task_id": str(data.get("task_id", "") or ""),
            "step_label": "",
            "current_step": 0,
            "total_steps": 0,
            "status": "running",
            "skill_in_use": "",
            "last_seen": time.time(),
        })

        signal_type = data.get("signal_type", "")
        if signal_type == "TASK_PROGRESS":
            progress = data.get("progress") or {}
            label = str(
                progress.get("step_label", data.get("step_label", "")) or ""
            )
            member["step_label"] = label
            member["current_step"] = int(
                progress.get("current_step", member["current_step"]) or 0
            )
            member["total_steps"] = int(
                progress.get(
                    "total_steps_estimated", member["total_steps"],
                ) or 0
            )
            member["last_seen"] = time.time()
            if "skill:" in label.lower():
                tail = label.split("skill:", 1)[1].strip()
                member["skill_in_use"] = tail.split()[0] if tail else ""
            elif "mcp:" in label.lower():
                tail = label.split("mcp:", 1)[1].strip()
                member["skill_in_use"] = (
                    "mcp:" + (tail.split()[0] if tail else "")
                )
        elif signal_type == "TASK_COMPLETE":
            blocked = bool(data.get("blocked", False))
            member["status"] = "blocked" if blocked else "complete"
            member["last_seen"] = time.time()
            done = sum(
                1 for m in row["members"].values()
                if m["status"] in ("complete", "blocked")
            )
            if row["subagent_count"] and done >= row["subagent_count"]:
                row["finished_at"] = time.time()

        # subagent_count is a soft upper bound — we never know the
        # authoritative count from inside the observer; we update it
        # on the fly to whatever max we've witnessed so the panel
        # header stays consistent.
        row["subagent_count"] = max(
            row["subagent_count"], len(row["members"]),
        )

    async def publish(self, subject: str, payload: dict) -> None:
        """Publish a message to NATS (used by InfuseScreen for ROLE_UPDATE).

        Wire format mirrors NATSBackend.publish() in acc/backends/signaling_nats.py:
        the payload dict is serialised to UTF-8 JSON bytes, then wrapped with
        MessagePack (use_bin_type=True) so the receiving agent's signaling backend
        can unpack it with msgpack.unpackb() and then json.loads() the inner bytes.

        Args:
            subject: NATS subject string.
            payload: Dict to serialise and publish.
        """
        if self._nc is None:
            raise RuntimeError("NATSObserver.publish() called before connect()")
        json_bytes = json.dumps(payload).encode()
        await self._nc.publish(subject, msgpack.packb(json_bytes, use_bin_type=True))

    @property
    def collective_id(self) -> str:
        """The collective this observer is subscribed to."""
        return self._collective_id

    def publish_config_reload(self, changes: dict[str, str]) -> None:
        """Broadcast a `config.reload` signal — fire-and-forget.

        Schedules an async publish on the current event loop and
        returns immediately so the TUI's synchronous button handler
        is not blocked.  Failures are logged but do not propagate —
        the caller already has a successful file save and the operator
        gets a follow-up "restart agents" hint if NATS is down.

        Payload shape (proposal acc-config-simplify §B.4):
            {"v": 1, "ts": "...Z", "source": "tui",
             "operator": "<user-or-host>",
             "changes": {"ACC_LLM_BACKEND": "...", ...}}
        """
        import datetime as _dt  # noqa: PLC0415
        import os as _os        # noqa: PLC0415
        import socket as _sock  # noqa: PLC0415

        if self._nc is None:
            raise RuntimeError(
                "publish_config_reload called before NATSObserver.connect()"
            )
        subject = f"acc.{self._collective_id}.config.reload"
        operator = (_os.environ.get("USER") or _os.environ.get("USERNAME")
                    or _sock.gethostname() or "unknown")
        payload = {
            "v": 1,
            "ts": _dt.datetime.now(_dt.timezone.utc)
                              .isoformat().replace("+00:00", "Z"),
            "source": "tui",
            "operator": operator,
            "changes": dict(changes),
        }

        async def _do() -> None:
            try:
                await self.publish(subject, payload)
            except Exception:
                logger.exception("publish_config_reload failed")

        asyncio.create_task(_do())

    # ------------------------------------------------------------------
    # Message routing — registry pattern (REQ-TUI-010)
    # ------------------------------------------------------------------

    async def _handle_message(self, msg: Any) -> None:
        """Route an incoming NATS message into the CollectiveSnapshot.

        Uses ``_HANDLERS`` dict for O(1) signal_type dispatch.
        Unknown signal types are silently ignored (REQ-TUI-011).
        """
        # Wire format: msgpack(utf-8 JSON bytes) — matches NATSBackend.publish()
        # in acc/backends/signaling_nats.py which does:
        #   packed = msgpack.packb(json.dumps({...}).encode(), use_bin_type=True)
        # Step 1: unpack msgpack → get the UTF-8 JSON bytes back
        # Step 2: json.loads the bytes → dict
        try:
            raw = msgpack.unpackb(msg.data, raw=False)
            # Canonical wire is msgpack(JSON bytes); an agent older than the
            # publish-side normalisation may still send a msgpack map.
            data = raw if isinstance(raw, dict) else json.loads(raw)
        except Exception:
            self._signal_counters["__decode_err__"] = (
                self._signal_counters.get("__decode_err__", 0) + 1
            )
            self._maybe_log_signal_counts()
            logger.debug(
                "nats_observer: could not decode message on %s",
                getattr(msg, "subject", "?"),
            )
            return

        signal_type: str = data.get("signal_type", "")
        agent_id: str = data.get("agent_id", "")
        # Commit-6 — count every routed message so a stalled
        # subscription is diagnosable from the log alone.
        self._signal_counters[signal_type or "__no_signal_type__"] = (
            self._signal_counters.get(signal_type or "__no_signal_type__", 0) + 1
        )
        self._maybe_log_signal_counts()

        handler_name = _HANDLERS.get(signal_type)
        if handler_name is None:
            # Unknown signal — silently ignore (REQ-TUI-011)
            return

        try:
            getattr(self, handler_name)(agent_id, data)
        except Exception as exc:
            logger.warning(
                "nats_observer: routing error (signal=%s): %s", signal_type, exc
            )
            return

        # Log to signal flow (for CommunicationsScreen — REQ-TUI-035)
        self._snapshot.append_signal_log({
            "ts": time.time(),
            "signal_type": signal_type,
            "agent_id": agent_id,
            "key_field": _signal_key_field(signal_type, data),
            # `20260903-work-board-tui` -- lets the Board derive single prompt
            # tasks (TASK_ASSIGN / TASK_COMPLETE pairs) from the log.
            "task_id": str(data.get("task_id", "") or ""),
            "target_role": str(data.get("target_role", "") or ""),
            # HG-40.1b item 4 -- who asked, so a non-operator's Comms / Board
            # shows their own tasks only.
            "requested_by": str(data.get("requested_by", "") or ""),
            # `20260830-attachment-delivery-path` -- a terminal cannot show the
            # image, but an operator watching must be able to tell a turn had
            # one: the references (short), never the bytes.
            **_attachment_refs(data),
        })

        self._snapshot.last_updated_ts = time.time()
        self._push_snapshot()

    # ------------------------------------------------------------------
    # Signal handlers — ACC-6a
    # ------------------------------------------------------------------

    @handles("ASSISTANT_PROPOSAL")
    def _route_assistant_proposal(self, agent_id: str, data: dict) -> None:
        """1.4 -- keep the proposal payload so the Prompt pane can show WHY
        (rationale / goal) next to the pending row the heartbeat carries."""
        pid = str(data.get("proposal_id") or "")
        if not pid:
            return
        props = self._snapshot.assistant_proposals
        props[pid] = dict(data)
        while len(props) > 50:
            props.pop(next(iter(props)))

    @handles("ASSISTANT_PROPOSAL_OUTCOME")
    def _route_assistant_outcome(self, agent_id: str, data: dict) -> None:
        """1.5 -- keep proposal outcomes so the Prompt pane can say what
        happened (installed / refused / spawned / unmet)."""
        outcomes = self._snapshot.assistant_outcomes
        outcomes.append(dict(data))
        del outcomes[:-50]
        self._fan_out_task_event(data)

    @handles("EXTERNAL_WORK")
    def _route_external_work(self, agent_id: str, data: dict) -> None:
        """CS-03 -- one external work item changed; the next arbiter
        heartbeat brings the durable list."""
        row = data.get("item")
        if isinstance(row, dict) and row.get("item_id"):
            self._snapshot.external_work[str(row["item_id"])] = dict(row)

    @handles("HEARTBEAT")
    def _route_heartbeat(self, agent_id: str, data: dict) -> None:
        """Update AgentSnapshot from a HEARTBEAT payload (REQ-TUI-012).

        Extracts:
        - ACC-6a StressIndicators
        - ACC-11: domain_id, domain_drift_score
        - ACC-12: compliance_health_score, owasp_violation_count,
                  oversight_pending_count
        - LLM backend info (REQ-TUI-040)
        """
        if not agent_id:
            return
        snap = self._snapshot.agents.get(agent_id) or AgentSnapshot(agent_id=agent_id)
        snap.role = data.get("role", snap.role)
        snap.state = data.get("state", snap.state)
        snap.last_heartbeat_ts = data.get("ts", time.time())
        snap.role_version = data.get("role_version", snap.role_version)
        # Personalization overlay summary (proposal agent-personalization-overlay)
        # — copy the agent-published compact view straight through for the
        # Compliance "Role Overlay Profiles" panel.  Default keeps roles
        # without an overlay rendering as a dash.
        ov = data.get("overlay_summary")
        if isinstance(ov, dict):
            snap.overlay_summary = ov

        # ACC-6a StressIndicators
        snap.drift_score = float(data.get("drift_score", snap.drift_score))
        snap.cat_b_deviation_score = float(
            data.get("cat_b_deviation_score", snap.cat_b_deviation_score)
        )
        snap.token_budget_utilization = float(
            data.get("token_budget_utilization", snap.token_budget_utilization)
        )
        # PR-CA3 — prompt-cache telemetry (best-effort).
        snap.cache_read_tokens = int(
            data.get("cache_read_tokens", snap.cache_read_tokens)
        )
        snap.prompt_input_tokens = int(
            data.get("prompt_input_tokens", snap.prompt_input_tokens)
        )
        snap.reprogramming_level = int(
            data.get("reprogramming_level", snap.reprogramming_level)
        )
        snap.task_count = int(data.get("task_count", snap.task_count))
        snap.last_task_latency_ms = float(
            data.get("last_task_latency_ms", snap.last_task_latency_ms)
        )
        snap.cat_a_trigger_count = int(
            data.get("cat_a_trigger_count", snap.cat_a_trigger_count)
        )
        snap.cat_b_trigger_count = int(
            data.get("cat_b_trigger_count", snap.cat_b_trigger_count)
        )

        # ACC-11: domain identity (REQ-TUI-012)
        snap.domain_id = data.get("domain_id", snap.domain_id)
        snap.domain_drift_score = float(
            data.get("domain_drift_score", snap.domain_drift_score)
        )

        # PR-D — cluster_id propagated from each agent's heartbeat
        # so the Nucleus Apply path can match a freshly spawned
        # agent against the (role, cluster_id) tuple the operator
        # submitted.
        snap.cluster_id = data.get("cluster_id", snap.cluster_id)

        # ACC-12: compliance fields (REQ-TUI-012)
        snap.compliance_health_score = float(
            data.get("compliance_health_score", snap.compliance_health_score)
        )
        snap.owasp_violation_count = int(
            data.get("owasp_violation_count", snap.owasp_violation_count)
        )
        snap.oversight_pending_count = int(
            data.get("oversight_pending_count", snap.oversight_pending_count)
        )

        # Proposal 20260530-role-proposal-assistant-agent-of-agents Phase 1 —
        # dormant-watcher flag from the Assistant's heartbeat.
        snap.dormant = bool(data.get("dormant", snap.dormant))
        snap.dormant_at_ts = float(
            data.get("dormant_at_ts", snap.dormant_at_ts)
        )

        # LLM backend metadata (REQ-TUI-040)
        llm_info: dict = data.get("llm_backend", {})
        if llm_info:
            snap.llm_backend = llm_info.get("backend", snap.llm_backend)
            snap.llm_model = llm_info.get("model", snap.llm_model)
            snap.llm_base_url = llm_info.get("base_url", snap.llm_base_url)
            snap.llm_health = llm_info.get("health", snap.llm_health)
            snap.llm_p50_latency_ms = float(
                llm_info.get("p50_latency_ms", snap.llm_p50_latency_ms)
            )

        secrets_info = data.get("secrets")
        if isinstance(secrets_info, dict):
            snap.secret_source = str(secrets_info.get("source") or "")
            snap.secret_names = [str(n) for n in (secrets_info.get("names") or [])]

        self._snapshot.agents[agent_id] = snap

        # Update collective-level compliance (worst-agent score)
        active = [a for a in self._snapshot.agents.values() if not a.is_stale()]
        if active:
            self._snapshot.compliance_health_score = min(
                a.compliance_health_score for a in active
            )

        # ACC-12: arbiter heartbeats carry the authoritative oversight queue.
        # Other roles publish [] which we ignore so the list isn't churned
        # by interleaving heartbeats from non-arbiter agents.
        if data.get("role") == "arbiter":
            items = data.get("oversight_pending_items", [])
            if isinstance(items, list):
                self._snapshot.oversight_pending_items = items
            recent = data.get("oversight_recent_items", [])
            if isinstance(recent, list):
                self._snapshot.oversight_recent_items = recent
            missions = data.get("missions", [])
            if isinstance(missions, list):
                self._snapshot.missions = missions
            external = data.get("external_work")
            if isinstance(external, list):
                self._snapshot.external_work = {
                    str(row["item_id"]): row for row in external
                    if isinstance(row, dict) and row.get("item_id")
                }
            # `20260903-work-board-tui` Phase 2 -- plan summaries: a TUI that
            # joined after the PLAN was broadcast still gets a Board.
            plans = data.get("active_plans", [])
            if isinstance(plans, list):
                for summary in plans:
                    if isinstance(summary, dict):
                        self._apply_plan(summary)

    @handles("TASK_ASSIGN")
    def _route_task_assign(self, agent_id: str, data: dict) -> None:
        """Nothing to fold into the snapshot -- the point is the signal log.

        A signal type without a handler never reaches ``append_signal_log``,
        so until HG-40.1b item 4 no TASK_ASSIGN was ever logged live and the
        Board's single-task source (`20260903-work-board-tui` 1.2) only worked
        in tests that seed the log.  Registering the handler is the fix.
        """
        return

    @handles("TASK_COMPLETE")
    def _route_task_complete(self, agent_id: str, data: dict) -> None:
        """Increment icl_episode_count on TASK_COMPLETE.

        PR-B addition: also fan the message out to any per-task_id
        listener registered via :meth:`register_task_listener`.  This
        is the correlation point :class:`acc.channels.tui.TUIPromptChannel`
        uses to resolve the Future returned by ``receive``.  Resolving
        a Future that's been cancelled or already-set is a no-op.

        PR-telemetry addition: fold every entry from the payload's
        ``invocations`` list into ``snapshot.capability_stats`` so the
        Performance screen can render per-(skill|mcp tool) totals,
        success rates, and the most recent failure reason.
        """
        if not data.get("blocked", False):
            self._snapshot.icl_episode_count += 1

        # Clear task progress for this agent when task is done
        if agent_id and agent_id in self._snapshot.agents:
            snap = self._snapshot.agents[agent_id]
            snap.current_task_step = 0
            snap.total_task_steps = 0
            snap.task_progress_label = ""

        # PR-B — fan out to per-task_id listeners.  Pop the entry on
        # delivery so the dict doesn't grow unboundedly even if the
        # channel forgets to unregister.
        task_id = data.get("task_id", "")
        # Commit-7 — operator-reported: TASK_COMPLETE arrives in the
        # routing log but the Prompt-channel future never resolves
        # (180s timeout).  Log every TASK_COMPLETE arrival with the
        # task_id + listener-registry state so the mismatch is
        # diagnosable from acc-tui.log alone.
        registered_ids = list(self._task_listeners.keys())
        logger.info(
            "task_complete: agent=%s task_id=%r blocked=%s; "
            "registered_listeners=%s",
            agent_id,
            task_id,
            data.get("blocked", False),
            [tid[:12] for tid in registered_ids],
        )
        if task_id:
            future = self._task_listeners.pop(task_id, None)
            if future is not None and not future.done():
                future.set_result(data)
                logger.info(
                    "task_complete: resolved future for task_id=%s "
                    "(agent=%s)", task_id[:12], agent_id,
                )
            elif future is not None and future.done():
                logger.info(
                    "task_complete: future for task_id=%s was already "
                    "done (cancelled/timeout) — TASK_COMPLETE ignored",
                    task_id[:12],
                )
            elif task_id in self._task_followup_listeners:
                # 1.5 -- a continuation reply on a thread the pane still holds.
                for callback in list(self._task_followup_listeners[task_id]):
                    try:
                        callback(data)
                    except Exception:  # noqa: BLE001 -- one bad listener must not stop routing
                        logger.exception(
                            "task_complete: follow-up listener failed for %s",
                            task_id[:12],
                        )
            elif task_id in self._task_event_listeners:
                pass  # a later completion of a settling task; delivered below
            else:
                logger.warning(
                    "task_complete: NO listener for task_id=%r "
                    "(registered: %s) — operator's Prompt window will "
                    "not receive this reply",
                    task_id,
                    [tid[:12] for tid in registered_ids],
                )
            # PR-progress — TASK_COMPLETE marks end-of-task; drop any
            # progress listeners for this task_id so callers don't have
            # to manually reach for unregister_task_progress_listener.
            self._task_progress_listeners.pop(task_id, None)
            self._fan_out_task_event(data)

        # PR-1 cluster — fan TASK_COMPLETE out to per-cluster listeners
        # so the panel can transition the matching member row to its
        # done state.  Cluster listeners are NOT auto-cleared here:
        # member completions arrive serially, and the panel decides
        # when the cluster as a whole is finished (after all members
        # report) before unregistering.
        self._fan_out_cluster(data)

        # PR-telemetry — fold the capability invocations.  Pre-PR-B
        # agents emit no ``invocations`` field; the snapshot helper
        # silently skips malformed entries so version skew is harmless.
        ts = float(data.get("ts", 0.0)) or None
        for invocation in data.get("invocations") or []:
            if not isinstance(invocation, dict):
                continue
            self._snapshot.record_invocation(
                invocation,
                agent_id=agent_id,
                task_id=task_id,
                ts=ts,
            )

    @handles("ALERT_ESCALATE")
    def _route_alert_escalate(self, agent_id: str, data: dict) -> None:
        """Increment trigger counters on ALERT_ESCALATE."""
        if not agent_id:
            return
        snap = self._snapshot.agents.get(agent_id) or AgentSnapshot(agent_id=agent_id)
        reason: str = data.get("reason", "")
        if "cat_a" in reason.lower() or "cat-a" in reason.lower():
            snap.cat_a_trigger_count += 1
        else:
            snap.cat_b_trigger_count += 1
        self._snapshot.agents[agent_id] = snap

    # ------------------------------------------------------------------
    # Signal handlers — ACC-10
    # ------------------------------------------------------------------

    @handles("TASK_PROGRESS")
    def _route_task_progress(self, agent_id: str, data: dict) -> None:
        """Update per-agent task progress from a TASK_PROGRESS payload (REQ-TUI-030).

        Extracts current_step, total_steps, step_label from the nested
        ``progress`` object published by CognitiveCore.

        PR-progress addition: also fan the message out to any per-task_id
        progress listener registered via
        :meth:`register_task_progress_listener`.  The fan-out drives the
        prompt pane's live "agent thinking" surface — operators see
        ``→ step 2/3 — Generating test cases`` blocks appear in the
        transcript between their prompt and the agent's reply.
        """
        if not agent_id:
            return
        snap = self._snapshot.agents.get(agent_id) or AgentSnapshot(agent_id=agent_id)
        progress: dict = data.get("progress", {})
        snap.current_task_step = int(
            progress.get("current_step", data.get("current_step", snap.current_task_step))
        )
        snap.total_task_steps = int(
            progress.get("total_steps_estimated", data.get("total_steps", snap.total_task_steps))
        )
        snap.task_progress_label = progress.get(
            "step_label", data.get("step_label", snap.task_progress_label)
        )
        self._snapshot.agents[agent_id] = snap

        # PR-progress — fan out to per-task_id listeners.  We do NOT
        # pop the listener (unlike TASK_COMPLETE): a task may emit many
        # progress events, all should reach the callback.  Cleanup
        # happens explicitly when the channel calls
        # ``unregister_task_progress_listener`` (typically after the
        # matching TASK_COMPLETE delivers).
        task_id = data.get("task_id", "")
        if task_id:
            for cb in list(self._task_progress_listeners.get(task_id, [])):
                try:
                    cb(data)
                except Exception:
                    logger.exception(
                        "nats_observer: TASK_PROGRESS callback raised "
                        "(task_id=%s) — continuing", task_id,
                    )

        # PR-1 cluster — also fan out to per-cluster listeners so the
        # cluster panel sees forward motion across every member without
        # subscribing to each task_id individually.
        self._fan_out_cluster(data)

    @handles("QUEUE_STATUS")
    def _route_queue_status(self, agent_id: str, data: dict) -> None:
        """Update per-agent queue depth from a QUEUE_STATUS payload (REQ-TUI-028)."""
        if not agent_id:
            return
        snap = self._snapshot.agents.get(agent_id) or AgentSnapshot(agent_id=agent_id)
        snap.queue_depth = int(data.get("queue_depth", snap.queue_depth))
        self._snapshot.agents[agent_id] = snap

    @handles("BACKPRESSURE")
    def _route_backpressure(self, agent_id: str, data: dict) -> None:
        """Update per-agent backpressure state from a BACKPRESSURE payload (REQ-TUI-029).

        Valid states: OPEN | THROTTLE | CLOSED.
        """
        if not agent_id:
            return
        snap = self._snapshot.agents.get(agent_id) or AgentSnapshot(agent_id=agent_id)
        new_state = data.get("state", snap.backpressure_state)
        if new_state in ("OPEN", "THROTTLE", "CLOSED"):
            snap.backpressure_state = new_state
        snap.queue_depth = int(data.get("queue_depth", snap.queue_depth))
        self._snapshot.agents[agent_id] = snap

    @handles("PLAN")
    def _route_plan(self, agent_id: str, data: dict) -> None:
        """Store or update a PlanSnapshot from a PLAN payload (REQ-TUI-033).

        Uses plan_id as the key.  Step progress starts as PENDING for all steps.
        """
        self._apply_plan(data)

    def _apply_plan(self, data: dict) -> None:
        """Store or update a PlanSnapshot from a PLAN payload or a heartbeat
        plan summary (same shape: steps / step_progress / step_tasks / step_meta)."""
        plan_id: str = data.get("plan_id", "")
        if not plan_id:
            return

        steps: list[dict] = data.get("steps", [])
        existing = self._snapshot.active_plans.get(plan_id)
        # The executor re-broadcasts the PLAN with ``step_progress`` on every
        # transition (acc/plan.py:_broadcast).  Until `20260903-work-board-tui`
        # this handler initialised every step to PENDING and, on a
        # re-broadcast, "preserved progress" -- i.e. never read the field, so
        # the Comms DAG stayed PENDING forever.  Same bug class as #321.
        incoming = data.get("step_progress")
        progress = dict(incoming) if isinstance(incoming, dict) else {}
        step_tasks = data.get("step_tasks")
        step_meta = data.get("step_meta")

        if existing is None:
            step_progress = {
                s.get("step_id", str(i)): progress.get(s.get("step_id", str(i)), "PENDING")
                for i, s in enumerate(steps)
            }
            self._snapshot.active_plans[plan_id] = PlanSnapshot(
                plan_id=plan_id,
                collective_id=data.get("collective_id", self._collective_id),
                steps=steps,
                step_progress=step_progress,
                step_tasks=dict(step_tasks) if isinstance(step_tasks, dict) else {},
                step_meta=dict(step_meta) if isinstance(step_meta, dict) else {},
                requested_by=str(data.get("requested_by", "") or ""),
            )
        else:
            existing.steps = steps
            if data.get("requested_by"):
                existing.requested_by = str(data.get("requested_by") or "")
            existing.step_progress.update(progress)
            if isinstance(step_tasks, dict):
                existing.step_tasks.update(step_tasks)
            if isinstance(step_meta, dict):
                existing.step_meta.update(step_meta)
            existing.received_ts = time.time()

        # Keep only the 5 most recently received plans to avoid unbounded growth
        if len(self._snapshot.active_plans) > 5:
            oldest_key = next(iter(self._snapshot.active_plans))
            del self._snapshot.active_plans[oldest_key]

    @handles("KNOWLEDGE_SHARE")
    def _route_knowledge_share(self, agent_id: str, data: dict) -> None:
        """Append to the collective knowledge feed (REQ-TUI-034).

        Feed is FIFO-capped at 20 entries by CollectiveSnapshot.append_knowledge().
        """
        entry = {
            "ts": time.time(),
            "tag": data.get("tag", ""),
            "knowledge_type": data.get("knowledge_type", ""),
            "content": data.get("content", ""),
            "source_agent": agent_id,
            "confidence": float(data.get("confidence", 0.0)),
        }
        self._snapshot.append_knowledge(entry)

    @handles("EVAL_OUTCOME")
    def _route_eval_outcome(self, agent_id: str, data: dict) -> None:
        """Process EVAL_OUTCOME — update pattern count and log (REQ-TUI-034).

        EVAL_OUTCOME with nominate_for_icl=True indicates a good outcome.
        """
        if data.get("outcome") == "GOOD":
            self._snapshot.pattern_count += 1

        # Store OWASP-tagged violations if present in eval payload
        violations: list[dict] = data.get("owasp_violations", [])
        for v in violations:
            self._snapshot.append_owasp_violation({
                "ts": time.time(),
                "code": v.get("code", ""),
                "agent_id": agent_id,
                "risk_level": v.get("risk_level", ""),
                "pattern": v.get("pattern", ""),
            })

    @handles("CENTROID_UPDATE")
    def _route_centroid_update(self, agent_id: str, data: dict) -> None:
        """Update per-agent domain drift from a CENTROID_UPDATE payload.

        The arbiter broadcasts the new collective centroid; each agent's
        domain_drift_score in the snapshot reflects the last-known value from
        its HEARTBEAT.  We log the collective-level recalculation event.
        """
        # Collective-level centroid doesn't directly update AgentSnapshot;
        # per-agent domain_drift_score comes from HEARTBEAT.
        # Log the event for signal flow visibility.
        logger.debug(
            "nats_observer: CENTROID_UPDATE received (drift=%s, agents=%s)",
            data.get("drift_score"),
            data.get("agent_count"),
        )

    @handles("EPISODE_NOMINATE")
    def _route_episode_nominate(self, agent_id: str, data: dict) -> None:
        """Append to the episode nominee queue (REQ-TUI-036).

        Queue is FIFO-capped at 20 entries by CollectiveSnapshot.append_episode_nominee().
        """
        entry = {
            "ts": time.time(),
            "episode_id": data.get("episode_id", ""),
            "agent_id": agent_id,
            "score": float(data.get("eval_score", 0.0)),
            "task_type": data.get("task_type", ""),
            "status": "PENDING",
        }
        self._snapshot.append_episode_nominee(entry)

    # ------------------------------------------------------------------
    # Snapshot push
    # ------------------------------------------------------------------

    def _maybe_log_signal_counts(self) -> None:
        """Commit-6 — emit a single INFO line every 60s with the
        running per-signal-type counts.  Cheap heartbeat that lets
        the operator confirm via ``acc-tui.log`` whether the
        subscription is actively receiving (and what's flowing) —
        critical when Comm / Performance panes look empty and the
        question is "is anything arriving at all?".
        """
        now = time.time()
        if now - self._last_signal_log_ts < 60.0:
            return
        self._last_signal_log_ts = now
        if not self._signal_counters:
            logger.info("nats_observer: no signals routed in last 60s")
            return
        # Sort by frequency desc for readability.
        items = sorted(
            self._signal_counters.items(),
            key=lambda kv: -kv[1],
        )
        summary = " ".join(f"{k}={v}" for k, v in items)
        logger.info("nats_observer: routed counts (cumulative) — %s", summary)

    def _push_snapshot(self) -> None:
        """Push a snapshot copy to the update queue (non-blocking; drop if full)."""
        snapshot_copy = deepcopy(self._snapshot)
        try:
            self._queue.put_nowait(snapshot_copy)
        except asyncio.QueueFull:
            # Drop rather than block (REQ-REACT-002)
            pass

    # ------------------------------------------------------------------
    # Direct snapshot access (for testing and initial render)
    # ------------------------------------------------------------------

    @property
    def snapshot(self) -> CollectiveSnapshot:
        """Return the current snapshot (live reference — do not mutate)."""
        return self._snapshot


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _attachment_refs(data: dict) -> dict:
    """``{"attachments": [short sha256, ...]}`` when the signal names images."""
    refs = [str(r)[:12] for r in (data.get("attachments") or []) if isinstance(r, str)]
    return {"attachments": refs[:8]} if refs else {}


def _signal_key_field(signal_type: str, data: dict) -> str:
    """Return a concise summary of the key payload field for signal_flow_log."""
    _KEY_FIELDS: dict[str, str] = {
        "HEARTBEAT": "state",
        "TASK_COMPLETE": "blocked",
        "ALERT_ESCALATE": "reason",
        "TASK_PROGRESS": "step_label",
        "QUEUE_STATUS": "queue_depth",
        "BACKPRESSURE": "state",
        "PLAN": "plan_id",
        "KNOWLEDGE_SHARE": "tag",
        "EVAL_OUTCOME": "outcome",
        "CENTROID_UPDATE": "drift_score",
        "EPISODE_NOMINATE": "episode_id",
    }
    key = _KEY_FIELDS.get(signal_type, "")
    if not key:
        return ""
    val = data.get(key, "")
    if isinstance(val, dict):
        val = str(val.get("step_label", ""))
    return f"{key}={val}"
