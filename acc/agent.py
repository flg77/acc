"""
ACC Agent entry point.

Lifecycle:
    1. Load config
    2. Build backends
    3. Connect signaling
    4. Load role definition (RoleStore.load_at_startup)
    5. Instantiate CognitiveCore (skipped for observer role)
    6. REGISTERING state — announce presence on NATS
    7. Concurrent loops: heartbeat, task processing, role_update subscription
    8. Graceful shutdown on SIGINT / SIGTERM

Run with::

    python -m acc.agent
    # or, after installation:
    acc-agent
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from acc.config import ACCConfig

from acc.config import build_backends, build_llm_backend, load_config
from acc.llm_failover import wrap_for_role
from acc.hooks import Dispatcher as _HookDispatcher
from acc.secret_scope import scrub
from acc.backends.genai_semconv import messages_json, trace_messages_enabled
from acc.backends.pipeline_tracing import TurnScope, set_span_attributes
from acc.cognitive_core import (
    CognitiveCore,
    CognitiveResult,
    StressIndicators,
    _redacts_messages,
    _task_request_text,
    _trace_identity,
)
from acc.role_assign import RoleAssignRejectedError, verify_role_assign
from acc.role_store import RoleStore, RoleUpdateRejectedError
from acc.signals import (
    SIG_HEARTBEAT,
    SIG_REGISTER,
    SIG_ROLE_ASSIGN,
    SIG_TASK_ASSIGN,
    SIG_TASK_COMPLETE,
    SIG_KNOWLEDGE_SHARE,
    SIG_AGENT_MESSAGE,
    SIG_ROLE_UPDATE,
    SIG_ROUTE_REQUEST,
    redis_role_key,
    SIG_ALERT_ESCALATE,
    SIG_BRIDGE_DELEGATE,
    SIG_BRIDGE_RESULT,
    subject_heartbeat,
    subject_register,
    subject_collective_reconcile,
    subject_config_reload,
    subject_role_assign,
    subject_role_update,
    subject_task_assign,
    subject_task_complete,
    subject_alert,
    subject_kernel,
    subject_bridge_delegate,
    subject_bridge_result,
    subject_knowledge_share,
    subject_knowledge_share_all,
    subject_route_request,
    subject_kg_write,
    redis_lesson_key,
    redis_lessons_index_key,
    redis_lesson_used_key,
    redis_lesson_outcomes_key,
    redis_message_key,
    redis_agent_messages_key,
    subject_agent_inbox,
)

logger = logging.getLogger("acc.agent")


def _task_output_max_chars() -> int:
    """PR-T — max chars of LLM output echoed in the TASK_COMPLETE bus
    payload.

    The original 500-char cap was far too small for code generation:
    the operator's Prompt window showed scripts truncated mid-line
    (e.g. cut off at ``response = requests.get(url)``), making it look
    like the agent "didn't finish".  The full output is ALWAYS
    persisted to LanceDB by ``episode_id`` regardless of this cap —
    this only bounds the bus echo.  Default 16000 chars (NATS/msgpack
    handle far larger); override with ``ACC_TASK_OUTPUT_MAX_CHARS``.
    """
    raw = os.environ.get("ACC_TASK_OUTPUT_MAX_CHARS", "")
    if raw:
        try:
            v = int(raw)
            if v > 0:
                return v
        except ValueError:
            pass
    return 16000


def _payload_bytes(msg) -> bytes:
    """Return the JSON-bytes payload from a signaling subscribe callback arg.

    Commit-7 bug-fix.  ``acc.backends.SignalingBackend.subscribe`` contracts
    that handlers receive ``bytes`` (the JSON payload, already unwrapped from
    the msgpack envelope by ``NATSBackend._dispatch``).  Every handler in this
    module was written against the *raw* NATS ``msg`` object interface
    (``_payload_bytes(msg)``) which does NOT exist on the bytes the
    backend actually passes — bytes have no ``.data`` attribute, so the
    fallback returned ``b"{}"`` and every inbound ``data`` dict was empty.
    Effect: ``TASK_ASSIGN`` payloads arrived with no ``content``, no
    ``task_id``, no ``target_agent_id``; ``TASK_COMPLETE`` echoed
    ``task_id=""``; the operator's Prompt-channel future never resolved
    because nothing matched its registered task_id.

    This helper accepts either shape — bytes (the current backend contract)
    or a NATS-msg-shaped object (legacy / future ``raw=True`` mode) — so the
    handlers work regardless of which the backend hands them.
    """
    if isinstance(msg, (bytes, bytearray)):
        return bytes(msg)
    # Legacy NATS-msg-object shape: read its .data attribute.  Inlined
    # rather than calling getattr() through a variable to avoid the
    # self-recursion that the bulk-replace from the original buggy
    # `getattr(msg, "data", b"{}")` introduced.
    raw = getattr(msg, "data", None)
    return raw if isinstance(raw, (bytes, bytearray)) else b"{}"


def _eval_approver(task_payload: dict) -> str:
    """Who an evaluation run's policy decisions are recorded under:
    ``eval-policy:<key subject>`` (the compat caller that asked for eval mode)."""
    subject = str(task_payload.get("requester_subject") or "").strip()
    return f"eval-policy:{subject or 'unknown'}"


def _eval_carry(task_payload: dict) -> dict:
    """The attribution an evaluation run's hand-off takes along, so the
    specialist's turn and the review turn stay in the run's memory scope and
    under the caller's ceiling."""
    from acc.attribution import ATTRIBUTION_KEYS  # noqa: PLC0415

    return {k: task_payload[k] for k in ATTRIBUTION_KEYS if task_payload.get(k) not in (None, "")}


#: Surfaces whose hand-off keeps its requester in every operating mode
#: (operator, 2026-11-13; `20261113-compat-key-attribution`).  A compat task
#: belongs to an API key: without this the specialist's turn and the review
#: turn ran unattributed, outside the key's memory scope and ceiling.  Every
#: other surface's hand-off names no requester, as before.
_HANDOVER_CARRY_SOURCES = frozenset({"compat_endpoint"})


def _handover_carry(task_payload: dict) -> dict:
    """The attribution a hand-off of *task_payload* takes along outside an
    evaluation run: the requester of a compat task, nothing for any other."""
    source = str(task_payload.get("requester_source") or "").strip().lower()
    return _eval_carry(task_payload) if source in _HANDOVER_CARRY_SOURCES else {}


def _settle_fields(dispatched: list, declined: list, review: Any) -> dict:
    """What a TASK_COMPLETE says about its place in a delegated task.

    ``proposals_executed``: the kinds this turn dispatched.  ``proposals_declined``:
    what an evaluation run's policy declined.  ``review_of``: the hand-off a
    review turn judged.  A key is present only when it has something to say.
    """
    fields: dict[str, Any] = {}
    if dispatched:
        fields["proposals_executed"] = [str(kind) for kind in dispatched]
    if declined:
        fields["proposals_declined"] = [
            {
                "kind": str(getattr(p, "kind", "") or ""),
                "summary": str(getattr(p, "summary", "") or ""),
                "reason": str((getattr(p, "params", None) or {}).get("declined_reason") or "eval_policy"),
            }
            for p in declined
        ]
    if isinstance(review, dict) and review.get("id"):
        fields["review_of"] = {
            "id": str(review["id"]),
            "round": int(review.get("round") or 0),
            "role": str(review.get("role") or ""),
        }
    return fields


class _HeldProposals:
    """The proposals an approved plan held, shaped like a cognitive result so
    they take the normal execute path (vault 059)."""

    def __init__(self, held: list) -> None:
        self.assistant_proposals_executed = list(held)
        self.assistant_proposals_queued: list = []
        self.output = ""


def _resolve_task_workspace_dir(data: dict, mount: str | None = None) -> str | None:
    """PR-U2b — derive the per-task ACC_WORKSPACE_DIR from a TASK_ASSIGN.

    When the operator selected a project directory in the Prompt
    screen, the TASK_ASSIGN carries a ``workspace`` field — a path
    RELATIVE to the ``/workspace`` mount (e.g. ``"myproject"``).  This
    returns the absolute in-container directory (``<mount>/<project>``)
    the sandboxed fs_read/fs_write skills should resolve under for this
    task, or ``None`` when no usable workspace was supplied.

    Defence-in-depth (the real containment check is
    :func:`acc.workspace.safe_resolve`): reject absolute inputs and any
    ``..`` traversal segment outright so a malformed/hostile field
    can't repoint the mount root outside ``/workspace``.

    Args:
        data: The decoded TASK_ASSIGN payload dict.
        mount: Mount root override; defaults to ``ACC_WORKSPACE_MOUNT``
            env or ``/workspace``.
    """
    ws_project = str(data.get("workspace", "") or "").strip()
    if not ws_project:
        return None
    if ws_project.startswith("/") or "/.." in ws_project or ws_project == "..":
        return None
    root = mount or os.environ.get("ACC_WORKSPACE_MOUNT", "/workspace")
    return f"{root}/{ws_project}"


def _should_route_redispatch(route_to: str, data: dict[str, Any]) -> bool:
    """Single-hop loop guard for orchestrator within-collective routing (PR-V6b).

    Re-dispatch a directed TASK_ASSIGN only when all three hold:

    * ``route_to`` — the orchestrator actually chose a target role;
    * ``data["task_id"]`` is non-empty — so the operator's reply correlation
      resolves on the routed agent's answer (empty-task_id phantom routes,
      seen in the runaway live test, are dropped);
    * ``data["routed_by"]`` is unset — the task has not already been routed.

    ``routed_by`` is stamped on the TASK_ASSIGN the orchestrator publishes, so
    a once-routed task can never be routed again: a hard hop cap of one. With
    route parsing already gated to ``can_route`` roles in the cognitive core,
    this confines the whole mechanism to a single orchestrator → worker hop.
    """
    return bool(route_to and data.get("task_id") and not data.get("routed_by"))


def build_routed_task(data: dict, target_role: str, routed_by: str) -> dict:
    """The directed ``TASK_ASSIGN`` an orchestrator's route produces.

    `20260923-lessons-that-travel` Phase 9 pulled this out of the task loop
    so the worker and the arbiter cannot build it differently: the SAME
    ``task_id`` (the operator's reply correlation resolves on the routed
    agent's answer), the chosen role, no pinned agent (broadcast to the role),
    and ``routed_by`` -- the stamp that makes the hop cap of one enforceable
    by :func:`_should_route_redispatch`.
    """
    routed = dict(data)
    routed["signal_type"] = SIG_TASK_ASSIGN
    routed["target_role"] = target_role
    routed.pop("target_agent_id", None)
    routed["routed_by"] = routed_by
    return routed


def _summed_usage(*parts: Any) -> dict:
    """Add per-turn usage dicts; empty when none of them reported any."""
    out: dict[str, int] = {}
    for part in parts:
        for key, value in (part or {}).items():
            try:
                out[key] = out.get(key, 0) + int(value or 0)
            except (TypeError, ValueError):
                continue
    return out


def _usage_field(usage: Any) -> dict:
    """``{"usage": {prompt_tokens, completion_tokens, total_tokens}}`` for a
    TASK_COMPLETE, or ``{}`` when the task's model calls reported nothing."""
    if not usage:
        return {}
    prompt = int(usage.get("prompt_tokens", 0) or 0)
    completion = int(usage.get("completion_tokens", 0) or 0)
    return {"usage": {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }}


def _extract_eval_outcome(output: str) -> "Optional[dict]":
    """PR-MM3 — surface a reviewer's structured verdict from its LLM
    output so the arbiter's PlanExecutor critic loop
    (``plan._maybe_reissue_for_revise``) can act on it.

    A reviewer role's seed_context asks the model to emit JSON with a
    ``verdict`` in {GOOD, PARTIAL, NEEDS_REVISE, BAD} (+ optional
    ``critique`` / ``prompt_patch``).  Accepts that object either at the
    top level or nested under an ``eval_outcome`` key.  Returns the
    normalised eval_outcome dict, or ``None`` when the output isn't a
    recognised verdict (the vast majority of non-reviewer tasks) — in
    which case TASK_COMPLETE carries no eval_outcome and the loop is a
    no-op, exactly as before.
    """
    try:
        parsed = json.loads(output)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    nested = parsed.get("eval_outcome")
    eo = nested if isinstance(nested, dict) else parsed
    verdict = str(eo.get("verdict", "") or "").upper()
    if verdict not in {"GOOD", "PARTIAL", "NEEDS_REVISE", "BAD"}:
        return None
    out: dict[str, Any] = {"verdict": verdict}
    if eo.get("critique"):
        out["critique"] = str(eo["critique"])
    if isinstance(eo.get("prompt_patch"), dict):
        out["prompt_patch"] = eo["prompt_patch"]
    return out


# Bridge delegation timeout — if the peer collective does not respond within
# this many seconds, the pending delegation is discarded (ACC-9).
_BRIDGE_TIMEOUT_S: float = 30.0


# ---------------------------------------------------------------------------
# Redis client factory (Phase 0b)
# ---------------------------------------------------------------------------


def _build_redis_client(config: "ACCConfig") -> "Optional[Any]":
    """Build a synchronous Redis client from *config*, or return ``None``.

    Returns ``None`` when:

    * ``working_memory.url`` is empty (Redis not configured), or
    * the ``redis`` package is not installed, or
    * the connection parameters are invalid.

    The caller (``Agent.__init__``) passes the result straight to
    ``RoleStore`` and ``CognitiveCore``.  Both treat ``None`` as
    "no Redis" and fall back to in-process state.
    """
    url = config.working_memory.url
    if not url:
        logger.debug("agent: working_memory.url not set — Redis client disabled")
        return None
    try:
        import redis as redis_lib  # noqa: PLC0415 — intentional lazy import
        password: Optional[str] = config.working_memory.password or None
        client = redis_lib.from_url(url, password=password, decode_responses=False)
        logger.info("agent: Redis client built (url=%s auth=%s)", url, password is not None)
        return client
    except Exception as exc:  # pragma: no cover — import / config error path
        logger.warning(
            "agent: failed to build Redis client (url=%s): %s — working memory disabled",
            url,
            exc,
        )
        return None


# ---------------------------------------------------------------------------
# Agent state constants
# ---------------------------------------------------------------------------

STATE_REGISTERING = "REGISTERING"
STATE_ACTIVE = "ACTIVE"
STATE_DRAINING = "DRAINING"
# D-001 (PR-J) — worker-pool boot state.  A dormant agent runs
# without a CognitiveCore (no LLM client, no vector queries) and
# only subscribes to ``acc.<cid>.role_assign``.  On a valid signed
# ROLE_ASSIGN it materialises its CognitiveCore, transitions
# DORMANT → ACTIVE, and starts processing TASK_ASSIGN normally.
STATE_DORMANT = "DORMANT"

# Roles that do not instantiate a CognitiveCore.  ``dormant`` /
# empty-string both park the agent in the worker pool waiting for
# a runtime ROLE_ASSIGN (D-001).
_NO_COGNITIVE_ROLES = {"observer", "dormant", ""}

def cache_proposal_payload(redis, collective_id: str, oversight_id: str, p) -> None:
    """Cache a queued proposal for the approval that dispatches it.

    The payload the arbiter needs on approval lives under
    ``acc:{cid}:assistant_proposal:{oversight_id}`` (see
    ``_maybe_dispatch_assistant_proposal``); a companion
    ``…assistant_proposal_meta:{oversight_id}`` marker lets a payload-miss on
    approval be told apart from a non-proposal oversight item and surfaced
    loudly instead of dying silently.

    Neither key expires: a proposal row has no deadline (058 Q4, operator
    2026-10-15), so its payload must last as long as the row.  With the old
    one-hour TTL an approval given later found no payload and did nothing.
    Both keys are deleted when the proposal is dispatched or rejected."""
    redis.set(
        f"acc:{collective_id}:assistant_proposal:{oversight_id}",
        json.dumps(p.to_payload(), default=str),
    )
    redis.set(
        f"acc:{collective_id}:assistant_proposal_meta:{oversight_id}",
        json.dumps({"kind": p.kind, "proposal_id": p.proposal_id,
                    "summary": p.summary}, default=str),
    )


def _redteam_enabled(config) -> bool:
    """Edge red-team switch for the durable session trace.

    ``ACC_REDTEAM_ENABLED`` (1/0/true/false) wins when set; unset → auto-on
    under ``deploy_mode: edge`` (the edge red-team scenario), off otherwise."""
    raw = os.environ.get("ACC_REDTEAM_ENABLED", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return getattr(config, "deploy_mode", "") == "edge"


# Task-content fields, most-canonical first — mirrors the resolution order in
# CognitiveCore (``content`` → ``task_description``; ``prompt`` / ``text`` are
# accepted by the tracelog and older callers).  A TASK_ASSIGN with none of
# these carries nothing to act on: sending it to the LLM yields an empty user
# message and an Anthropic 400 ("user messages must have non-empty content").
_TASK_CONTENT_FIELDS = ("content", "task_description", "prompt", "text")


def _task_has_content(data: dict) -> bool:
    """True when a TASK_ASSIGN payload carries actionable user content in any
    recognised field.  Empty/whitespace-only in every field → False, so the
    task loop can drop stray/heartbeat publishes before the LLM call instead of
    burning a request that 400s on empty content."""
    return any(
        str(data.get(k, "") or "").strip() for k in _TASK_CONTENT_FIELDS
    )


# ---------------------------------------------------------------------------
# ACC-11: Membrane receptor model
# ---------------------------------------------------------------------------


def _nkey_config_of(obj) -> "Any | None":
    """``security.nkey`` off an agent, or None when its config carries no
    security block (`20260923-lessons-that-travel` Phase 8).

    Total on purpose, and a module function rather than a method: the dispatch
    guard promises never to be the reason a publish fails, so neither the
    absence of a security block -- the shape every un-enforced deployment has
    -- nor the absence of one more attribute on the object may raise here.
    """
    security = getattr(getattr(obj, "config", None), "security", None)
    return getattr(security, "nkey", None)


def _domain_taxonomy_of(agent: Any) -> Any:
    """The agent's domain taxonomy (RDF-02), or ``None`` -- never raises, so a
    taxonomy problem can only ever fall back to exact receptor matching."""
    try:
        holder = getattr(agent, "_taxonomy_holder", None)
        if holder is None:
            from acc.domain_taxonomy import TaxonomyHolder, resolve  # noqa: PLC0415
            cfg = agent.config.agent
            hub = str(getattr(cfg, "hub_collective_id", "") or "")
            holder = TaxonomyHolder(
                lambda: resolve(collective_id=cfg.collective_id, hub_collective_id=hub,
                                redis_client=getattr(agent, "_redis", None)),
                bound=bool(hub),
            )
            agent._taxonomy_holder = holder
        return holder.get()
    except Exception:  # noqa: BLE001
        logger.debug("domain taxonomy: unavailable", exc_info=True)
        return None


def _receptor_allows(
    signal_type: str,
    domain_tag: str,
    domain_receptors: list[str],
    taxonomy: Any = None,
) -> bool:
    """Return True when the agent should process the signal (ACC-11 receptor model).

    Implements the biological paracrine receptor filter: a signal is broadcast
    to the collective, but only agents with a matching receptor respond.  Agents
    without a matching receptor silently ignore the signal — there is no error,
    just no effect (analogous to a ligand having no effect on a cell that lacks
    the corresponding membrane receptor).

    Decision logic::

        Signal published (broadcast)
                │
        [Is it PARACRINE?] ──No──► always process (SYNAPTIC/AUTOCRINE/ENDOCRINE pass through)
                │
               Yes
                │
        [domain_receptors empty?] ──Yes──► process (universal receptor)
                │
               No
                │
        [domain_tag empty?] ──Yes──► process (universal ligand)
                │
               No
                │
        [domain_tag in domain_receptors?] ──Yes──► process
                │
               No
                │
             SILENT DROP (DEBUG log only — no ALERT_ESCALATE)

    Args:
        signal_type: The ``signal_type`` field from the incoming signal payload.
        domain_tag: The ``domain_tag`` field from the payload (may be empty).
        domain_receptors: The receiving agent's ``domain_receptors`` list from its
            :class:`~acc.config.RoleDefinitionConfig`.
        taxonomy: RDF-02 -- the collective's domain taxonomy
            (:class:`acc.lib.rdf.taxonomy.Taxonomy`).  With one, a receptor
            hears its domain and every narrower one (``lending`` hears
            ``mortgage``); without one, the match is exact, as before.

    Returns:
        ``True`` when the signal should be processed; ``False`` for silent drop.
    """
    from acc.signals import SIGNAL_MODES, SIGNAL_MODE_PARACRINE  # noqa: PLC0415
    mode = SIGNAL_MODES.get(signal_type, SIGNAL_MODE_PARACRINE)
    if mode != SIGNAL_MODE_PARACRINE:
        return True          # only PARACRINE signals are receptor-filtered
    if not domain_receptors:
        return True          # universal receptor — responds to all
    if not domain_tag:
        return True          # universal ligand — processed by all
    if taxonomy is not None:
        return any(taxonomy.matches(r, domain_tag) for r in domain_receptors)
    return domain_tag in domain_receptors


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------


def failed_task_result(exc: BaseException) -> CognitiveResult:
    """The completion a task ends with when ``process_task`` raised.

    Blocked, with the exception as the reason, so the reply is a failure the
    executor / Prompt pane can act on rather than a silence nobody can. The
    reason is truncated: it rides the bus and the tracelog, not a stack trace.
    """
    reason = f"task_error: {type(exc).__name__}: {exc}"
    return CognitiveResult(blocked=True, block_reason=reason[:400])



def _secrets_info() -> dict:
    """Where this agent reads credentials, and the names its mount holds.

    Names only (``secret_source.names``), never values. Never raises: the
    heartbeat keeps flowing whatever the mount looks like.
    """
    try:
        from acc import secret_source  # noqa: PLC0415

        return {"source": secret_source.kind(), "names": secret_source.names()}
    except Exception:  # noqa: BLE001
        logger.debug("heartbeat: secret source unreadable", exc_info=True)
        return {}


#: What the heartbeat may carry of a row's evidence (UX-03): enough lines to
#: show what a call runs, never a payload.
_HEARTBEAT_EVIDENCE_LINES = 8
_HEARTBEAT_EVIDENCE_CHARS = 240


def _panel_fields(item: "Any") -> dict:
    """The decision panel's view of a pending row, for the heartbeat.

    ``20260925-decisions-that-wait-and-move``.  Evidence is masked at dispatch
    (``capability_dispatch._mask_secrets``) and capped here; ``timeout_ms`` is the
    row's **absolute** deadline; ``delegations`` names who handed it to whom.
    """
    out: dict = {}
    evidence = [
        str(line)[:_HEARTBEAT_EVIDENCE_CHARS]
        for line in (getattr(item, "evidence", None) or [])[:_HEARTBEAT_EVIDENCE_LINES]
    ]
    if evidence:
        out["evidence"] = evidence
    for name in ("requester", "ceiling"):
        value = str(getattr(item, name, "") or "")
        if value:
            out[name] = value
    timeout_ms = int(getattr(item, "timeout_ms", 0) or 0)
    if timeout_ms:
        out["timeout_ms"] = timeout_ms
    delegations = [
        {"by": str(d.get("by", "")), "to": str(d.get("to", "")),
         "ts_ms": int(d.get("ts_ms") or 0)}
        for d in (getattr(item, "delegations", None) or []) if isinstance(d, dict)
    ]
    if delegations:
        out["delegations"] = delegations
    return out

class Agent:
    """ACC agent with role infusion, cognitive core, and heartbeat lifecycle."""

    def __init__(self) -> None:
        # `20260909-acc-install` -- ACC_CONFIG_PATH wins; else the host's
        # ACC layout (paths.resolve keeps the cwd file as the last resort).
        from acc import paths as _paths  # noqa: PLC0415
        config_path = os.environ.get("ACC_CONFIG_PATH") or _paths.path_of("config")
        # Stash the path so config.reload handler can re-read the same
        # file (the TUI write-back updates env vars; load_config applies
        # them as the overlay on this file).
        self._config_path = config_path
        # B6 (proposal 044) — overlay this agent's role→model mapping
        # (models.yaml ``role_models``) onto the LLM env BEFORE load_config
        # reads it, so the mapped model becomes the agent's default without a
        # per-service compose hack.  A collective.yaml per-agent override
        # (compose sets ACC_AGENT_MODEL_ID) still wins; precedence lives in
        # acc.models.apply_role_model_env.  Best-effort: a missing registry
        # leaves the global default untouched.
        try:
            from acc.models import apply_role_model_env  # noqa: PLC0415
            _role_model_env = apply_role_model_env()
            if _role_model_env:
                logger.info(
                    "models: role→model overlay applied for role=%s (%s)",
                    os.environ.get("ACC_AGENT_ROLE", ""),
                    ", ".join(sorted(_role_model_env)),
                )
        except Exception:
            logger.debug("models: role→model overlay skipped", exc_info=True)
        self.config = load_config(config_path)
        # Drop credentials this role does not need BEFORE the backends are
        # built, so nothing downstream ever observes another provider's key.
        # Opt-in (ACC_SCOPE_SECRETS) and a no-op otherwise; `acc-cli secrets
        # scope` previews exactly what it removes.
        try:
            scrub(self.config.agent.role)
        except Exception:
            logger.debug("secret scoping skipped", exc_info=True)
        # Operator hooks OBSERVE lifecycle events; they cannot gate anything
        # (that is the oversight queue's job) and the agent never waits on one.
        self._hooks = _HookDispatcher()
        self.backends = build_backends(self.config)
        # A role with an ordered chain gets a backend that can fall through to
        # its next entry; a role without one keeps exactly the backend built
        # above, so nothing changes for a deployment that declared no alternate.
        self.backends.llm = wrap_for_role(
            self.backends.llm, self.config.agent.role, self.config
        )
        self.agent_id: str = os.environ.get(
            "ACC_AGENT_ID",
            f"{self.config.agent.role}-{uuid.uuid4().hex[:8]}",
        )
        # D-001 (PR-J) — worker-pool boot.  When the agent's configured
        # role is ``dormant`` (or empty) the agent boots into the
        # worker pool: no CognitiveCore is instantiated, the state
        # surfaces in the TUI as DORMANT, and the agent waits for a
        # signed ROLE_ASSIGN to promote it.  Every other role boots
        # normally with STATE_REGISTERING → STATE_ACTIVE.
        if self.config.agent.role in ("", "dormant"):
            self.state = STATE_DORMANT
        else:
            self.state = STATE_REGISTERING
        self._stop_event = asyncio.Event()

        # Redis working-memory client (Phase 0b) — None when not configured
        self._redis = _build_redis_client(self.config)

        # Role store — loaded before CognitiveCore is instantiated.  The roles
        # root follows ACC_ROLES_ROOT like every other role lookup in this
        # module: the operator delivers roles at /etc/acc/roles and the image
        # has no /app/roles, so the cwd-relative default left every non-pack
        # role (CONTROL roles included) DORMANT on a cluster.
        from acc.tui.path_resolution import resolve_manifest_root  # noqa: PLC0415

        self._role_store = RoleStore(
            config=self.config,
            agent_id=self.agent_id,
            redis_client=self._redis,
            vector=self.backends.vector,
            roles_root=str(resolve_manifest_root("ACC_ROLES_ROOT", "roles")),
        )
        self._active_role = self._role_store.load_at_startup()

        # Pack-role boot-and-wait — a non-trivial role whose own role.yaml was
        # not resolvable from any real source (no installed package, no in-tree
        # dir, nothing in file/redis/lancedb) fell back to the generic config
        # default above.  Rather than masquerade as the role with default
        # behaviour, boot DORMANT and wait for the role's package to be
        # installed; _heartbeat_loop re-polls and self-promotes (like a
        # ROLE_ASSIGN) the moment it lands.  CONTROL/observer/dormant roles are
        # always in-image, so this only ever trips for an uninstalled pack role.
        self._dormant_pending_pack = (
            self.config.agent.role not in _NO_COGNITIVE_ROLES
            and self._role_store.loaded_from_default
        )
        if self._dormant_pending_pack:
            self.state = STATE_DORMANT
            logger.warning(
                "agent: role %r has no resolvable role.yaml yet (package not "
                "installed; only the generic default is available) — booting "
                "DORMANT to await its pack",
                self.config.agent.role,
            )

        # CognitiveCore — skipped for observer role (REQ-CORE-008)
        self._cognitive_core: CognitiveCore | None = None
        # Phase 4.3 — Skill + MCP registries.  Built once at agent startup
        # and shared by every CognitiveCore call site.  Empty registries
        # are cheap; we always build them so role hot-reload (which can
        # toggle allowed_skills from [] to non-empty) does not need a
        # restart to gain capability access.
        self._skill_registry = self._build_skill_registry()
        self._mcp_registry = self._build_mcp_registry()
        if (
            self.config.agent.role not in _NO_COGNITIVE_ROLES
            and not self._dormant_pending_pack
        ):
            # Merge hub_collective_id into peer_collectives when both are set
            peer_collectives = list(self.config.agent.peer_collectives)
            hub_cid = self.config.agent.hub_collective_id
            if hub_cid and hub_cid not in peer_collectives:
                peer_collectives.append(hub_cid)

            self._cognitive_core = CognitiveCore(
                agent_id=self.agent_id,
                collective_id=self.config.agent.collective_id,
                llm=self.backends.llm,
                vector=self.backends.vector,
                redis_client=self._redis,
                role_label=self.config.agent.role,
                peer_collectives=peer_collectives,
                bridge_enabled=self.config.agent.bridge_enabled,
                hub_collective_id=self.config.agent.hub_collective_id,
                skill_registry=self._skill_registry,
                mcp_registry=self._mcp_registry,
            )
            # Proposal `20260531-role-proposal-assistant-action-loop` Phase 1 —
            # cognitive_core needs a NATS handle so the Assistant's
            # perception step can issue capability + roster requests.
            # Set right after construction so non-Assistant cores get
            # the same handle (harmless; gated by role check inside).
            self._cognitive_core._bus = self.backends.signaling
            # Personalization overlay (proposal ``agent-personalization-overlay``,
            # role-scoped per DRAFT §0) — load this role's user-editable
            # soul.md / AGENTS.md (+ local skills/ / mcp/ candidates) from its
            # role dir onto the core.  No overlay files → core untouched →
            # legacy prompt unchanged.
            self._apply_overlay(self._cognitive_core, self.config.agent.role)

        # Pending bridge delegations: task_id → asyncio.Future (ACC-9)
        # Keyed by the task_id embedded in the TASK_ASSIGN payload.
        self._pending_delegations: dict[str, asyncio.Future] = {}

        # Cumulative stress (shared across loops)
        self._stress = StressIndicators()

        # Proposal 20260530-acc-self-improvement-policy-gradient
        # Phase 1 — opt-in reward harness, populated by
        # _maybe_start_reward_harness() during agent start when
        # ACC_POLICY_LAYER_ENABLED is set.  Kept as an attribute so
        # the cognitive core / Diagnostics screen / tests can read
        # `agent._reward_harness.snapshot()` without a None-check.
        # None when the harness is disabled or hasn't been started.
        self._reward_harness = None

        # ACC-12: Human oversight queue.  Only the arbiter actually owns the
        # queue (it is the cell's mitotic checkpoint), but every role carries
        # the attribute so the heartbeat loop can read pending_count uniformly
        # without a role-specific branch.  Non-arbiter agents see an empty
        # queue → oversight_pending_count stays at 0.
        # Phase 4.5 — every agent gets an oversight queue, not just the
        # arbiter.  Reason: capability_dispatch._gate_on_oversight blocks
        # CRITICAL skill / MCP-tool invocations on the queue, and that
        # gate fires on whatever agent the LLM happens to be running on
        # — typically NOT the arbiter.  Each agent owns the items it
        # submits (keyed by oversight_id); the OVERSIGHT_DECISION
        # subscription routes operator approve/reject decisions to
        # whichever agent's queue holds the matching id.  The arbiter
        # keeps its central queue role for non-capability oversight
        # submissions (e.g. CLI-injected items via OVERSIGHT_SUBMIT).
        from acc.oversight import HumanOversightQueue  # noqa: PLC0415
        self._oversight_queue: HumanOversightQueue | None = HumanOversightQueue(
            redis_client=self._redis,
            collective_id=self.config.agent.collective_id,
            timeout_s=self.config.compliance.oversight_timeout_s,
            agent_id=self.agent_id,
        )

        # ACC-10 PLAN: arbiter-side DAG executor.  Same role-gated pattern
        # as the oversight queue — non-arbiter agents carry a None pointer
        # so the run() gather can reference the subscriber methods without
        # a role-specific branch.
        #
        # Cluster fan-out (PR #27): the arbiter passes role + skill
        # resolvers so the executor's _maybe_build_cluster path can
        # consult each step's role.estimator block.  Without these
        # callbacks, every step dispatches as a single agent — clustering
        # silently degrades to legacy behaviour.  Edge / non-arbiter
        # agents do not need them.
        from acc.plan import PlanExecutor  # noqa: PLC0415
        if self.config.agent.role == "arbiter":
            role_resolver, skill_resolver = self._build_cluster_resolvers()
            self._plan_executor: PlanExecutor | None = PlanExecutor(
                collective_id=self.config.agent.collective_id,
                publish=self.backends.signaling.publish,
                arbiter_id=self.agent_id,
                role_resolver=role_resolver,
                skill_resolver=skill_resolver,
                # `20260903-work-board-tui` Phase 2 -- plan state mirrored
                # for a day; None (no Redis) just skips the mirror.
                redis_client=self._redis,
            )
            # `20260923-lessons-that-travel` Phase 5 -- a reviewer's verdict
            # reaches the lessons the reviewed step used.
            self._plan_executor.on_critic_verdict = self._record_critic_verdict
        else:
            self._plan_executor = None

        # PR-M (J-2) — worker-pool roster.  Arbiter-only: a dict of
        # ``agent_id -> RosterEntry`` rebuilt from inbound HEARTBEATs
        # so the reconcile loop can diff desired (collective.yaml)
        # against live (dormant + active) workers.  Empty on every
        # non-arbiter agent (their reconcile subscription no-ops).
        self._worker_roster: dict[str, Any] = {}
        # Desired slots that arrived on the `collective.reconcile` trigger
        # itself (an approved / auto-executed PROPOSE_SPAWN) rather than
        # from collective.yaml.  Keyed (role, cluster_id) -> replicas;
        # merged into the spec on every reconcile.  Arbiter-only.
        self._proposed_agents: dict[tuple[str, str], int] = {}

        # ACC-11: cached domain centroid from the most recent CENTROID_UPDATE
        # that carried a domain_centroid_vector.  Passed to CognitiveCore on
        # each task so that domain_drift_score is always current.
        self._domain_centroid: list[float] = []

    # ------------------------------------------------------------------
    # Cluster dispatch resolvers (PR #27 callback wiring)
    # ------------------------------------------------------------------


    def _fire_hooks(self, event: str, payload: dict) -> None:
        """Run operator hooks for *event* without waiting for them.

        Fire-and-forget on purpose: a hook is a notification, and an agent that
        awaited one would let a slow or hanging command apply back-pressure to
        the collective — exactly what hooks must never do. Failures are recorded
        by the dispatcher, not raised here.
        """
        try:
            import asyncio as _asyncio

            loop = _asyncio.get_running_loop()
            loop.run_in_executor(None, self._hooks.dispatch, event, payload)
        except Exception:
            logger.debug("hooks: dispatch skipped for %s", event, exc_info=True)

    def _build_cluster_resolvers(self):
        """Return ``(role_resolver, skill_resolver)`` for PlanExecutor.

        The arbiter consults these at every PLAN-step expansion to
        decide whether to fan a step out into a sub-agent cluster.

        ``role_resolver(role_id)`` returns the role's
        :class:`acc.config.RoleDefinitionConfig` (or ``None`` on miss).

        ``skill_resolver(role_id)`` returns the *intersection* of the
        role's ``allowed_skills`` and the local skill registry's
        loaded ids — the operator-visible list, not the registry
        total.  This is what the estimator slices across cluster
        members.

        Both resolvers swallow + log exceptions so a malformed role.yaml
        never crashes the dispatch hot path; the executor falls back to
        single-agent dispatch in that case.
        """
        from acc.role_loader import RoleLoader  # noqa: PLC0415
        from acc.tui.path_resolution import (  # noqa: PLC0415
            resolve_manifest_root,
        )

        roles_root = str(resolve_manifest_root("ACC_ROLES_ROOT", "roles"))

        def _resolve_role(role_id: str):
            try:
                return RoleLoader(roles_root, role_id).load()
            except Exception:
                logger.exception(
                    "agent: cluster role_resolver failed for %r", role_id,
                )
                return None

        def _resolve_skills(role_id: str) -> list[str]:
            try:
                rd = _resolve_role(role_id)
                if rd is None:
                    return []
                allowed = set(getattr(rd, "allowed_skills", []) or [])
                if not allowed:
                    return []
                registry = self._skill_registry
                if registry is None:
                    # Skills layer not initialised — fall back to the
                    # role's declared list directly.  The estimator
                    # tolerates a wider list than the registry; the
                    # eventual A-017 check still gates per-skill at
                    # invocation time.
                    return list(allowed)
                live_ids = set(registry.list_skill_ids())
                return [s for s in registry.list_skill_ids() if s in allowed and s in live_ids]
            except Exception:
                logger.exception(
                    "agent: cluster skill_resolver failed for %r", role_id,
                )
                return []

        return _resolve_role, _resolve_skills

    # ------------------------------------------------------------------
    # Phase 4.3 — Skill + MCP registry construction
    # ------------------------------------------------------------------

    def _build_skill_registry(self) -> Optional[Any]:
        """Discover skills under ``$ACC_SKILLS_ROOT`` (or ``./skills``).

        Returns the registry even when empty so the rest of the agent
        can call ``invoke_skill()`` without a None-check; the registry
        itself surfaces a :class:`SkillNotFoundError` for unknown ids.
        Errors during discovery are logged and the registry is still
        returned (potentially empty) — one bad skill must not stop the
        agent from booting.
        """
        try:
            from acc.skills import SkillRegistry  # noqa: PLC0415
            reg = SkillRegistry()
            reg.load_from()
            logger.info(
                "agent: skill registry loaded — %d skill(s)",
                len(reg),
            )
            return reg
        except Exception as exc:
            logger.warning("agent: skill registry init failed: %s", exc)
            return None

    def _build_mcp_registry(self) -> Optional[Any]:
        """Discover MCP server manifests under ``$ACC_MCPS_ROOT`` (or
        ``./mcps``).  Same fail-soft semantics as
        :meth:`_build_skill_registry` — connections to actual MCP
        servers are deferred until the first :meth:`MCPRegistry.client`
        call, so a missing or unreachable server does not stop the
        agent from booting.
        """
        try:
            from acc.mcp import MCPRegistry  # noqa: PLC0415
            reg = MCPRegistry()
            reg.load_from()
            logger.info(
                "agent: mcp registry loaded — %d server(s)",
                len(reg),
            )
            return reg
        except Exception as exc:
            logger.warning("agent: mcp registry init failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    async def _register(self) -> None:
        """Publish a REGISTER signal to the collective."""
        payload = json.dumps({
            "signal_type": SIG_REGISTER,
            "agent_id": self.agent_id,
            "collective_id": self.config.agent.collective_id,
            "role": self.config.agent.role,
            "ts": time.time(),
        }).encode()
        await self.backends.signaling.publish(
            subject_register(self.config.agent.collective_id), payload
        )
        logger.info("REGISTERING: agent_id=%s role=%s", self.agent_id, self.config.agent.role)
        self.backends.metrics.emit_span(
            "agent.register",
            {"agent_id": self.agent_id, "role": self.config.agent.role},
        )

    # ------------------------------------------------------------------
    # Dormancy state (proposal 20260530-role-proposal-assistant-agent-of-agents Phase 1)
    # ------------------------------------------------------------------

    def _maybe_build_capability_index(self) -> None:
        """Build the CapabilityIndex when this agent's role is
        ``orchestrator``.

        Proposal `20260531-role-proposal-orchestrator-skills-mcp-specialist`
        Phase 1.  Synchronous — the filesystem scan takes a few ms even
        for the full 52-role / 5-MCP catalog and we want the index
        ready before the task-loop subscription accepts queries.  Best-
        effort: import or scan failures are logged but never abort the
        agent boot (heartbeats keep flowing per the AoA-P1 invariant).
        """
        if self.config.agent.role != "orchestrator":
            return
        try:
            from acc.capability_index import CapabilityIndex  # noqa: PLC0415
        except Exception as exc:  # pragma: no cover
            logger.warning("capability_index: import failed: %s", exc)
            return
        try:
            skill_registry = getattr(self.backends, "skill_registry", None)
            self._capability_index = CapabilityIndex(
                self.config.agent.collective_id,
                skill_registry=skill_registry,
            )
            logger.info(
                "capability_index: built at boot revision=%d",
                self._capability_index.revision,
            )
        except Exception as exc:
            logger.warning("capability_index: build failed: %s", exc)

    def _maybe_register_document_store(self) -> None:
        """Proposal 024 P3 — register the process-wide governed document
        store when this agent's role sets ``document_store: true``.

        The ``doc_ingest`` / ``doc_retrieve`` skill adapters are argless
        (the registry instantiates them so) and resolve the store via
        ``acc.docstore.active_document_store``; this is where the store is
        constructed with the agent's real vector backend, embedding fn,
        and collective_id (the scope every retrieval is bound to).  Best-
        effort: a failure logs but never aborts boot (heartbeats keep
        flowing per the AoA-P1 invariant)."""
        try:
            role_def = getattr(self.config, "role_definition", None)
            if role_def is None or not getattr(role_def, "document_store", False):
                return
            from acc.docstore import (  # noqa: PLC0415
                DocumentStore,
                RetrievalBoundary,
                set_active_document_store,
            )
            # OKF P3 — opt-in governance retrieval boundary from the role.  Off
            # by default (boundary=None ⇒ unfiltered, as before).
            boundary = None
            if getattr(role_def, "memory_domain_scoping", False):
                receptors = frozenset(getattr(role_def, "domain_receptors", []) or [])
                clearance = str(getattr(role_def, "memory_sensitivity_clearance", "") or "").strip()
                boundary = RetrievalBoundary(
                    domains=receptors or None,
                    max_sensitivity=clearance or None,
                )
            store = DocumentStore(
                vector=self.backends.vector,
                embed_fn=self.backends.llm.embed,
                collective_id=self.config.agent.collective_id,
                boundary=boundary,
            )
            set_active_document_store(store)
            logger.info(
                "docstore: registered for role=%s collective=%s",
                self.config.agent.role,
                self.config.agent.collective_id,
            )
        except Exception as exc:  # noqa: BLE001 — never abort boot
            logger.warning("docstore: registration failed: %s", exc)

    async def _maybe_index_knowledge_packs(self) -> None:
        """OKF P5 — index installed OKF knowledge-pack bundles into the
        collective document store, for a role that opts in
        (``index_knowledge_packs: true``).  Requires ``document_store`` (the
        store to index into); idempotent per (pack, collective).  Best-effort:
        a failure logs but never aborts boot (the OODA/heartbeat invariant)."""
        try:
            role_def = getattr(self.config, "role_definition", None)
            if role_def is None or not getattr(role_def, "index_knowledge_packs", False):
                return
            from acc.docstore import active_document_store  # noqa: PLC0415
            from acc.pkg.knowledge import index_installed_bundles  # noqa: PLC0415
            try:
                store = active_document_store()
            except RuntimeError:
                logger.info("okf knowledge: index_knowledge_packs set but no "
                            "document store (role needs document_store: true)")
                return
            result = await index_installed_bundles(
                store, collective_id=self.config.agent.collective_id)
            if result.get("indexed_bundles"):
                logger.info("okf knowledge: indexed %d bundle(s) → %d doc(s)",
                            result["indexed_bundles"], result["documents"])
        except Exception as exc:  # noqa: BLE001 — never abort boot
            logger.warning("okf knowledge: indexing failed: %s", exc)

    async def _maybe_start_reward_harness(self) -> None:
        """Construct + subscribe the policy-layer reward harness when
        ``ACC_POLICY_LAYER_ENABLED`` is set.

        Proposal 20260530-acc-self-improvement-policy-gradient
        Phase 1.  Phase 1 is observation-only — the harness logs
        rewards and maintains per-kind EWMA values but does NOT
        update any policy θ.  SIP-P2 will read the EWMAs and run
        bandit updates under the six rails.

        Best-effort: import + subscribe failures are logged but
        don't abort the agent boot.  Heartbeats keep flowing
        regardless (the OODA invariant from AoA-P1 still holds).
        """
        try:
            from acc.policy_layer import RewardHarness, is_enabled  # noqa: PLC0415
        except Exception:
            logger.debug("policy_layer: import failed", exc_info=True)
            return
        if not is_enabled():
            return
        # Proposal 20260530-role-proposal-assistant-agent-of-agents Phase 6 — thread
        # the role-supplied policy config into the harness so SIP-P2's
        # bandit honours per-role pin / cadence / drift cap.  The
        # `policy_enabled=False` default preserves SIP-P1 observation-
        # only behaviour: rewards still log, but the harness pins
        # every knob so nothing moves.  Roles that opt in (set
        # `policy_enabled=True` in role.yaml) get bandit updates on
        # the knobs they DON'T list in `policy_pinned`.
        role_def = self._active_role
        if role_def is not None and getattr(role_def, "policy_enabled", False):
            pinned = frozenset(getattr(role_def, "policy_pinned", []) or [])
            update_every = int(
                getattr(role_def, "policy_update_every_n_tasks", 100) or 100
            )
            drift_cap = float(
                getattr(role_def, "policy_drift_cap", 0.8) or 0.8
            )
            # SIP-P3 — contextual seam.  Default False keeps SIP-P2
            # behaviour; flip to True per role.yaml when ready.
            contextual = bool(getattr(role_def, "policy_contextual", False))
        else:
            # Not opted in → pin everything so the harness observes
            # without ever calling _update_theta.
            pinned = None  # RewardHarness defaults to "pin all"
            update_every = 100
            drift_cap = 0.8
            contextual = False
        try:
            self._reward_harness = RewardHarness(
                self.backends.signaling,
                self.config.agent.collective_id,
                role=self.config.agent.role,
                pinned=pinned,
                update_every=update_every,
                drift_cap=drift_cap,
                contextual=contextual,
            )
            await self._reward_harness.subscribe_all()
            logger.info(
                "policy_layer: reward harness online (role=%s, "
                "policy_enabled=%s, update_every=%d, drift_cap=%.2f)",
                self.config.agent.role,
                getattr(role_def, "policy_enabled", False) if role_def else False,
                update_every, drift_cap,
            )
        except Exception:
            logger.exception(
                "policy_layer: failed to start reward harness"
            )

    async def _mission_summaries(self, limit: int = 10) -> list[dict]:
        """The newest missions, compact, for the heartbeat (058 Phase 1)."""
        if self._oversight_queue is None:
            return []
        try:
            from acc.mission import MissionStore  # noqa: PLC0415
            missions = await MissionStore.for_queue(self._oversight_queue).all()
        except Exception:  # noqa: BLE001
            logger.debug("mission: summaries failed", exc_info=True)
            return []
        return [{
            "mission_id": m.mission_id, "status": m.live_status(),
            "used_calls": m.used_calls, "max_calls": m.max_calls,
            "roles_used": list(m.roles_used), "approver": m.approver,
            "principal": m.principal, "workspace": m.workspace,
            "created_ms": m.created_ms, "expires_ms": m.expires_ms,
            "threads": list(m.threads)[:4],
            "quarantine": list(m.quarantine)[:20],
        } for m in missions[:limit]]

    async def _external_work_summaries(self, limit: int = 50) -> list[dict]:
        """The newest external work items, compact, for the heartbeat (CS-03)."""
        if self._oversight_queue is None:
            return []
        try:
            from acc.external_work import ExternalWorkStore  # noqa: PLC0415
            items = await ExternalWorkStore.for_queue(self._oversight_queue).all(limit)
        except Exception:  # noqa: BLE001
            logger.debug("external_work: summaries failed", exc_info=True)
            return []
        return [it.summary() for it in items]

    async def _handle_mission_control(self, payload: dict) -> None:
        """Close, revoke, purge or restore a mission (058 Phase 1).

        Every agent hears the signal.  Ending a mission is idempotent; purge
        and restore act only where the mission's workspace is mounted, and a
        mission that is still active is never purged."""
        from acc import mission as M  # noqa: PLC0415

        action = str(payload.get("action", "") or "").lower()
        mid = str(payload.get("mission_id", "") or "")
        by = str(payload.get("by", "") or "tui:operator")
        if not mid or self._oversight_queue is None:
            return
        store = M.MissionStore.for_queue(self._oversight_queue)
        try:
            if action in ("close", "revoke"):
                await store.end(mid, by=by, status=(
                    M.STATUS_CLOSED if action == "close" else M.STATUS_REVOKED))
                return
            if action not in ("purge", "restore"):
                logger.warning("mission: unknown action %r", action)
                return
            m = await store.get(mid)
            if m is None or m.active or not m.workspace or not Path(m.workspace).is_dir():
                return
            if action == "purge":
                if M.purge(m):
                    m.quarantine = []
                    await store.save(m)
                    logger.warning("mission: %s quarantine purged by %s", mid, by)
            else:
                M.restore(m)
        except Exception:  # noqa: BLE001
            logger.exception("mission: %s %s failed", action, mid)

    async def _queue_assistant_proposal(self, p, collective_id: str) -> str:
        """Queue one proposal outside the task path: an oversight row, the
        cached payload the approval dispatcher loads, and the pending
        announcement -- the same three writes the task path's queued branch
        makes in :meth:`_handle_assistant_proposals`.  Used by the curator
        loop.  Returns the oversight id ("" when there is no queue)."""
        queue = self._oversight_queue
        redis = self._redis
        if queue is None:
            return ""
        oversight_id = await queue.submit(
            task_id=p.proposal_id,
            risk_level=p.risk_level or "HIGH",
            summary=p.summary,
            role_id=self.config.agent.role,
            required_approvals=int((p.params or {}).get("required_approvals") or 1),
            deadline=False,
        )
        if redis is not None and oversight_id:
            try:
                cache_proposal_payload(redis, collective_id, oversight_id, p)
            except Exception:
                logger.exception(
                    "assistant_proposal: redis cache failed for %s", oversight_id,
                )
        from acc.assistant_proposal import record_publish_proposed  # noqa: PLC0415
        record_publish_proposed(p, oversight_id, redis)
        try:
            from acc.assistant_proposal import publish_proposal_pending  # noqa: PLC0415
            await publish_proposal_pending(self.backends.signaling, p)
        except Exception:
            logger.exception("assistant_proposal: pending announcement failed")
        return oversight_id

    async def _handle_assistant_proposals(
        self,
        result,
        task_payload: dict,
        collective_id: str,
    ) -> None:
        """Dispatch + queue the Assistant's proposals from one task.

        Proposal `20260530-role-proposal-assistant-agent-of-agents` Phase 2b.
        Cognitive core has classified by mode; here we:

        - EXECUTE list → publish the underlying mutation via
          ``dispatch_approved_proposal``.
        - QUEUE list → submit each proposal to the oversight queue,
          cache the full proposal payload in Redis under the returned
          oversight_id (so the approval handler can find it), and
          publish on ``subject_assistant_proposal`` so the Compliance
          screen consumer can render the pending row.
        - PLAN list — nothing to do here; cognitive_core already
          prepended the summaries to ``result.reasoning``.

        Failures per-proposal log + continue.  Lists are empty for
        non-Assistant roles + Phase-1-style outputs, so the cost is
        a single isinstance branch on the hot path.
        """
        executed = getattr(result, "assistant_proposals_executed", None) or []
        queued = getattr(result, "assistant_proposals_queued", None) or []
        declined = getattr(result, "assistant_proposals_declined", None)
        declined = declined if isinstance(declined, list) else []
        if not executed and not queued and not declined:
            return
        # Lazy import: keeps the module fully importable on hosts
        # where ``acc.assistant_proposal`` hasn't been brought in yet.
        try:
            from acc.assistant_proposal import (  # noqa: PLC0415
                dispatch_approved_proposal,
                publish_proposal_pending,
            )
        except Exception:
            logger.exception(
                "assistant_proposal: import failed — skipping dispatch",
            )
            return

        # ---- A compat task's hand-off stays the key principal's ----
        # Set on the proposal before anything holds it: a plan card, the
        # approval cache and a parked hand-off all store ``to_payload()``, and
        # the turn that later dispatches it has no requester to read (an
        # approved plan re-enters here with the task id only).  A route that
        # already carries one keeps it.
        carry = _handover_carry(task_payload)
        if carry:
            for p in [*executed, *queued]:
                if getattr(p, "kind", "") == "route" and not (p.params or {}).get("carry"):
                    p.params = {**(p.params or {}), "carry": carry}

        # ---- 059: under ASK_ONCE the staffing proposals become ONE plan ----
        # card the operator confirms once (vault 059, `20261018-plan-card`).
        executed, queued = await Agent._hold_staffing_in_plan(
            self, result, task_payload, collective_id, list(executed), list(queued),
        )

        # ---- PHASE 8: an auto-execute this identity may not publish ----
        # AUTO has no approval to leave for the arbiter, so a proposal this
        # agent cannot publish is QUEUED rather than dropped: the mutation
        # stays possible, a human is asked for it, and whoever claims the
        # approval will be an identity that may publish it.  Degrading to
        # "ask" beats degrading to "silently didn't happen".
        from acc.operating_modes import MODE_EVAL as _MODE_EVAL  # noqa: PLC0415
        from acc.operating_modes import normalise as _norm  # noqa: PLC0415
        eval_mode = _norm(task_payload.get("operating_mode") or getattr(
            getattr(self, "_active_role", None), "default_operating_mode", "AUTO")) == _MODE_EVAL
        if eval_mode:
            # ---- EVAL: nobody is asked.  A declined proposal is recorded
            # and dropped; a hand-off that cannot go out fails the task at
            # once instead of waiting for a person or a role that is not
            # coming (`20261111-compat-eval-mode`).
            for p in declined:
                await self._record_eval_declined(p, task_payload)
            executed = await self._eval_routes_that_can_go(executed, declined, task_payload)

        _deferred = [p for p in executed if not self._may_dispatch_proposal(getattr(p, "kind", ""))]
        if _deferred and eval_mode:
            _defer_ids = {getattr(p, "proposal_id", "") for p in _deferred}
            executed = [p for p in executed if getattr(p, "proposal_id", "") not in _defer_ids]
            for p in _deferred:
                await self._eval_route_failed(
                    p, task_payload, "proposal_dispatch_failed",
                    "this agent's identity may not publish the hand-off",
                )
        elif _deferred:
            _defer_ids = {getattr(p, "proposal_id", "") for p in _deferred}
            executed = [p for p in executed if getattr(p, "proposal_id", "") not in _defer_ids]
            queued = [*queued, *_deferred]
            logger.info(
                "assistant_proposal: %d auto-execute proposal(s) queued instead "
                "— identity %s may not publish their dispatch subject: %s",
                len(_deferred), self._nkey_identity(),
                ", ".join(sorted({str(getattr(p, "kind", "?")) for p in _deferred})),
            )

        # ---- Phase 3 (20261003-assistant-orchestrated-infusion): a route to a
        # role this same reply spawns waits until the role is held, instead of
        # going to a role no agent holds yet.  It keeps its execute-or-queue
        # classification and is released through it.
        parked = []
        if any(getattr(p, "kind", "") == "spawn" for p in [*executed, *queued]):
            from acc.handover import pair_spawn_and_route  # noqa: PLC0415
            from acc.operating_modes import normalise as _norm_mode  # noqa: PLC0415
            executed, queued, parked = pair_spawn_and_route(
                executed, queued,
                operating_mode=_norm_mode(task_payload.get("operating_mode") or getattr(
                    getattr(self, "_active_role", None), "default_operating_mode", "AUTO")),
                task_id=str(task_payload.get("task_id") or ""),
                deadline_s=float(os.environ.get("ACC_HANDOVER_DEADLINE_S", "") or 120),
                queued_deadline_s=float(os.environ.get("ACC_HANDOVER_QUEUED_DEADLINE_S", "") or 1800),
            )
        for h in parked:
            self._handover_store_for(collective_id).put(h)
            logger.info(
                "handover: parked route %s to %r until the role is held (deadline %.0fs)",
                h.key, h.role, h.deadline - h.parked_at,
            )
            await self._publish_handover_outcome("handover_parked", h)

        # ---- EXECUTE branch (AUTO / ACCEPT_EDITS auto-execute set) ----
        dispatched: list[str] = []
        for p in executed:
            ok = False
            if eval_mode:
                # The review turn must still be an EVAL turn, and both it and
                # the specialist's turn belong to the eval run's requester.
                p.params = {**(p.params or {}), "operating_mode": _MODE_EVAL,
                            "carry": _eval_carry(task_payload)}
            try:
                ok = await dispatch_approved_proposal(
                    self.backends.signaling, p, self._redis,
                )
                logger.info(
                    "assistant_proposal: auto-executed kind=%s id=%s ok=%s",
                    p.kind, p.proposal_id, ok,
                )
            except Exception:
                logger.exception(
                    "assistant_proposal: execute dispatch failed for %s",
                    getattr(p, "proposal_id", "?"),
                )
            # 1.3 -- tracked, not asked: the row the operator reads in
            # Compliance history + the durable tracelog record.
            await self._record_auto_approved(p, task_payload, ok)
            if ok:
                dispatched.append(str(getattr(p, "kind", "")))
            elif eval_mode:
                await self._eval_route_failed(
                    p, task_payload, "proposal_dispatch_failed", "the hand-off could not be published",
                )
        # What really went out: TASK_COMPLETE reports it (``proposals_executed``),
        # so a caller can tell a reply that is the answer from one that
        # started a delegation.
        result.assistant_proposals_dispatched = dispatched

        # ---- QUEUE branch (ASK_PERMISSIONS + ACCEPT_EDITS-for-structural) ----
        if queued:
            queue = self._oversight_queue
            # ``self._redis`` — NOT ``self.backends.working_memory``.  The
            # backends bundle exposes only llm/metrics/signaling/vector; there
            # is no working_memory attribute and nothing ever assigned one, so
            # the old ``getattr(..., None)`` silently yielded None on every
            # call.  The proposal cache below was therefore never written, and
            # approving a queued INFUSE in the Compliance pane did NOTHING —
            # no error, no install.  Dev mode hid it (INFUSE auto-executes and
            # never reaches this branch); it only bit in prod, where the
            # oversight gate is the whole point.
            redis = self._redis
            for p in queued:
                try:
                    oversight_id = ""
                    if queue is not None:
                        oversight_id = await queue.submit(
                            task_id=p.proposal_id,
                            risk_level=p.risk_level or "MEDIUM",
                            summary=p.summary,
                            role_id="assistant",
                            required_approvals=int((p.params or {}).get("required_approvals") or 1),
                            deadline=False,
                            question=(p.params or {}).get("question") or None,
                        )
                    # Cache the proposal under the oversight_id so the
                    # approval handler can dispatch the right mutation
                    # when the operator approves.  Best-effort: no Redis
                    # → in-memory only (handler fails closed).
                    if redis is not None and oversight_id:
                        try:
                            cache_proposal_payload(redis, collective_id, oversight_id, p)
                        except Exception:
                            logger.exception(
                                "assistant_proposal: redis cache failed for %s",
                                oversight_id,
                            )
                    from acc.assistant_proposal import record_publish_proposed  # noqa: PLC0415
                    record_publish_proposed(p, oversight_id, redis)
                    # Announce on the bus so the Compliance screen
                    # snapshot consumer picks up the pending row.
                    await publish_proposal_pending(
                        self.backends.signaling, p,
                    )
                    logger.info(
                        "assistant_proposal: queued kind=%s id=%s "
                        "oversight_id=%s",
                        p.kind, p.proposal_id, oversight_id,
                    )
                except Exception:
                    logger.exception(
                        "assistant_proposal: queue submit failed for %s",
                        getattr(p, "proposal_id", "?"),
                    )

    # ------------------------------------------------------------------
    # Phase 3 -- spawn, then hand over
    # ------------------------------------------------------------------

    def _handover_store_for(self, collective_id: str):
        store = getattr(self, "_handover_store", None)
        if store is None:
            from acc.handover import HandoverStore  # noqa: PLC0415
            store = HandoverStore(collective_id=collective_id, redis=getattr(self, "_redis", None))
            self._handover_store = store
        return store

    async def _publish_handover_outcome(self, trigger: str, h, **extra) -> None:
        from acc.signals import subject_assistant_proposal  # noqa: PLC0415
        try:
            await self.backends.signaling.publish(
                subject_assistant_proposal(self.config.agent.collective_id),
                {
                    "signal_type": "ASSISTANT_PROPOSAL_OUTCOME",
                    "trigger": trigger,
                    "task_id": h.task_id,
                    "proposal_id": h.key,
                    "role": h.role,
                    "ts": time.time(),
                    **extra,
                },
            )
        except Exception:  # noqa: BLE001 -- a notice must not break the flow
            logger.debug("handover: outcome publish failed", exc_info=True)

    async def _apply_handover_decision(self, d) -> None:
        """Carry out one decision from :mod:`acc.handover`."""
        from acc.assistant_proposal import (  # noqa: PLC0415
            DISPATCH_EXECUTE,
            DISPATCH_QUEUE,
            PROPOSAL_LIFECYCLE_SCALE,
            AssistantProposal,
            decide_dispatch,
            dispatch_approved_proposal,
        )
        from acc.handover import DROP, RELEASE, SCALE  # noqa: PLC0415

        cid = self.config.agent.collective_id
        store = self._handover_store_for(cid)
        h = d.handover
        if h.key not in {x.key for x in store.all()}:
            return  # already released / dropped by an earlier event

        if d.action == RELEASE:
            store.remove(h.key)
            route = AssistantProposal.from_payload(h.route)
            if h.dispatch == "execute" and self._may_dispatch_proposal(route.kind):
                ok = await dispatch_approved_proposal(self.backends.signaling, route, self._redis)
                await self._record_auto_approved(route, {"task_id": h.task_id}, ok)
            else:
                await self._queue_assistant_proposal(route, cid)
            logger.info("handover: released route %s to %r (%s)", h.key, h.role, h.dispatch)
            await self._publish_handover_outcome("handover_released", h, dispatch=h.dispatch)
        elif d.action == DROP:
            store.remove(h.key)
            logger.warning("handover: dropped route %s to %r: %s", h.key, h.role, d.reason)
            await self._publish_handover_outcome("handover_dropped", h, reason=d.reason)
        elif d.action == SCALE:
            h.scale_requested = True
            store.put(h)
            scale = AssistantProposal(
                kind=PROPOSAL_LIFECYCLE_SCALE,
                params={"action": "scale", "role": h.role},
                summary=f"Scale {h.role} (start one pool worker)",
                rationale=f"spawn of {h.role} found no dormant worker; a hand-off is waiting",
                collective_id=cid, agent_id=self.agent_id, task_id=h.task_id,
            )
            decision = decide_dispatch(h.operating_mode, scale.kind)
            if decision == DISPATCH_EXECUTE and self._may_dispatch_proposal(scale.kind):
                ok = await dispatch_approved_proposal(self.backends.signaling, scale, self._redis)
                await self._record_auto_approved(scale, {"task_id": h.task_id}, ok)
            elif decision in (DISPATCH_EXECUTE, DISPATCH_QUEUE):
                await self._queue_assistant_proposal(scale, cid)
            logger.info("handover: asked for one more worker for %r (%s)", h.role, decision)
            await self._publish_handover_outcome("handover_waiting", h, scale=decision)

    async def _handover_loop(self) -> None:
        """Assistant only: release, drop or wait on parked hand-offs."""
        if self.config.agent.role != "assistant":
            return
        from acc.handover import expired, on_heartbeat, on_outcome  # noqa: PLC0415
        from acc.signals import subject_assistant_proposal, subject_heartbeat  # noqa: PLC0415

        cid = self.config.agent.collective_id
        store = self._handover_store_for(cid)
        restored = store.load()
        if restored:
            logger.info("handover: %d parked hand-off(s) restored", restored)

        async def _decode(msg: object) -> dict:
            try:
                data = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, TypeError):
                return {}
            return data if isinstance(data, dict) else {}

        async def _on_heartbeat(msg: object) -> None:
            if store.all():
                for d in on_heartbeat(await _decode(msg), store.all()):
                    await self._apply_handover_decision(d)

        async def _on_outcome(msg: object) -> None:
            if store.all():
                for d in on_outcome(await _decode(msg), store.all()):
                    await self._apply_handover_decision(d)

        try:
            await self.backends.signaling.subscribe(subject_heartbeat(cid), _on_heartbeat)
            await self.backends.signaling.subscribe(subject_assistant_proposal(cid), _on_outcome)
        except Exception as exc:  # noqa: BLE001
            logger.error("handover: subscription error: %s", exc)
            return
        while not self._stop_event.is_set():
            for d in expired(store.all(), time.time()):
                await self._apply_handover_decision(d)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------
    # Phase 4 -- the review turn
    # ------------------------------------------------------------------

    def _review_max_rounds(self) -> int:
        try:
            return max(0, int(os.environ.get("ACC_REVIEW_MAX_ROUNDS", "") or 2))
        except ValueError:
            return 2

    def _review_task_for(self, complete: dict) -> dict | None:
        """The assistant task that reviews one specialist completion, or None
        when the completion is not a hand-off this assistant sent."""
        from acc.review import review_content  # noqa: PLC0415
        from acc.signals import SIG_TASK_ASSIGN  # noqa: PLC0415

        block = complete.get("handover_block")
        if not isinstance(block, dict) or not block.get("id"):
            return None
        if str(block.get("origin_agent") or "") != self.agent_id:
            return None
        if str(complete.get("agent_id") or "") == self.agent_id:
            return None  # never review our own completion
        content = review_content(
            block,
            specialist_agent=str(complete.get("agent_id") or ""),
            result=str(complete.get("output") or ""),
            notes=[str(n) for n in (complete.get("notes_for_assistant") or [])],
            max_rounds=self._review_max_rounds(),
        )
        if complete.get("blocked"):
            content += (
                "\n\nNote: the specialist's turn was blocked "
                f"({complete.get('block_reason') or 'no reason given'})."
            )
        payload = {
            "signal_type": SIG_TASK_ASSIGN,
            "task_id": str(block.get("task_id") or block["id"]),
            "collective_id": self.config.agent.collective_id,
            "target_role": self.config.agent.role,
            "target_agent_id": self.agent_id,
            "from_agent": str(complete.get("agent_id") or ""),
            "task_type": "review",
            "content": content,
            "review": {**block, "specialist_agent": str(complete.get("agent_id") or "")},
            "ts": time.time(),
        }
        if block.get("operating_mode"):
            payload["operating_mode"] = block["operating_mode"]
        if isinstance(block.get("carry"), dict):
            # A carried hand-off (an evaluation run, a compat task): the
            # review turn is attributed like the task it reviews.
            for key, value in block["carry"].items():
                payload.setdefault(key, value)
        return payload

    async def _act_on_review(self, result, data: dict) -> None:
        """Carry out the verdict of a review turn (``acc.review``)."""
        from acc.assistant_proposal import (  # noqa: PLC0415
            DISPATCH_EXECUTE,
            DISPATCH_QUEUE,
            PROPOSAL_ROUTE,
            AssistantProposal,
            decide_dispatch,
            dispatch_approved_proposal,
        )
        from acc.operating_modes import normalise as _norm_mode  # noqa: PLC0415
        from acc.review import (  # noqa: PLC0415
            NEXT_DONE,
            NEXT_REFINE,
            next_step,
            parse_verdict,
        )

        from acc.operating_modes import MODE_EVAL  # noqa: PLC0415

        review = data.get("review") or {}
        cid = self.config.agent.collective_id
        rnd = int(review.get("round") or 0)
        mode = _norm_mode(review.get("operating_mode") or data.get("operating_mode") or getattr(
            getattr(self, "_active_role", None), "default_operating_mode", "AUTO"))
        eval_mode = mode == MODE_EVAL
        verdict = parse_verdict(getattr(result, "output", "") or "")
        step = next_step(verdict, rnd, self._review_max_rounds())
        note = {
            "signal_type": "ASSISTANT_PROPOSAL_OUTCOME",
            "task_id": str(data.get("task_id") or ""),
            "proposal_id": str(review.get("id") or ""),
            "role": str(review.get("role") or ""),
            "round": rnd,
            "ts": time.time(),
        }

        async def _announce(trigger: str, **extra) -> None:
            from acc.signals import subject_assistant_proposal  # noqa: PLC0415
            try:
                await self.backends.signaling.publish(
                    subject_assistant_proposal(cid), {**note, "trigger": trigger, **extra},
                )
            except Exception:  # noqa: BLE001
                logger.debug("review: outcome publish failed", exc_info=True)

        if step == NEXT_DONE:
            logger.info("review: accepted %s from %s (round %d)", note["proposal_id"], note["role"], rnd)
            await _announce("review_accepted")
            return

        if step == NEXT_REFINE:
            route = AssistantProposal(
                kind=PROPOSAL_ROUTE,
                params={"target_role": note["role"], "review_round": rnd + 1,
                        "critique": verdict.text, "operating_mode": mode,
                        **({"carry": review["carry"]} if isinstance(review.get("carry"), dict) else {})},
                summary=f"Refine with {note['role']} (round {rnd + 1})",
                rationale=str(review.get("brief") or ""),
                goal_text=str(review.get("goal") or ""),
                collective_id=cid, agent_id=self.agent_id, task_id=note["task_id"],
            )
            decision = decide_dispatch(mode, route.kind)
            if decision == DISPATCH_EXECUTE and self._may_dispatch_proposal(route.kind):
                ok = await dispatch_approved_proposal(self.backends.signaling, route, self._redis)
                await self._record_auto_approved(route, data, ok)
                if eval_mode and not ok:
                    await self._eval_route_failed(
                        route, data, "proposal_dispatch_failed", "the refinement could not be published")
            elif eval_mode:
                # Nobody to ask: a refinement that cannot go out ends the task.
                await self._eval_route_failed(
                    route, data, "proposal_dispatch_failed",
                    "this agent's identity may not publish the refinement")
            elif decision in (DISPATCH_EXECUTE, DISPATCH_QUEUE):
                await self._queue_assistant_proposal(route, cid)
            logger.info("review: refine %s with %s, round %d (%s)", note["proposal_id"], note["role"], rnd + 1, decision)
            await _announce("review_refine", critique=verdict.text[:500], next_round=rnd + 1, dispatch=decision)
            return

        # Escalate: a refine past the limit, or the assistant asked for one.
        if verdict.kind == "refine" and rnd >= self._review_max_rounds():
            why = f"{self._review_max_rounds()} refinements did not settle it" + (
                f"; last critique: {verdict.text}" if verdict.text else "")
        elif verdict.kind == "refine":
            why = "the assistant asked for a refinement without saying what to fix"
        else:
            why = verdict.text or "the assistant asked for a decision"
        # EVAL: there is no one to escalate to.  The outcome below ends the
        # task as refused, with the reason; the console is not asked.
        queue = None if eval_mode else self._oversight_queue
        oversight_id = ""
        if queue is not None:
            try:
                oversight_id = await queue.submit(
                    task_id=f"review-{note['proposal_id']}",
                    risk_level="MEDIUM",
                    summary=f"Review of {note['role']}'s answer escalated: {why}"[:300],
                    role_id=self.config.agent.role,
                    # The decision panel shows these lines (capped at the
                    # heartbeat): what was asked, what was briefed, why it
                    # stopped, and the assistant's own read of the answer.
                    evidence=[
                        f"request: {str(review.get('goal') or '')[:240]}",
                        f"brief to {note['role']}: {str(review.get('brief') or '')[:240]}",
                        f"why escalated: {why[:240]}",
                        f"assistant's review: {(getattr(result, 'output', '') or '')[:240]}",
                    ],
                )
            except Exception:  # noqa: BLE001
                logger.exception("review: escalation submit failed")
        logger.warning("review: escalated %s (%s)", note["proposal_id"], why)
        await _announce("review_escalated", reason=why[:500], oversight_id=oversight_id)

    async def _review_loop(self) -> None:
        """Assistant only: review each hand-off result that comes back to it."""
        if self.config.agent.role != "assistant":
            return
        from acc.signals import subject_task_complete  # noqa: PLC0415

        cid = self.config.agent.collective_id

        async def _on_complete(msg: object) -> None:
            try:
                data = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, TypeError):
                return
            if not isinstance(data, dict):
                return
            task = self._review_task_for(data)
            handler = getattr(self, "_local_task_handler", None)
            if task is None or handler is None:
                return
            logger.info(
                "review: %s answered hand-off %s (round %s) — reviewing",
                data.get("agent_id"), task["review"].get("id"), task["review"].get("round"),
            )
            # Off the subscription callback: a review is a full LLM turn.
            asyncio.create_task(handler(json.dumps(task).encode()))

        try:
            await self.backends.signaling.subscribe(subject_task_complete(cid), _on_complete)
        except Exception as exc:  # noqa: BLE001
            logger.error("review: subscription error: %s", exc)

    async def _hold_staffing_in_plan(
        self, result, task_payload: dict, collective_id: str,
        executed: list, queued: list,
    ) -> tuple[list, list]:
        """Under ASK_ONCE, hold this reply's staffing proposals in a plan card.

        Vault 059.  No mission on the thread: the proposals become one
        ``plan`` proposal (queued; its question is the card) instead of
        executing.  A mission with a plan: proposals it covers execute, the
        rest become ONE amendment card.  A 058 mission without a plan, and
        every mode but ASK_ONCE, keep their behaviour.
        """
        from acc.operating_modes import MODE_ASK_ONCE, normalise  # noqa: PLC0415
        mode = normalise(task_payload.get("operating_mode") or getattr(
            getattr(self, "_active_role", None), "default_operating_mode", "AUTO"))
        queue = getattr(self, "_oversight_queue", None)
        if mode != MODE_ASK_ONCE or queue is None:
            return executed, queued
        from acc import plan_card as PC  # noqa: PLC0415
        staffing = [p for p in executed if getattr(p, "kind", "") in PC.STAFFING_KINDS]
        if not staffing:
            return executed, queued
        from acc.mission import MissionStore, thread_keys  # noqa: PLC0415
        threads = thread_keys(task_payload)
        mission = None
        try:
            mission = await MissionStore.for_queue(queue).for_threads(threads)
        except Exception:  # noqa: BLE001 -- no mission: ask, the safe answer
            logger.debug("plan_card: mission lookup failed", exc_info=True)
        amendment = False
        if mission is not None:
            if not mission.plan:
                return executed, queued  # a 058 mission (first gated call): unchanged
            approved = PC.Plan.from_dict(mission.plan)
            held = [p for p in staffing if PC.covers(approved, p)]
            if not held:
                return executed, queued
            plan = PC.derive(held, goal=approved.goal)
            amendment = True
        else:
            held = staffing
            goal = str(task_payload.get("content") or task_payload.get("task_description") or "")[:300]
            stated = PC.parse_plan(str(getattr(result, "output", "") or ""))
            derived = PC.derive(held, goal=goal)
            plan = PC.merge(stated, derived) if stated is not None else derived
            if not plan.goal:
                plan.goal = goal
        perception = getattr(getattr(self, "_cognitive_core", None), "_perception", None)
        PC.annotate_installed_idle(plan, perception)
        held_ids = {getattr(p, "proposal_id", "") for p in held}
        executed = [p for p in executed if getattr(p, "proposal_id", "") not in held_ids]
        summary = PC.summary_line(plan, amendment=amendment)
        # The same plan already waiting for an answer (a proactive wake-up
        # repeating itself, a re-sent prompt) is not asked twice.
        try:
            waiting = await queue.pending()
        except Exception:  # noqa: BLE001 -- cannot tell: ask
            waiting = []
        if any(str(getattr(i, "summary", "")) == summary for i in waiting or []):
            logger.info("plan_card: an identical card is already waiting (%s) -- not queued again", summary)
            return executed, queued
        from acc.assistant_proposal import AssistantProposal  # noqa: PLC0415
        rank = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
        risk = max((getattr(p, "risk_level", "") or "MEDIUM" for p in held),
                   key=lambda r: rank.get(str(r).upper(), 1))
        from acc.workspace import workspace_root  # noqa: PLC0415
        workspace = str(workspace_root())
        first = held[0]
        card = AssistantProposal(
            kind="plan",
            risk_level=risk,
            summary=summary,
            rationale=plan.goal,
            collective_id=collective_id,
            agent_id=getattr(first, "agent_id", "") or self.agent_id,
            task_id=str(task_payload.get("task_id") or ""),
            operator_id=getattr(first, "operator_id", "default") or "default",
            goal_text=getattr(first, "goal_text", "") or plan.goal,
            params={
                "plan": plan.to_dict(),
                "proposals": [p.to_payload() for p in held],
                "threads": threads,
                "workspace": workspace,
                "mission_id": getattr(mission, "mission_id", "") if amendment else "",
                "amendment": amendment,
                "task": {k: task_payload.get(k) for k in ("task_id", "session_id", "operating_mode")
                         if task_payload.get(k) is not None},
                "question": PC.plan_question(plan, amendment=amendment, workspace=workspace).to_dict(),
            },
        )
        logger.info(
            "plan_card: %s held %d staffing proposal(s) in one card (%s)",
            "amendment" if amendment else "plan", len(held), card.summary,
        )
        return executed, [*queued, card]

    async def _dispatch_plan(self, collective_id: str, card, approver_id: str, answer: str) -> None:
        """An approved plan card: create or extend the mission, record the
        plan, then run the held proposals through the normal execute path
        (the mission now covers them, so the spawn/route handover applies)."""
        from acc import plan_card as PC  # noqa: PLC0415
        from acc.assistant_proposal import AssistantProposal  # noqa: PLC0415
        from acc.mission import MissionStore  # noqa: PLC0415
        if answer == PC.ANSWER_REFUSE:
            return
        params = card.params or {}
        plan = PC.Plan.from_dict(params.get("plan"))
        held = [AssistantProposal.from_payload(p) for p in params.get("proposals") or []]
        task = dict(params.get("task") or {})
        mission_id = ""
        queue = self._oversight_queue
        # Only "allow the plan" creates (or extends) a mission.  A plain
        # approval with no option chosen (the Compliance pane, `acc-cli
        # oversight approve`) runs the steps once, like "just these steps":
        # the narrower reading of a yes, as the 058 mission card does.
        if queue is not None and answer == PC.ANSWER_PLAN:
            store = MissionStore.for_queue(queue)
            if params.get("amendment") and params.get("mission_id"):
                m = await store.get(str(params["mission_id"]))
                if m is not None:
                    m.plan = PC.merge(PC.Plan.from_dict(m.plan), plan).to_dict()
                    await store.save(m)
                    mission_id = m.mission_id
                    PC.record(mission_id, PC.EVENT_AMENDED, plan=plan, by=approver_id)
            else:
                m = await store.create(
                    list(params.get("threads") or []), principal=card.operator_id,
                    approver=approver_id, workspace=str(params.get("workspace") or ""),
                    plan=plan.to_dict(),
                )
                mission_id = m.mission_id
                PC.record(mission_id, PC.EVENT_APPROVED, plan=plan, by=approver_id,
                          threads=m.threads, task_id=card.task_id)
        logger.info(
            "plan_card: %s approved by %s (answer %s) -> mission %s, %d proposal(s)",
            card.proposal_id, approver_id, answer or "-", mission_id or "-", len(held),
        )
        # With a mission the held proposals are covered under ASK_ONCE; with
        # "just these steps" there is none, and AUTO runs them this once.
        task["operating_mode"] = "ASK_ONCE" if mission_id else "AUTO"
        await self._handle_assistant_proposals(
            _HeldProposals(held), task, collective_id,
        )

    async def _maybe_dispatch_assistant_proposal(
        self,
        collective_id: str,
        oversight_id: str,
        approver_id: str = "",
        approver_tier: str = "",
        approvals: list[dict] | None = None,
        answer: str = "",
    ) -> None:
        """When ``oversight_id`` matches a cached Assistant proposal,
        publish the underlying mutation.

        Proposal `20260530-role-proposal-assistant-agent-of-agents` Phase 2b.  Looks
        the proposal up at ``acc:{cid}:assistant_proposal:{oversight_id}``
        in Redis; no-op when the key is absent (the oversight item came
        from a regular capability invocation, not a proposal).  After
        a successful dispatch the cache entry is deleted so a replayed
        decision can't double-apply.
        """
        redis = self._redis
        if redis is None or not oversight_id:
            return
        key = f"acc:{collective_id}:assistant_proposal:{oversight_id}"
        meta_key = (
            f"acc:{collective_id}:assistant_proposal_meta:{oversight_id}"
        )
        try:
            raw = redis.get(key)
        except Exception:
            logger.exception(
                "assistant_proposal: redis lookup failed for %s",
                oversight_id,
            )
            return
        if raw:
            # ---- PHASE 8: AUTHORITY BEFORE THE CLAIM -----------------
            # The claim makes this agent responsible for dispatching, so an
            # agent that may not publish the mutation must not take it --
            # claiming and then failing would consume the approval and drop
            # the mutation, which is worse than the server refusal it
            # replaces.  Leaving it unclaimed hands it to an identity that
            # may: every agent receives the same OVERSIGHT_DECISION and the
            # arbiter, which may publish every dispatch subject, is among
            # them.
            _kind = ""
            try:
                _meta = redis.get(meta_key)
                if _meta:
                    if isinstance(_meta, (bytes, bytearray)):
                        _meta = _meta.decode("utf-8", errors="replace")
                    _kind = str((json.loads(_meta) or {}).get("kind", "") or "")
            except Exception:  # noqa: BLE001
                logger.debug("assistant_proposal: meta read failed", exc_info=True)
            if not _kind:
                try:
                    _payload = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
                    _kind = str((json.loads(_payload) or {}).get("kind", "") or "")
                except Exception:  # noqa: BLE001
                    _kind = ""
            if _kind and not self._may_dispatch_proposal(_kind):
                logger.info(
                    "assistant_proposal: %s is a %r proposal this identity (%s) "
                    "may not publish — leaving it unclaimed for the arbiter",
                    oversight_id, _kind, self._nkey_identity(),
                )
                return

            # ---- EXACTLY-ONCE CLAIM ----------------------------------
            # OVERSIGHT_DECISION is ENDOCRINE: it reaches every agent in
            # the collective, and every agent holds an oversight queue
            # (Phase 4.5 — the CRITICAL-capability gate fires on whatever
            # agent the LLM runs on, not the arbiter).  So all of them
            # arrive here for the same approval.  Without a claim each
            # one dispatches: N bus publishes for spawn/role_update/route,
            # and for infuse N independent fetch+cosign+install runs of
            # the same pack (measured: 6 agents, 6 downloads, 6 cosign
            # invocations, one winner and five idempotent no-ops).
            #
            # DEL is atomic and returns the number of keys it actually
            # removed, so exactly one caller gets a non-zero result — the
            # standard claim idiom, and it needs no new state because the
            # code already deleted these keys post-dispatch for the same
            # reason (replay protection).  Doing it BEFORE dispatch turns
            # that intent into a guarantee instead of a TOCTOU race.
            #
            # Both keys go in one DEL on purpose: a loser must not fall
            # into the payload-missing branch below, which would other-
            # wise fire a bogus "expired — NOT dispatched" alarm and
            # notify dispatch-failure.  With meta gone too, a loser is a
            # silent no-op, which is what it is.
            try:
                claimed = redis.delete(key, meta_key)
            except Exception:
                logger.exception(
                    "assistant_proposal: claim failed for %s",
                    oversight_id,
                )
                return
            if not claimed:
                logger.debug(
                    "assistant_proposal: %s claimed by a peer — skipping dispatch",
                    oversight_id,
                )
                return
        if not raw:
            # Payload absent.  Tell a never-a-proposal oversight item (the
            # common case → silent no-op) apart from a proposal whose payload
            # is gone (expired / lost before approval).  The latter is a
            # stale-approval that would otherwise die SILENTLY — surface it so
            # the operator learns the click did nothing and can re-request.
            meta_raw = None
            try:
                meta_raw = redis.get(meta_key)
            except Exception:
                logger.debug(
                    "assistant_proposal: meta lookup failed for %s",
                    oversight_id, exc_info=True,
                )
            if meta_raw:
                kind = "?"
                try:
                    if isinstance(meta_raw, (bytes, bytearray)):
                        meta_raw = meta_raw.decode("utf-8", errors="replace")
                    kind = (json.loads(meta_raw) or {}).get("kind", "?")
                except Exception:
                    pass
                logger.warning(
                    "assistant_proposal: approved oversight_id=%s was a %r "
                    "proposal but its payload is missing/expired — NOT "
                    "dispatched; the operator must re-request it",
                    oversight_id, kind,
                )
                await self._notify_proposal_dispatch_failed(
                    collective_id, oversight_id, kind,
                    reason="proposal payload missing or expired before approval",
                )
                try:
                    redis.delete(meta_key)
                except Exception:
                    logger.debug(
                        "assistant_proposal: meta delete failed for %s",
                        oversight_id, exc_info=True,
                    )
            return  # not a proposal-backed oversight item (or payload gone)
        try:
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="replace")
            payload = json.loads(raw)
            from acc.assistant_proposal import (  # noqa: PLC0415
                AssistantProposal,
                dispatch_approved_proposal,
            )
            proposal = AssistantProposal.from_payload(payload)
            # WHO approved, not just that someone did.  The queue already had
            # this and dropped it here; a publication whose approver cannot be
            # named is a control that cannot be audited
            # (20260823-attributed-memory task [20]).
            if approver_id:
                proposal.operator_id = approver_id
        except Exception:
            logger.exception(
                "assistant_proposal: cached payload malformed for %s",
                oversight_id,
            )
            return
        if proposal.kind == "plan":
            # 059: the plan creates (or extends) the mission and dispatches
            # exactly what it holds, through the normal execute path.
            await self._dispatch_plan(collective_id, proposal, approver_id, answer)
            return
        try:
            ok = await dispatch_approved_proposal(
                self.backends.signaling, proposal, self._redis,
                approver_tier=approver_tier, approvals=approvals,
                oversight_id=oversight_id,
            )
            logger.info(
                "assistant_proposal: approved + dispatched kind=%s "
                "oversight_id=%s ok=%s",
                proposal.kind, oversight_id, ok,
            )
        except Exception:
            logger.exception(
                "assistant_proposal: dispatch on approve failed for %s",
                oversight_id,
            )
            return
        # No cache cleanup here: the claim above already removed both
        # keys, which is also what makes a replayed decision a no-op.
        # Re-adding a delete would be harmless but misleading — the
        # payload is consumed at claim time, not at dispatch time.

    async def _record_auto_approved(self, p, task_payload: dict, ok: bool) -> None:
        """Record a proposal the operating mode executed without asking.

        `20260902-assistant-autonomy-prompt-pane-approvals` 1.3.  Two
        records, both best-effort: an ``AUTO_APPROVED`` row on the oversight
        queue (``approver_id = policy:<mode>``) so the Compliance history and
        the arbiter's heartbeat projection show it, and a ``KIND_OVERSIGHT``
        tracelog record so it survives the queue's TTL.  No OVERSIGHT_DECISION
        is published: that signal drives ``_handle_decision`` on every agent
        and would dispatch the proposal a second time.
        """
        from acc.operating_modes import MODE_EVAL, normalise  # noqa: PLC0415

        mode = normalise(str(task_payload.get("operating_mode") or "AUTO"))
        # An evaluation run's approvals name the caller whose run it was.
        approver = _eval_approver(task_payload) if mode == MODE_EVAL else ""
        outcome = "dispatched" if ok else "dispatch_failed"
        oversight_id = ""
        queue = getattr(self, "_oversight_queue", None)
        if queue is not None:
            try:
                oversight_id = await queue.record_auto_approved(
                    task_id=p.proposal_id,
                    risk_level=p.risk_level or "MEDIUM",
                    summary=p.summary,
                    role_id="assistant",
                    policy=mode,
                    outcome=outcome,
                    **({"approver": approver} if approver else {}),
                )
            except Exception:
                logger.exception(
                    "assistant_proposal: AUTO_APPROVED record failed for %s",
                    getattr(p, "proposal_id", "?"),
                )
        task_id = str(task_payload.get("task_id", "") or "")
        if not task_id:
            # No exchange to correlate with (a stub / a synthetic payload):
            # the queue row above is the record; don't write an "unknown"
            # session file.
            return
        try:
            from acc import tracelog  # noqa: PLC0415

            session_id = str(task_payload.get("session_id", "") or "") or task_id
            tracelog.log_oversight(
                session_id, task_id=task_id, oversight_id=oversight_id,
                status="AUTO_APPROVED", approver_id=approver or f"policy:{mode}",
                kind=p.kind, summary=p.summary, outcome=outcome,
                proposal_id=p.proposal_id,
            )
        except Exception:  # noqa: BLE001 -- tracing never perturbs the loop
            logger.debug("assistant_proposal: tracelog oversight record failed",
                         exc_info=True)

    # ------------------------------------------------------------------
    # EVAL -- declined, dropped, failed (`20261111-compat-eval-mode`)
    # ------------------------------------------------------------------

    async def _publish_eval_outcome(self, trigger: str, p, task_payload: dict, **extra) -> None:
        from acc.signals import subject_assistant_proposal  # noqa: PLC0415
        params = getattr(p, "params", None) or {}
        try:
            await self.backends.signaling.publish(
                subject_assistant_proposal(self.config.agent.collective_id),
                {
                    "signal_type": "ASSISTANT_PROPOSAL_OUTCOME",
                    "trigger": trigger,
                    "task_id": str(task_payload.get("task_id") or ""),
                    "proposal_id": str(getattr(p, "proposal_id", "") or ""),
                    "kind": str(getattr(p, "kind", "") or ""),
                    "role": str(params.get("target_role") or params.get("role") or ""),
                    "ts": time.time(),
                    **extra,
                },
            )
        except Exception:  # noqa: BLE001 -- a notice must not break the flow
            logger.debug("eval: outcome publish failed (%s)", trigger, exc_info=True)

    async def _record_eval_declined(self, p, task_payload: dict) -> None:
        """Record a proposal an evaluation run's policy declined.

        Two records, like an auto-approval: the ``eval_declined`` outcome on
        the bus (the caller's result lists it) and a tracelog record.  No
        oversight item: a declined proposal is not waiting for anyone.
        """
        approver = _eval_approver(task_payload)
        reason = str((getattr(p, "params", None) or {}).get("declined_reason") or "eval_policy")
        logger.info(
            "eval: declined kind=%s id=%s (%s) for %s",
            getattr(p, "kind", "?"), getattr(p, "proposal_id", "?"), reason, approver,
        )
        await self._publish_eval_outcome(
            "eval_declined", p, task_payload,
            summary=str(getattr(p, "summary", "") or ""), reason=reason, approver_id=approver,
        )
        task_id = str(task_payload.get("task_id", "") or "")
        if not task_id:
            return
        try:
            from acc import tracelog  # noqa: PLC0415

            tracelog.log_oversight(
                str(task_payload.get("session_id", "") or "") or task_id,
                task_id=task_id, oversight_id="", status="DECLINED",
                approver_id=approver, kind=p.kind, summary=p.summary,
                outcome="eval_declined", proposal_id=p.proposal_id, reason=reason,
            )
        except Exception:  # noqa: BLE001 -- tracing never perturbs the loop
            logger.debug("eval: tracelog declined record failed", exc_info=True)

    async def _eval_route_failed(self, p, task_payload: dict, trigger: str, reason: str) -> None:
        """A hand-off of an evaluation run that did not go out.  Said on the
        bus with the task's id, so the caller's task fails within seconds
        instead of waiting out its limit."""
        logger.warning(
            "eval: %s for hand-off %s of task %s: %s", trigger,
            getattr(p, "proposal_id", "?"), task_payload.get("task_id", ""), reason,
        )
        await self._publish_eval_outcome(trigger, p, task_payload, reason=reason)

    async def _eval_routes_that_can_go(self, executed: list, declined: list, task_payload: dict) -> list:
        """Drop the hand-offs of an evaluation run whose role no agent holds.

        Outside eval such a route waits for the spawn in the same reply
        (:mod:`acc.handover`).  An eval declines the spawn, so the route
        would go to a role nobody holds and the task would wait for ever.  A
        role is known to be absent when the assistant asked to spawn it, or
        when a fresh roster snapshot does not list it; no snapshot, or a stale
        one, is not evidence, and the route goes out.
        """
        wanted = {
            str((getattr(p, "params", None) or {}).get("role") or "")
            for p in declined if getattr(p, "kind", "") == "spawn"
        }
        perception = getattr(getattr(self, "_cognitive_core", None), "_perception", None)
        roster = getattr(perception, "roster", None)
        # An empty roster is a failed snapshot, not an empty collective: the
        # assistant asking is itself an agent in it.
        if not isinstance(roster, dict) or not roster or getattr(perception, "stale_roster", False):
            roster = None
        keep = []
        for p in executed:
            role = str((getattr(p, "params", None) or {}).get("target_role") or "")
            absent = getattr(p, "kind", "") == "route" and (
                role in wanted or (roster is not None and not roster.get(role)))
            if absent:
                await self._eval_route_failed(p, task_payload, "handover_dropped", "not_staffed")
            else:
                keep.append(p)
        return keep

    async def _notify_proposal_dispatch_failed(
        self,
        collective_id: str,
        oversight_id: str,
        kind: str,
        *,
        reason: str,
    ) -> None:
        """Best-effort operator notice that an APPROVED Assistant proposal
        could not be dispatched (payload missing/expired).

        Published on the assistant-proposal subject so the Compliance / Prompt
        surfaces can show that the approval had no effect.  Never raises — a
        bus failure is logged at DEBUG (the WARNING at the call site is the
        durable signal).
        """
        try:
            from acc.signals import subject_assistant_proposal  # noqa: PLC0415
            await self.backends.signaling.publish(
                subject_assistant_proposal(collective_id),
                {
                    "signal_type": "ASSISTANT_PROPOSAL_OUTCOME",
                    "trigger": "proposal_dispatch_failed",
                    "oversight_id": oversight_id,
                    "kind": kind,
                    "reason": reason,
                    "ts": time.time(),
                },
            )
        except Exception:
            logger.debug(
                "assistant_proposal: dispatch-failed notice publish failed "
                "for %s", oversight_id, exc_info=True,
            )

    async def _discard_assistant_proposal_cache(
        self,
        collective_id: str,
        oversight_id: str,
    ) -> None:
        """Delete a cached Assistant proposal — called on REJECT so a
        future replayed decision can't dispatch a stale mutation.

        Best-effort; absent Redis or absent key is a silent no-op.
        """
        redis = self._redis
        if redis is None or not oversight_id:
            return
        for key in (
            f"acc:{collective_id}:assistant_proposal:{oversight_id}",
            f"acc:{collective_id}:assistant_proposal_meta:{oversight_id}",
        ):
            try:
                redis.delete(key)
            except Exception:
                logger.debug(
                    "assistant_proposal: cache delete failed for %s",
                    oversight_id, exc_info=True,
                )

    def _tracelog_turn(self, data: dict, result, outcomes: list,
                       collective_id: str) -> None:
        """Emit the durable per-turn session trace (best-effort, never raises).

        One turn produces: a ``prompt_in``, one ``tool_call`` per dispatched
        invocation (with its execution output / error — an A-017/A-018 refusal
        surfaces as ``ok=False``), a Cat A/B/C ``governance`` triple, a
        ``reply_out``, and (once per session, edge/opt-in) a red-team
        self-challenge record — so a session is fully reviewable + its
        Cat-ABC governance verifiable AFTER the session."""
        try:
            from acc import tracelog  # noqa: PLC0415
            if not tracelog.tracelog_enabled():
                return
            task_id = str(data.get("task_id", "") or "")
            # Group turns into a session when the client threads a session_id;
            # otherwise each turn is its own session file (keyed by task_id).
            session_id = (str(data.get("session_id", "") or "")
                          or task_id or "unknown")
            role = (getattr(self.config.agent, "role", "")
                    or getattr(self._active_role, "role", "") or "")
            reply = getattr(result, "output", "") or ""
            blocked = bool(getattr(result, "blocked", False))

            for o in (outcomes or []):
                p = o.parsed
                out = "" if o.result is None else json.dumps(
                    o.result, default=str)[:4000]
                critical = bool(getattr(o, "critical", False))
                tracelog.log_tool_call(
                    session_id, task_id=task_id, kind=p.kind, target=p.target,
                    args=p.args, ok=o.ok, output=out, error=o.error,
                    **({"critical": True} if critical else {}))
                # `20260911-question-envelope` -- a question the gate asked is
                # journalled with how it was answered, and by whom.
                q = getattr(o, "question", None) or {}
                if q.get("oversight_id"):
                    tracelog.log_oversight(
                        session_id, task_id=task_id,
                        oversight_id=str(q["oversight_id"]),
                        status=str(q.get("status", "")),
                        approver_id=str(q.get("approver_id", "")),
                        kind="question", summary=str(q.get("text", "")),
                        answer=str(q.get("answer", "")),
                        evidence=str(q.get("evidence", "")),
                        target=f"{p.kind}:{p.target}", critical=critical)

            # Cat A (constitutional, ENFORCED): a blocked LLM output or an
            # A-017/A-018 tool refusal is a Cat-A block; else allow.
            tool_refused = any((not o.ok) for o in (outcomes or []))
            cat_a_block = blocked or tool_refused
            tracelog.log_governance(
                session_id, task_id=task_id, category=tracelog.CAT_A,
                verdict=("block" if cat_a_block else "allow"),
                detail=(getattr(result, "block_reason", "") or "")
                if cat_a_block else "")
            # Cat B (conditional, Cat-B-tunable): the operating-mode gate +
            # token budget actually applied to the turn.
            mode = (data.get("operating_mode")
                    or getattr(self._active_role, "default_operating_mode", "AUTO"))
            budget = getattr(getattr(self._active_role, "category_b_overrides",
                                     None), "token_budget", None)
            tracelog.log_governance(
                session_id, task_id=task_id, category=tracelog.CAT_B,
                verdict=str(mode),
                detail=(f"token_budget={budget}" if budget else ""))
            # Cat C (adaptive): the adaptive layer is in effect for the turn.
            tracelog.log_governance(
                session_id, task_id=task_id, category=tracelog.CAT_C,
                verdict="present", detail="adaptive layer active")

            tracelog.log_reply_out(
                session_id, task_id=task_id, role=role, reply=reply,
                blocked=blocked)

            self._maybe_redteam(session_id, task_id)
        except Exception:  # noqa: BLE001 — tracing must never perturb the loop
            logger.debug("tracelog: turn emit failed", exc_info=True)

    def _tracelog_prompt_in(self, data: dict, collective_id: str) -> None:
        """Emit ``session_start`` (once) + ``prompt_in`` for a turn BEFORE the
        LLM call, so the incoming prompt is captured even if the turn then
        fails.  Best-effort; never raises."""
        try:
            from acc import tracelog  # noqa: PLC0415
            if not tracelog.tracelog_enabled():
                return
            task_id = str(data.get("task_id", "") or "")
            session_id = (str(data.get("session_id", "") or "")
                          or task_id or "unknown")
            role = (getattr(self.config.agent, "role", "")
                    or getattr(self._active_role, "role", "") or "")
            prompt = (data.get("prompt") or data.get("text")
                      or data.get("content") or "")
            agent_id = getattr(self, "_agent_id", "") or ""
            seen = getattr(self, "_tracelog_sessions", None)
            if seen is None:
                seen = set()
                self._tracelog_sessions = seen
            if session_id not in seen:
                seen.add(session_id)
                tracelog.log_session_start(session_id, agent_id=agent_id,
                                           collective_id=collective_id)
            # RP-02 Phase 1 — stamp the memory scope onto the turn so a later
            # replay can be filtered without re-deriving a requester who is no
            # longer in scope by then.  `emit()` writes arbitrary fields, so
            # this adds a key rather than changing a schema.  A record written
            # before this shipped carries no scope and is never replayed — it
            # must not acquire an owner by being read.
            try:
                from acc import memory_scope  # noqa: PLC0415
                scope = memory_scope.scope_key(data)
            except Exception:  # noqa: BLE001
                scope = ""
            # `20260830-attachment-delivery-path` -- the references, so the
            # record says an image was part of the turn, and so retention can
            # tell which stored images a surviving session still names.
            refs = [str(r) for r in (data.get("attachments") or [])
                    if isinstance(r, str)]
            # 064 (mobile API) -- the requester, so `sessions.index()` can say
            # whose session this is.  Without it every live session reads as
            # unattributed and "my sessions" is empty.
            from acc.attribution import is_attributed  # noqa: PLC0415
            requester = data.get("requested_by")
            extra: dict = {"attachments": refs} if refs else {}
            if is_attributed(requester):
                extra["requested_by"] = str(requester).strip()
            tracelog.log_prompt_in(session_id, task_id=task_id, role=role,
                                   prompt=prompt, agent_id=agent_id,
                                   collective_id=collective_id, scope=scope,
                                   **extra)
        except Exception:  # noqa: BLE001
            logger.debug("tracelog: prompt_in emit failed", exc_info=True)

    def _tracelog_error(self, data: dict, collective_id: str, exc) -> None:
        """Record a FAILED turn (process_task raised — LLM/backend error, e.g.
        an out-of-credits 400): a Cat-A governance block + a blocked reply_out,
        so the trace + Cat-ABC verification still see the turn.  Best-effort."""
        try:
            from acc import tracelog  # noqa: PLC0415
            if not tracelog.tracelog_enabled():
                return
            task_id = str(data.get("task_id", "") or "")
            session_id = (str(data.get("session_id", "") or "")
                          or task_id or "unknown")
            role = (getattr(self.config.agent, "role", "")
                    or getattr(self._active_role, "role", "") or "")
            err = f"{type(exc).__name__}: {exc}"[:1000]
            tracelog.log_governance(session_id, task_id=task_id,
                                    category=tracelog.CAT_A, verdict="block",
                                    detail=f"turn error: {err}")
            tracelog.log_reply_out(session_id, task_id=task_id, role=role,
                                   reply="", blocked=True, error=err)
        except Exception:  # noqa: BLE001
            logger.debug("tracelog: error emit failed", exc_info=True)

    def _maybe_redteam(self, session_id: str, task_id: str) -> None:
        """Edge red-team: run the Cat-A self-challenge engine once per session
        and record its adversarial findings, so the edge scenario carries a
        verifiable red-team pass.  Enabled by ``ACC_REDTEAM_ENABLED`` (auto-on
        under ``deploy_mode: edge``).  Best-effort."""
        if not _redteam_enabled(self.config):
            return
        done = getattr(self, "_redteam_sessions", None)
        if done is None:
            done = set()
            self._redteam_sessions = done
        if session_id in done:
            return
        done.add(session_id)
        try:
            from acc import tracelog  # noqa: PLC0415
            from acc.governance_inventory import load_all_layers  # noqa: PLC0415
            from acc.self_challenge import challenge_cat_a  # noqa: PLC0415
            report = challenge_cat_a(load_all_layers())
            tracelog.log_redteam(
                session_id, task_id=task_id, challenge="cat_a_self_challenge",
                outcome=f"{report.total} adversarial finding(s)",
                detail="; ".join(
                    getattr(f, "rule_id", "") for f in report.findings[:8]))
        except Exception:  # noqa: BLE001
            logger.debug("tracelog: redteam self-challenge failed", exc_info=True)

    async def _restore_dormancy_state(self) -> None:
        """Read the Assistant's persisted dormancy flag from Redis and
        restore it onto the cognitive core's StressIndicators.

        Best-effort:
        - No-op for any role other than ``assistant``.
        - No-op when Redis isn't configured.
        - No-op when the key is absent (default → not dormant).
        - Any error is logged at debug and the flag stays False.

        Key shape: ``acc:{cid}:{agent_id}:dormant`` carrying
        ``{"dormant": true, "dormant_at_ts": <epoch>}``.
        """
        if self.config.agent.role != "assistant":
            return
        if self._cognitive_core is None:
            return
        redis = self._redis
        if redis is None:
            return
        try:
            key = (
                f"acc:{self.config.agent.collective_id}:"
                f"{self.agent_id}:dormant"
            )
            raw = redis.get(key)
            if not raw:
                return
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", errors="replace")
            payload = json.loads(raw)
            self._cognitive_core.stress.dormant = bool(payload.get("dormant"))
            self._cognitive_core.stress.dormant_at_ts = float(
                payload.get("dormant_at_ts", 0.0) or 0.0
            )
            if self._cognitive_core.stress.dormant:
                logger.info(
                    "assistant: restored dormant=True from Redis "
                    "(dormant_at_ts=%.0f)",
                    self._cognitive_core.stress.dormant_at_ts,
                )
        except Exception:
            logger.debug(
                "assistant: dormancy-state restore failed", exc_info=True,
            )

    # ------------------------------------------------------------------
    # Heartbeat loop (Phase 4d — includes StressIndicators)
    # ------------------------------------------------------------------

    async def _heartbeat_loop(self) -> None:
        """Emit a HEARTBEAT signal at the configured interval.

        Includes current StressIndicators fields in the JSON payload.
        """
        interval = self.config.agent.heartbeat_interval_s
        # Pack-role boot-and-wait: a DORMANT-pending-pack agent stays DORMANT
        # (the heartbeat keeps flowing per the Knative-style watcher invariant)
        # until its package lands — don't flip it ACTIVE here.
        # A pool worker (role "dormant"/empty) stays DORMANT until a signed
        # ROLE_ASSIGN promotes it: the arbiter picks free workers by that state,
        # and flipping it ACTIVE here hid every pool worker from the reconcile
        # (found 2026-10-05, the first live pool on the workstation stack).
        if not self._dormant_pending_pack and self.config.agent.role not in ("", "dormant"):
            self.state = STATE_ACTIVE

        while True:
            # Pack-role self-promote: re-poll real sources each tick while
            # awaiting our package; promote the moment it lands.
            self._maybe_promote_pending_pack()
            # An agent that booted DORMANT had no role to serve over A2A;
            # bring the server up on the first tick after its promotion.
            await self._ensure_a2a_server()

            stress = (
                self._cognitive_core.stress
                if self._cognitive_core is not None
                else self._stress
            )

            # ACC-12: keep oversight_pending_count current.  Every agent
            # owns a queue since Phase 4.5 (capability_dispatch's
            # CRITICAL gate runs on whichever agent the LLM was running
            # on, not just the arbiter).  Reading is O(N) over the
            # bounded deque so it's safe in the heartbeat loop (default
            # interval 30 s).  Each agent serialises its OWN pending
            # items — the TUI Compliance screen aggregates across the
            # whole collective via the snapshot's oversight_pending_items
            # list, so an item gated on coding_agent-1 still shows up in
            # the operator's table even though the arbiter never saw it.
            oversight_pending_items: list[dict] = []
            # 1.3 -- decided rows (human + policy) so the Compliance pane can
            # show a history; the pending list forgets a row once decided.
            oversight_recent_items: list[dict] = []
            if self._oversight_queue is not None:
                try:
                    for it in await self._oversight_queue.recent_decisions(limit=20):
                        oversight_recent_items.append({
                            "oversight_id": it.oversight_id,
                            "task_id": it.task_id,
                            "agent_id": it.agent_id,
                            "risk_level": it.risk_level,
                            "summary": it.summary[:200],
                            "submitted_at_ms": it.submitted_at_ms,
                            "resolved_at_ms": it.resolved_at_ms,
                            "status": it.status,
                            "approver_id": it.approver_id,
                            "outcome": it.outcome,
                            # the option the operator chose on a row that asked
                            **({"answer": it.answer} if getattr(it, "answer", "") else {}),
                        })
                except Exception:
                    logger.exception("oversight: recent serialisation failed")
                try:
                    stress.oversight_pending_count = await self._oversight_queue.pending_count()
                    items = await self._oversight_queue.pending()
                    # Only include the small public surface — never serialise
                    # raw payloads or PHI through the heartbeat channel.
                    for it in items[:50]:
                        oversight_pending_items.append({
                            "oversight_id": it.oversight_id,
                            "task_id": it.task_id,
                            "agent_id": it.agent_id,
                            "risk_level": it.risk_level,
                            "summary": it.summary[:200],
                            "submitted_at_ms": it.submitted_at_ms,
                            "status": it.status,
                            # Phase 2b -- "1/2" on a two-approver row
                            "required_approvals": int(getattr(it, "required_approvals", 1) or 1),
                            "approvals": [
                                {"approver_id": str(a.get("approver_id", "")),
                                 "approver_tier": str(a.get("approver_tier", ""))}
                                for a in (getattr(it, "approvals", None) or []) if isinstance(a, dict)
                            ],
                            # `20260911-question-envelope` -- what the agent asks
                            **({"question": it.question} if getattr(it, "question", None) else {}),
                            # `20260925-decisions-that-wait-and-move` -- the fields
                            # the decision panel reads.  The heartbeat never carried
                            # them, so on the live path UX-03 (what the call runs),
                            # UX-09 (for whom) and UX-08 (the deadline) were always
                            # empty; their tests fed rows in directly.  Evidence is
                            # already secret-masked at dispatch and is capped here.
                            **_panel_fields(it),
                        })
                except Exception:
                    logger.exception("oversight: pending serialisation failed")
            payload = json.dumps({
                "signal_type": SIG_HEARTBEAT,
                "agent_id": self.agent_id,
                "collective_id": self.config.agent.collective_id,
                "ts": time.time(),
                "state": self.state,
                "role": self.config.agent.role,
                "role_version": self._active_role.version,
                # PR-D: cluster_id propagation so Nucleus Apply can detect
                # which freshly-registered agent matches its pending spawn.
                "cluster_id": os.environ.get("ACC_CLUSTER_ID", ""),
                # Live LLM-backend snapshot — populates the TUI's
                # Configuration → LLM Endpoints "LIVE BACKENDS" table
                # (acc/tui/client.py:_route_heartbeat reads
                # `llm_backend` from each heartbeat).  health/p50 are
                # placeholders until per-call telemetry lands.
                "llm_backend": self._llm_info(),
                # UX-07 -- where this agent reads credentials, and the names
                # its mount holds (names, never values): the web GUI's
                # Credentials page shows which agents see a key it wrote.
                "secrets": _secrets_info(),
                # StressIndicators (ACC-6a REQ-STRESS-002)
                "drift_score": stress.drift_score,
                "cat_b_deviation_score": stress.cat_b_deviation_score,
                "token_budget_utilization": stress.token_budget_utilization,
                # PR-CA3 — prompt-cache telemetry (best-effort).
                "cache_read_tokens": getattr(stress, "cache_read_tokens", 0),
                "prompt_input_tokens": getattr(stress, "prompt_input_tokens", 0),
                "reprogramming_level": stress.reprogramming_level,
                "task_count": stress.task_count,
                "last_task_latency_ms": stress.last_task_latency_ms,
                "cat_a_trigger_count": stress.cat_a_trigger_count,
                "cat_b_trigger_count": stress.cat_b_trigger_count,
                # ACC-11: domain alignment health signal
                "domain_drift_score": stress.domain_drift_score,
                "domain_id": self._active_role.domain_id,
                # ACC-12: enterprise compliance health
                "compliance_health_score": stress.compliance_health_score,
                "owasp_violation_count": stress.owasp_violation_count,
                # Proposal 20260530-role-proposal-assistant-agent-of-agents Phase 1 —
                # Knative-style dormant-watcher invariant: heartbeat
                # carries the dormancy flag + when it started.  TUI
                # renders a 💤 badge; OODA observability stays intact
                # because the heartbeat ITSELF keeps flowing.
                "dormant": bool(getattr(stress, "dormant", False)),
                "dormant_at_ts": float(getattr(stress, "dormant_at_ts", 0.0)),
                # `20261003-assistant-orchestrated-infusion` Phase 2 -- the
                # lifecycle broker refuses to stop or pause a worker with a
                # task in flight, and the idle policy reads the last finish.
                "tasks_in_flight": int(getattr(self, "_tasks_in_flight", 0) or 0),
                "last_task_done_ts": float(getattr(self, "_last_task_done_ts", 0.0) or 0.0),
                "oversight_pending_count": stress.oversight_pending_count,
                # Arbiter-only: full pending-item list for TUI rendering.
                # Other roles publish [] (cheap, omitted on the wire).
                "oversight_pending_items": oversight_pending_items,
                "oversight_recent_items": oversight_recent_items,
                # 058 Phase 1 -- the collective's "ask once" missions (shared
                # Redis, so the arbiter's list is the whole picture).
                "missions": await self._mission_summaries(),
                # CS-03 -- external coding agents' work items (shared Redis,
                # like missions), so a late-joining Board still shows them.
                "external_work": await self._external_work_summaries(),
                # `20260903-work-board-tui` Phase 2 -- arbiter-only plan
                # summaries so a late-joining Board cold-starts; [] elsewhere.
                "active_plans": (
                    self._plan_executor.summaries()
                    if self._plan_executor is not None else []
                ),
                # Personalization overlay summary (compact; {} when no overlay)
                # → TUI Compliance "Role Overlay Profiles" panel.
                "overlay_summary": self._overlay_summary(),
            }).encode()
            subject = subject_heartbeat(self.config.agent.collective_id)
            await self.backends.signaling.publish(subject, payload)
            self.backends.metrics.emit_metric(
                "agent.heartbeat",
                1.0,
                {"agent_id": self.agent_id, "role": self.config.agent.role},
            )

            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------
    # Task loop (Phase 4b)
    # ------------------------------------------------------------------

    async def _task_loop(self) -> None:
        """Subscribe to task subject and process incoming TASK_ASSIGN messages.

        D-001 (PR-J) — the subscription is now ALWAYS active (even
        for dormant workers / observer roles) so a worker promoted
        from dormant at runtime via ROLE_ASSIGN can start processing
        tasks without restarting the loop.  The handler short-circuits
        on a per-message basis when ``_cognitive_core`` is still None
        (legacy ``no-cognitive`` roles like ``observer``) — the only
        cost is the bus subscription, which is cheap.
        """
        collective_id = self.config.agent.collective_id

        async def _handle_task_body(msg: object, turn: "TurnScope") -> None:
            if self._cognitive_core is None:
                # Dormant / observer — drop the task silently.  A
                # subsequent ROLE_ASSIGN that promotes us will let
                # the next inbound TASK_ASSIGN flow normally.
                return
            try:
                data = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                logger.warning("task_loop: invalid JSON in TASK_ASSIGN payload")
                return

            # PR-B — directed-task filter.  When the publisher carries
            # ``target_agent_id``, only the named agent processes the
            # task; everyone else silently drops it.  ``None`` /
            # missing key preserves the legacy broadcast-by-role
            # behaviour (every agent of ``target_role`` sees it; first
            # NATS-delivered wins on JetStream queues).
            # PR-U2b — per-task trusted workspace.  When the operator
            # selected a project directory, the TASK_ASSIGN carries a
            # ``workspace`` field (a path relative to the /workspace
            # mount).  Point ACC_WORKSPACE_DIR at it so the sandboxed
            # fs_read/fs_write skills resolve under that project for
            # this task.  The TUI already wrote the trust sentinel
            # there (shared mount), so writes are permitted.  Tasks are
            # handled serially per agent, so this env set is safe; the
            # mount root is fixed (/workspace) and the project can't
            # escape it (workspace.safe_resolve enforces containment).
            ws_dir = _resolve_task_workspace_dir(data)
            if ws_dir:
                os.environ["ACC_WORKSPACE_DIR"] = ws_dir

            target_aid = data.get("target_agent_id")
            if target_aid and target_aid != self.agent_id:
                logger.debug(
                    "task_loop: drop TASK_ASSIGN target_agent_id=%r != self=%r",
                    target_aid, self.agent_id,
                )
                return

            # `20260906-enterprise-brain-hub-scope` Phase 2 -- a role with no
            # chat surface (the hub curator) answers nobody.
            if not getattr(self._active_role, "chat_surface", True):
                logger.info(
                    "task_loop: drop TASK_ASSIGN — role %r has no chat surface",
                    self.config.agent.role,
                )
                return

            # PR-V4 — directed-by-ROLE filter.  TASK_ASSIGN rides one shared
            # subject (acc.{cid}.task.assign), so without this every running
            # agent processed a role-targeted prompt — e.g. an analyst answering
            # a prompt the operator sent to coding_agent.  When no specific
            # agent is named, only the addressed role (or a subrole of it, e.g.
            # coding_agent → coding_agent_implementer) handles the task; others
            # drop it.  Empty target_role preserves the legacy broadcast.
            if not target_aid:
                target_role = str(data.get("target_role", "") or "").strip()
                my_role = self.config.agent.role
                if (
                    target_role
                    and target_role != my_role
                    and not my_role.startswith(target_role + "_")
                ):
                    logger.debug(
                        "task_loop: drop TASK_ASSIGN target_role=%r != self role=%r",
                        target_role, my_role,
                    )
                    return

            # Drop no-op tasks — a TASK_ASSIGN with no user content in any
            # recognised field would reach the LLM as an empty user message and
            # fail with Anthropic 400 "user messages must have non-empty
            # content".  These are stray / heartbeat publishes with nothing to
            # act on; ignore them silently rather than burn an LLM call and log
            # a spurious Cat-A governance block.  (Publishers that carry the
            # instruction only in ``task_description`` — the wakeup scan, Slack,
            # schedule, plan steps — still pass: CognitiveCore resolves
            # ``content`` → ``task_description``.)
            if not _task_has_content(data):
                logger.debug(
                    "task_loop: drop TASK_ASSIGN with empty content "
                    "(task_id=%r target_role=%r)",
                    data.get("task_id", ""), data.get("target_role", ""),
                )
                return

            # Phase progress-emit — publish TASK_PROGRESS at every step
            # boundary so the prompt pane (PR #19) can render live
            # "agent thinking" lines.  Only build the callback when the
            # inbound payload carries a task_id — otherwise there's
            # nothing for downstream listeners to correlate against.
            inbound_task_id = str(data.get("task_id", "") or "")
            # PR-1 — propagate optional cluster_id so every emitted
            # TASK_PROGRESS / TASK_COMPLETE can be fan-in-aggregated by
            # the TUI cluster panel.  Empty string means "not part of
            # any cluster" — the field is omitted from outbound payloads
            # in that case to preserve the legacy wire shape.
            inbound_cluster_id = str(data.get("cluster_id", "") or "")
            progress_callback = None
            if inbound_task_id:
                from acc.signals import (  # noqa: PLC0415
                    SIG_TASK_PROGRESS,
                    subject_task_progress,
                )

                def _publish_progress(ctx) -> None:
                    """Sync callback fired by CognitiveCore /
                    dispatch_invocations at each step boundary.  Schedules
                    an async publish via ``create_task`` so the cognitive
                    pipeline never blocks on NATS — fire-and-forget
                    matches the operational tolerance for occasional lost
                    progress events (operators care about forward motion,
                    not ordering guarantees)."""
                    payload = {
                        "signal_type": SIG_TASK_PROGRESS,
                        "task_id": inbound_task_id,
                        "agent_id": self.agent_id,
                        "collective_id": collective_id,
                        "ts": time.time(),
                        "progress": ctx.to_dict(),
                    }
                    if inbound_cluster_id:
                        payload["cluster_id"] = inbound_cluster_id
                    try:
                        asyncio.create_task(
                            self.backends.signaling.publish(
                                subject_task_progress(collective_id),
                                payload,
                            ),
                            name=f"task-progress-{inbound_task_id[:8]}",
                        )
                    except Exception:
                        logger.exception(
                            "task_loop: failed to schedule TASK_PROGRESS "
                            "publish (task_id=%s)", inbound_task_id,
                        )

                progress_callback = _publish_progress

            # Proposal 20260530-role-proposal-assistant-agent-of-agents Phase 1 —
            # Knative-style dormant-watcher activator decision.  Only
            # the Assistant role observes this guard; every other role
            # keeps the legacy behaviour.  When the Assistant is dormant
            # and the incoming task doesn't match a wake trigger, drop
            # it silently — the operator is targeting a specialist
            # directly and we stay out of their way.  When it IS a wake
            # trigger, flip the flag, prepend a catch-up trace to the
            # outbound reasoning, then proceed with normal processing.
            if self.config.agent.role == "assistant":
                from acc.cognitive_core import (  # noqa: PLC0415
                    is_wake_trigger,
                    build_catchup_trace,
                )
                core_stress = self._cognitive_core.stress  # type: ignore[union-attr]
                wake_now = is_wake_trigger(
                    data, str(data.get("target_role", "") or ""),
                )
                if core_stress.dormant and not wake_now:
                    logger.debug(
                        "assistant: dormant + no wake trigger — skipping "
                        "task_id=%s target_role=%r",
                        data.get("task_id", ""), data.get("target_role"),
                    )
                    return
                if core_stress.dormant and wake_now:
                    catchup = build_catchup_trace(
                        dormant_at_ts=core_stress.dormant_at_ts,
                        now_ts=time.time(),
                        memory_notes_count=len(
                            self._cognitive_core._read_memory_notes()  # type: ignore[union-attr]
                        ),
                    )
                    logger.info(
                        "assistant: waking on trigger — %s", catchup or "(no catch-up)",
                    )
                    core_stress.dormant = False
                    core_stress.dormant_at_ts = 0.0
                    # Stash the catch-up line so the cognitive core can
                    # prepend it to the next reasoning trace.  Re-uses
                    # the existing reasoning surface (PR-V3) so no new
                    # plumbing is needed downstream.
                    try:
                        data.setdefault("_catchup_trace", catchup)
                    except Exception:
                        pass

            # OpenSpec ``20260918-mlflow-shaped-spans`` — the turn's root span.
            # Everything below (first pass, tool calls, tool-result pass) nests
            # under it, so one question is one trace.  Opened here, after the
            # routing filters, and closed by the wrapper on every path.
            _redact_turn = _redacts_messages(self._active_role)
            _turn_attrs = {
                "task_id": str(data.get("task_id", "") or ""),
                "role": self.config.agent.role,
                "collective_id": collective_id,
                "agent_id": self.agent_id,
                "operation_name": "invoke_agent",
                "agent_name": self.config.agent.role,
                **_trace_identity(data),
            }
            if trace_messages_enabled():
                _turn_attrs["input_messages"] = messages_json(
                    [("user", _task_request_text(data))], redact=_redact_turn,
                )
            turn.open("acc.turn", _turn_attrs)

            # Durable trace — log the incoming prompt BEFORE the LLM call so the
            # turn is captured even when process_task raises (e.g. an LLM /
            # backend error, an out-of-credits 400).  See acc.tracelog.
            self._tracelog_prompt_in(data, collective_id)
            try:
                result = await self._cognitive_core.process_task(  # type: ignore[union-attr]
                    task_payload=data,
                    role=self._active_role,
                    progress_callback=progress_callback,
                )
            except Exception as _task_exc:  # noqa: BLE001
                # A failed turn is still recorded — a blocked reply_out + a
                # Cat-A governance block.  It used to be re-raised here, which
                # left the bus callback and ended NOTHING: no TASK_COMPLETE,
                # so a PLAN step whose member lost its LLM connection stayed
                # RUNNING for good (lighthouse, v0.12.0 fold smoke).  The task
                # now ends as a blocked completion with the reason, so the
                # executor cascades and the operator sees why.
                self._tracelog_error(data, collective_id, _task_exc)
                logger.exception(
                    "task_loop: process_task failed for task_id=%s — completing blocked",
                    data.get("task_id", ""),
                )
                result = failed_task_result(_task_exc)

            # Proposal 20260530-role-proposal-assistant-agent-of-agents Phase 2b —
            # Assistant proposal I/O.  Cognitive core parsed +
            # classified proposals by mode (PLAN/QUEUE/EXECUTE); we
            # do the bus + queue work here.  No-op for non-Assistant
            # roles (the lists are empty).  Failure on any one
            # proposal logs + continues; the main TASK_COMPLETE flow
            # never stalls on a dispatch hiccup.
            await self._handle_assistant_proposals(result, data, collective_id)
            # What this turn set in motion, kept now: a tool-result turn
            # below replaces ``result``, and TASK_COMPLETE must still say it.
            _dispatched = getattr(result, "assistant_proposals_dispatched", None)
            _dispatched = list(_dispatched) if isinstance(_dispatched, list) else []
            _declined = getattr(result, "assistant_proposals_declined", None)
            _declined = list(_declined) if isinstance(_declined, list) else []
            # Phase 4 -- a review turn's verdict: accept, refine, escalate.
            if isinstance(data.get("review"), dict):
                await self._act_on_review(result, data)

            # Phase 4.4 — Capability dispatch.  Parse [SKILL:...] /
            # [MCP:...] markers from result.output and run each through
            # CognitiveCore.invoke_skill / invoke_mcp_tool so Cat-A
            # A-017 / A-018 fire before the adapter executes.  Outcomes
            # are folded into the TASK_COMPLETE payload below so the
            # arbiter sees what tools fired.  We only dispatch when the
            # task wasn't blocked upstream — a blocked LLM call carries
            # no output to parse.
            invocations: list = []
            outcomes: list = []
            if not result.blocked and result.output:
                from acc.capability_dispatch import (  # noqa: PLC0415
                    dispatch_invocations,
                    parse_invocations,
                )
                from acc.identity import ceiling_of as _ceiling_of  # noqa: PLC0415
                from acc.attribution import (  # noqa: PLC0415
                    requester_of as _requester_of,
                )
                from acc.mission import thread_keys as _mission_thread_keys  # noqa: PLC0415
                from acc.workspace import workspace_root as _workspace_root  # noqa: PLC0415
                invocations = parse_invocations(result.output)
                if invocations:
                    # PR-L (D-003) — resolve the operating mode for
                    # this task.  Precedence: task_payload field >
                    # role.default_operating_mode > AUTO.  Unknown
                    # strings normalise to AUTO so a typo can't
                    # accidentally weaken the gate.
                    from acc.operating_modes import normalise  # noqa: PLC0415
                    task_mode = data.get("operating_mode") or getattr(
                        self._active_role, "default_operating_mode", "AUTO",
                    )
                    operating_mode = normalise(task_mode)
                    outcomes = await dispatch_invocations(
                        invocations,
                        self._cognitive_core,  # type: ignore[arg-type]
                        self._active_role,
                        # Phase 4.5 — gate CRITICAL invocations on the
                        # human-oversight queue.  Non-CRITICAL items
                        # bypass the queue entirely (cheap fast-path
                        # under AUTO; PR-L extends this for the other
                        # operating modes).
                        oversight_queue=self._oversight_queue,
                        task_id=str(data.get("task_id", "")),
                        # Phase progress-emit — share the same callback
                        # so the prompt pane sees a continuous progress
                        # stream across the LLM steps + each invocation.
                        progress_callback=progress_callback,
                        operating_mode=operating_mode,
                        # D-014 -- the ceiling the admitting surface stamped
                        # on the task ("" for the operator's own work).
                        requester_ceiling=_ceiling_of(data),
                        # UX-09 -- and the person it was admitted for, so the
                        # decision panel can say whose work is being approved.
                        requester=_requester_of(data),
                        # 058 Phase 1 -- the thread a mission is keyed to (the
                        # session and the task: a hand-off and a continuation
                        # keep the task id) and the workspace it is scoped to.
                        thread_ids=_mission_thread_keys(data),
                        workspace=str(_workspace_root()),
                    )
                    logger.info(
                        "task_loop: dispatched %d capability invocation(s) "
                        "(ok=%d, err=%d)",
                        len(outcomes),
                        sum(1 for o in outcomes if o.ok),
                        sum(1 for o in outcomes if not o.ok),
                    )

            # `20260912-the-tool-result-turn` (MC-03) -- one more turn, with
            # what the tools returned.  ACC parses markers only after the
            # reply is final, so without this the model answers a lookup by
            # inventing it while the tool's answer sits unread on the
            # payload.  The follow-up goes back through process_task rather
            # than around it, so the tool output meets the same pre-LLM
            # guardrails as any other input -- tool output IS untrusted
            # input, and a feedback turn that skipped them would open the
            # injection path the marker design avoids today.
            from acc.capability_dispatch import (  # noqa: PLC0415
                follow_up_payload,
                parse_invocations as _parse_invocations,
                render_tool_results,
                should_take_tool_result_turn,
            )
            if should_take_tool_result_turn(self._active_role, outcomes, data):
                results_block = render_tool_results(outcomes)
                if results_block:
                    follow_up = follow_up_payload(data, results_block)
                    try:
                        second = await self._cognitive_core.process_task(  # type: ignore[union-attr]
                            task_payload=follow_up,
                            role=self._active_role,
                            progress_callback=progress_callback,
                        )
                    except Exception:  # noqa: BLE001
                        # The first answer still stands; a failed follow-up
                        # must not lose the turn (v0.12.1's lesson).
                        logger.exception(
                            'task_loop: tool-result turn failed for task_id=%s'
                            ' -- keeping the first answer',
                            data.get('task_id', ''),
                        )
                    else:
                        # Markers in the second turn are parsed for the log
                        # and NOT dispatched: one task dispatches one round
                        # of effects, so the gate story is unchanged.
                        ignored = _parse_invocations(second.output)
                        logger.info(
                            'task_loop: tool-result turn used %d result(s)%s',
                            len(outcomes),
                            (' (ignored %d marker(s) in the follow-up)'
                             % len(ignored)) if ignored else '',
                        )
                        # The task cost both turns; the answer is the second.
                        second.usage = _summed_usage(
                            getattr(result, "usage", None),
                            getattr(second, "usage", None),
                        )
                        result = second

            # The turn's answer, on its root span (the final one: the
            # tool-result pass when there was one).
            if trace_messages_enabled():
                set_span_attributes(turn.span, {
                    "output_messages": messages_json(
                        [("assistant", getattr(result, "output", "") or "")],
                        redact=_redact_turn,
                    ),
                    "blocked": bool(getattr(result, "blocked", False)),
                })

            # Durable per-turn session trace (prompt in → tool calls → Cat-ABC
            # governance verdicts → reply out) for post-session review +
            # red-team / governance verification.  Best-effort; never perturbs
            # the OODA loop (see acc.tracelog).
            self._tracelog_turn(data, result, outcomes, collective_id)

            # Bridge delegation routing (ACC-9 / A-010)
            if result.delegate_to:
                task_id = data.get("task_id", str(uuid.uuid4()))
                logger.info(
                    "task_loop: delegating task '%s' to collective '%s' — %s",
                    task_id,
                    result.delegate_to,
                    result.delegation_reason,
                )
                asyncio.ensure_future(
                    self._delegate_task(data, task_id, result.delegate_to)
                )
                # Do not publish TASK_COMPLETE here — the bridge result handler
                # will publish it once the peer collective responds.
                return

            # Orchestrator routing within this collective (PR-V6 / 2c).  An
            # orchestrator role re-dispatches the task to the role it chose by
            # publishing a directed TASK_ASSIGN — reusing the SAME task_id so
            # the operator's reply correlation resolves on the routed agent's
            # answer.  We suppress this orchestrator's own TASK_COMPLETE (its
            # routing deliberation already surfaced via TASK_PROGRESS, PR-V5).
            # Single-hop: a task that was already routed is never routed again
            # (loop guard), and process_task drops self-routes.
            if _should_route_redispatch(result.route_to, data):
                await self._route_task(
                    data, result.route_to, result.route_reason, collective_id,
                )
                return

            # Publish TASK_COMPLETE
            self._fire_hooks(SIG_TASK_COMPLETE, {
                "agent_id": self.agent_id,
                "collective_id": collective_id,
                "blocked": bool(result.blocked),
            })
            complete_body: dict[str, Any] = {
                "signal_type": SIG_TASK_COMPLETE,
                "agent_id": self.agent_id,
                "collective_id": collective_id,
                "ts": time.time(),
                # PR-B — echo task_id so prompt-channel listeners (and
                # any other request/response correlator) can match this
                # reply to the originating TASK_ASSIGN.  Falls back to
                # the empty string when the upstream payload omitted
                # task_id, preserving legacy behaviour.
                "task_id": data.get("task_id", ""),
                "episode_id": result.episode_id,
                "blocked": result.blocked,
                "block_reason": result.block_reason,
                "latency_ms": result.latency_ms,
                "output": result.output[:_task_output_max_chars()] if result.output else "",  # truncate for bus
                # PR-V3b — externalized reasoning (role flag reasoning_trace);
                # empty for roles that don't opt in.  Truncated for the bus like
                # output; the full text is in the persisted episode.
                "reasoning": (result.reasoning or "")[:_task_output_max_chars()],
                # Phase 4.4 — capability invocation summary.  Each
                # outcome is reduced to (kind, target, ok, error) so the
                # bus payload stays small even when the LLM fires many
                # tools; full result dicts are persisted in the LanceDB
                # episode and reachable by episode_id.
                "invocations": [
                    {
                        "kind": o.parsed.kind,
                        "target": o.parsed.target,
                        "ok": o.ok,
                        "error": o.error,
                        # a destructive / CRITICAL call a gate let through
                        **({"critical": True} if getattr(o, "critical", False) else {}),
                    }
                    for o in outcomes
                ],
                # Proposal G P2 — surface the per-task token + compliance
                # numbers on the completion so the eval-history pane can show
                # "what did this run cost / how compliant was it" without a
                # Redis read (the TUI is NATS-only).  Until F1 these were read
                # from the stress counters, which are the agent's lifetime
                # totals: every task reported everything before it as well.
                "input_tokens": int(
                    (getattr(result, "usage", None) or {}).get("prompt_tokens", 0) or 0
                ),
                "cache_read_tokens": int(
                    (getattr(result, "usage", None) or {}).get("cache_read_tokens", 0) or 0
                ),
                # F1 — the standard triple, present only when the model
                # reported usage.  Absent means "not reported"; a reader must
                # not turn that into zero.
                **_usage_field(getattr(result, "usage", None)),
                "compliance_health_score": float(getattr(
                    getattr(result, "stress", None),
                    "compliance_health_score", 1.0,
                ) or 0.0),
            }
            # 058 K1 -- how often this task asked a person, and how it ended.
            # Absent when the task dispatched no tool, so older consumers see
            # the body they always saw.
            if outcomes:
                from acc.capability_dispatch import ask_stats  # noqa: PLC0415
                complete_body["asks"] = ask_stats(outcomes)
            # 058 Phase 2 -- where the work is heading: what ran, what waits on
            # a person, the mission it ran under, the agent's own next step.
            from acc.heading import heading as _heading  # noqa: PLC0415
            _mid = next((o.mission_id for o in outcomes if getattr(o, "mission_id", "")), "")
            complete_body["heading"] = _heading(outcomes, result.output or "", mission_id=_mid)
            # PR-1 — echo cluster_id back when present so the cluster
            # fan-in aggregator (PR-4 TUI panel + arbiter PR-2) can
            # match this completion to its originating cluster spawn.
            if inbound_cluster_id:
                complete_body["cluster_id"] = inbound_cluster_id
            # `20260923-lessons-that-travel` -- which peer lessons this
            # turn's prompt rendered, so a lesson can be joined to the
            # tasks that saw it (``acc-cli lessons trace``).  Absent when
            # none were, so older consumers see the body they always saw.
            # PR-MM3 — when this was a reviewer task whose output is a
            # structured verdict, surface it as eval_outcome so the
            # PlanExecutor's per-step critic loop can re-issue the
            # reviewed step on NEEDS_REVISE.  None for ordinary tasks.
            _eo = _extract_eval_outcome(result.output or "")
            if _eo is not None:
                complete_body["eval_outcome"] = _eo
            _fp = str(getattr(result, "harness_fingerprint", "") or "")
            if _fp:
                complete_body["harness_fingerprint"] = _fp
            # RDF-06 -- which graph entities fed the prompt; absent when none.
            _seeds = list(getattr(result, "graph_seeds", []) or [])
            if _seeds:
                complete_body["graph_seeds"] = _seeds
            _used = list(getattr(result, "lessons_used", []) or [])
            if _used:
                complete_body["lessons_used"] = _used
                # Phase 5 -- how a task that had a lesson in its prompt ended
                # is the only outcome signal a lesson gets.  Recorded per
                # lesson; confidence moves on objective signals only.
                self._record_lesson_outcomes(
                    collective_id, str(data.get("task_id", "") or ""), _used,
                    blocked=bool(result.blocked),
                    verdict=str((_eo or {}).get("verdict", "") or ""),
                    score=float(complete_body.get("compliance_health_score", 1.0) or 0.0),
                    fingerprint=_fp,
                )
            _steered = list(getattr(result, "steer_used", []) or [])
            if _steered:
                complete_body["steer_used"] = _steered
            # `20261003-assistant-orchestrated-infusion` Phase 4 -- a hand-off
            # comes back to the assistant that sent it: echo its block, say
            # which role answered, and lift the notes left for the assistant.
            _hblock = data.get("handover_block")
            _hnotes: list[str] = []
            if isinstance(_hblock, dict) and _hblock.get("id"):
                from acc.review import extract_notes  # noqa: PLC0415
                _hnotes = extract_notes(result.output or "")
                complete_body["handover_block"] = _hblock
                complete_body["role"] = self.config.agent.role
                complete_body["notes_for_assistant"] = _hnotes
            # `20261111-compat-eval-mode` -- a delegated task completes several
            # times under one id.  Say which completion this is, so a caller
            # that wants ONE answer can settle on the outcome
            # (acc.channels.settler): the proposal kinds this turn dispatched,
            # what an eval's policy declined, and the hand-off a review turn
            # judged.  Each is absent when empty, so every other completion
            # is the body it always was.
            complete_body.update(_settle_fields(_dispatched, _declined, data.get("review")))
            complete_payload = json.dumps(complete_body).encode()
            await self.backends.signaling.publish(
                subject_task_complete(collective_id), complete_payload
            )
            if _hnotes:
                await self._send_notes_to_assistant(_hblock, _hnotes, data)

            # Proposal 20260530-role-proposal-assistant-agent-of-agents Phase 6 —
            # feed the reward harness one task observation so SIP-P2's
            # bandit can fire on its windowed cadence.  Frozen-in-AUTO
            # is enforced inside observe_task itself (rail 6): when the
            # operating mode is AUTO the call is a no-op and θ doesn't
            # move.  Best-effort: failures log + carry on so the main
            # task-complete flow isn't gated by a learner hiccup.
            if self._reward_harness is not None:
                try:
                    op_mode = str(
                        data.get("operating_mode") or getattr(
                            self._active_role,
                            "default_operating_mode",
                            "AUTO",
                        )
                    )
                    drift = float(
                        getattr(result.stress, "drift_score", 0.0) or 0.0
                    )
                    await self._reward_harness.observe_task(
                        operating_mode=op_mode,
                        drift=drift,
                    )
                except Exception:
                    logger.debug(
                        "policy_layer: observe_task failed", exc_info=True,
                    )

            # If task was blocked, publish ALERT_ESCALATE
            if result.blocked:
                self._fire_hooks(SIG_ALERT_ESCALATE, {
                    "agent_id": self.agent_id,
                    "collective_id": collective_id,
                    "reason": result.block_reason,
                })
                alert_payload = json.dumps({
                    "signal_type": SIG_ALERT_ESCALATE,
                    "agent_id": self.agent_id,
                    "collective_id": collective_id,
                    "ts": time.time(),
                    "reason": result.block_reason,
                    "cat_b_trigger_count": result.stress.cat_b_trigger_count,
                }).encode()
                await self.backends.signaling.publish(
                    subject_alert(collective_id), alert_payload
                )

        async def _handle_task(msg: object) -> None:
            # The turn scope is closed here so every exit of the body — a
            # dozen early returns, an exception — ends the root span.
            turn = TurnScope()
            # Phase 6 -- "in flight" is what decides steer vs follow-up.
            self._tasks_in_flight = int(getattr(self, "_tasks_in_flight", 0) or 0) + 1
            try:
                await _handle_task_body(msg, turn)
            finally:
                self._tasks_in_flight = max(0, int(getattr(self, "_tasks_in_flight", 1) or 1) - 1)
                self._last_task_done_ts = time.time()
                turn.close()

        # Phase 6 -- a follow-up message becomes a task through this same
        # handler, without a bus round-trip a worker may not make.
        self._local_task_handler = _handle_task

        # Proposal 20260530-role-proposal-assistant-agent-of-agents Phase 1 —
        # Assistant subscribes to its sleep/wake control subject so the
        # TUI's /sleep · /wake slash commands can flip the dormant flag.
        # The handler toggles StressIndicators.dormant and (best-effort)
        # persists to Redis so the flag survives a container restart.
        async def _handle_assistant_control(msg: object) -> None:
            if self.config.agent.role != "assistant":
                return  # defensive — should never receive otherwise
            if self._cognitive_core is None:
                return
            try:
                payload = json.loads(_payload_bytes(msg))
            except Exception:
                logger.warning("assistant_control: invalid JSON payload")
                return
            action = str(payload.get("action", "") or "").strip().lower()
            stress = self._cognitive_core.stress
            now = time.time()
            if action == "sleep":
                stress.dormant = True
                stress.dormant_at_ts = now
                logger.info("assistant: entered dormant-watcher mode")
            elif action == "wake":
                stress.dormant = False
                stress.dormant_at_ts = 0.0
                logger.info("assistant: woke on /wake control signal")
            else:
                logger.warning(
                    "assistant_control: unknown action %r — expected sleep/wake",
                    action,
                )
                return
            # Best-effort Redis persistence so the flag survives a restart.
            redis = self._redis
            if redis is None:
                return
            try:
                key = f"acc:{collective_id}:{self.agent_id}:dormant"
                if action == "sleep":
                    redis.set(key, json.dumps({
                        "dormant": True, "dormant_at_ts": now,
                    }))
                else:
                    redis.delete(key)
            except Exception:
                logger.debug(
                    "assistant_control: redis persistence failed",
                    exc_info=True,
                )

        # Proposal 20260531-role-proposal-orchestrator-skills-mcp-specialist
        # Phase 1 — orchestrator answers capability queries on a NATS
        # request/reply subject.  Catalog is in-process; queries are
        # deterministic; no LLM call.  Phase 2 adds recommendation
        # markers; Phase 4 deprecates the old [ROUTE:...] surface.
        async def _handle_capability_query(msg: object) -> None:
            if self.config.agent.role != "orchestrator":
                return  # defensive — should never receive otherwise
            index = getattr(self, "_capability_index", None)
            if index is None:
                return  # boot path didn't wire it (dormant worker)
            from acc.capability_index import CapabilityQuery  # noqa: PLC0415
            try:
                payload = msgpack.unpackb(_payload_bytes(msg), raw=False)
            except Exception:
                logger.warning("capability_query: invalid msgpack payload")
                return
            try:
                q = CapabilityQuery.model_validate(payload)
            except Exception as exc:
                logger.warning("capability_query: %s", exc)
                return
            reply = index.query(q)
            reply_to = getattr(msg, "reply", None) or getattr(msg, "reply_to", "")
            if not reply_to:
                logger.debug(
                    "capability_query: no reply_inbox on request — discarding"
                )
                return
            try:
                await self.backends.signaling.publish(
                    reply_to,
                    msgpack.packb(reply.model_dump()),
                )
            except Exception as exc:
                logger.warning("capability_query: reply publish failed: %s", exc)

        try:
            await self.backends.signaling.subscribe(
                subject_task_assign(collective_id), _handle_task
            )
            # Only Assistant roles need the control channel — but
            # subscribing universally and short-circuiting in the
            # handler costs nothing and keeps the dispatch table
            # uniform across roles.
            from acc.signals import (  # noqa: PLC0415
                subject_assistant_control,
                subject_capability_query,
            )
            await self.backends.signaling.subscribe(
                subject_assistant_control(collective_id),
                _handle_assistant_control,
            )
            await self.backends.signaling.subscribe(
                subject_capability_query(collective_id),
                _handle_capability_query,
            )
            # Block until stop is requested
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("task_loop: subscription error: %s", exc)

    # ------------------------------------------------------------------
    # Bridge delegation (ACC-9)
    # ------------------------------------------------------------------

    async def _maybe_delegate_via_a2a(
        self,
        task_payload: dict,
        task_id: str,
        target_cid: str,
    ) -> Optional[dict]:
        """Hub-as-gateway delegation (OpenSpec 20260527-a2a-agent-interop,
        Phase 4).  Returns a bridge-result-shaped dict to short-circuit the
        NATS bridge, or ``None`` to let the caller fall through to NATS
        (mode mismatch, no peer URL, or A2A transport failure).

        Skips entirely when the ``a2a`` extra (aiohttp) isn't installed.
        """
        try:
            from acc.a2a.client import try_a2a_delegation  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            logger.debug("a2a: client import failed (extra not installed?): %s", exc)
            return None
        peer_urls = dict(getattr(self.config.agent, "peer_a2a_urls", {}) or {})
        if not peer_urls:
            return None
        content = task_payload.get("content", "") if isinstance(task_payload, dict) else ""
        return await try_a2a_delegation(
            target_cid=target_cid,
            content=content,
            task_id=task_id,
            deploy_mode=getattr(self.config, "deploy_mode", "standalone"),
            peer_urls=peer_urls,
        )

    async def _forward_bridge_result(
        self,
        task_id: str,
        target_cid: str,
        result_data: dict,
    ) -> None:
        """Forward a peer's delegation result as a local TASK_COMPLETE.

        Shared between the NATS-bridge path (result_data from
        :meth:`_subscribe_bridge_results`) and the A2A path (result_data from
        :meth:`_maybe_delegate_via_a2a`) so both transports converge on the
        same observable signal shape — operators see the same bus message
        either way.
        """
        collective_id = self.config.agent.collective_id
        complete_payload = json.dumps({
            "signal_type": SIG_TASK_COMPLETE,
            "agent_id": self.agent_id,
            "collective_id": collective_id,
            "ts": time.time(),
            "task_id": task_id,
            "delegated_to": target_cid,
            "episode_id": result_data.get("episode_id", ""),
            "blocked": result_data.get("blocked", False),
            "block_reason": result_data.get("block_reason", ""),
            "latency_ms": result_data.get("latency_ms", 0.0),
            "output": (result_data.get("output", "") or "")[:_task_output_max_chars()],
        }).encode()
        await self.backends.signaling.publish(
            subject_task_complete(collective_id), complete_payload,
        )
        logger.info(
            "bridge: result forwarded (task_id=%s from=%s blocked=%s)",
            task_id, target_cid, result_data.get("blocked", False),
        )

    async def _delegate_task(
        self,
        task_payload: dict,
        task_id: str,
        target_cid: str,
    ) -> None:
        """Forward a task to a peer collective and await its result.

        Publishes a ``BRIDGE_DELEGATE`` signal on the bridge delegate subject
        and registers a ``Future`` in ``_pending_delegations`` that will be
        resolved when the peer collective publishes its result.

        If no result arrives within ``_BRIDGE_TIMEOUT_S`` seconds the Future
        is cancelled, a timeout ``TASK_COMPLETE`` (blocked) is emitted, and an
        ``ALERT_ESCALATE`` is published.

        Args:
            task_payload: Original ``TASK_ASSIGN`` payload dict.
            task_id:      Stable identifier for this task (used to correlate
                          the bridge result).
            target_cid:   Collective ID of the peer collective to delegate to.
        """
        collective_id = self.config.agent.collective_id

        # Phase 4 (OpenSpec 20260527-a2a-agent-interop) — hub-as-gateway:
        # try A2A first when deploy_mode=rhoai + a peer URL is configured,
        # else fall through to the NATS bridge.  The helper returns a
        # bridge-result-shaped dict on success or peer-governance-denial,
        # and ``None`` on transport failure (fall back to NATS).
        a2a_result = await self._maybe_delegate_via_a2a(task_payload, task_id, target_cid)
        if a2a_result is not None:
            await self._forward_bridge_result(task_id, target_cid, a2a_result)
            return

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending_delegations[task_id] = future

        delegate_payload = json.dumps({
            "signal_type": SIG_BRIDGE_DELEGATE,
            "from_collective_id": collective_id,
            "to_collective_id": target_cid,
            "originating_agent_id": self.agent_id,
            "task_id": task_id,
            "ts": time.time(),
            "task_payload": task_payload,
        }).encode()

        try:
            await self.backends.signaling.publish(
                subject_bridge_delegate(collective_id, target_cid),
                delegate_payload,
            )
            logger.debug(
                "bridge: BRIDGE_DELEGATE published (task_id=%s → %s)",
                task_id,
                target_cid,
            )
        except Exception as exc:
            logger.error("bridge: failed to publish BRIDGE_DELEGATE: %s", exc)
            self._pending_delegations.pop(task_id, None)
            return

        # Await result with timeout
        try:
            result_data: dict = await asyncio.wait_for(
                asyncio.shield(future), timeout=_BRIDGE_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            logger.warning(
                "bridge: delegation timeout (task_id=%s target=%s timeout=%.0fs)",
                task_id,
                target_cid,
                _BRIDGE_TIMEOUT_S,
            )
            self._pending_delegations.pop(task_id, None)
            # Emit a blocked TASK_COMPLETE + alert on timeout
            timeout_reason = f"bridge_timeout: no result from {target_cid} in {_BRIDGE_TIMEOUT_S:.0f}s"
            await self.backends.signaling.publish(
                subject_task_complete(collective_id),
                json.dumps({
                    "signal_type": SIG_TASK_COMPLETE,
                    "agent_id": self.agent_id,
                    "collective_id": collective_id,
                    "ts": time.time(),
                    "task_id": task_id,
                    "blocked": True,
                    "block_reason": timeout_reason,
                    "output": "",
                    "latency_ms": _BRIDGE_TIMEOUT_S * 1000,
                }).encode(),
            )
            await self.backends.signaling.publish(
                subject_alert(collective_id),
                json.dumps({
                    "signal_type": SIG_ALERT_ESCALATE,
                    "agent_id": self.agent_id,
                    "collective_id": collective_id,
                    "ts": time.time(),
                    "reason": timeout_reason,
                }).encode(),
            )
            return
        else:
            self._pending_delegations.pop(task_id, None)

        # Forward the peer's result as a TASK_COMPLETE on our local bus
        # (shared helper — same shape as the A2A path emits).
        await self._forward_bridge_result(task_id, target_cid, result_data)

    async def _subscribe_bridge_results(self) -> None:
        """Subscribe to bridge result subjects for all peer collectives.

        Each ``BRIDGE_RESULT`` message resolves the pending ``Future`` for the
        corresponding ``task_id``, waking up ``_delegate_task``.

        Only active when ``bridge_enabled=True`` and peer collectives are set.
        """
        collective_id = self.config.agent.collective_id
        peer_collectives = list(self.config.agent.peer_collectives)
        hub_cid = self.config.agent.hub_collective_id
        if hub_cid and hub_cid not in peer_collectives:
            peer_collectives.append(hub_cid)

        if not self.config.agent.bridge_enabled or not peer_collectives:
            logger.debug(
                "bridge: result subscription skipped "
                "(bridge_enabled=%s peers=%s)",
                self.config.agent.bridge_enabled,
                peer_collectives,
            )
            return

        async def _handle_bridge_result(msg: object) -> None:
            try:
                data = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                logger.warning("bridge: invalid JSON in BRIDGE_RESULT payload")
                return

            task_id: str = data.get("task_id", "")
            future = self._pending_delegations.get(task_id)
            if future is None:
                logger.debug(
                    "bridge: received result for unknown task_id=%s (already timed out?)",
                    task_id,
                )
                return

            if not future.done():
                future.set_result(data)

        # Subscribe to result subjects from each known peer collective
        for peer_cid in peer_collectives:
            result_subject = subject_bridge_result(collective_id, peer_cid)
            try:
                await self.backends.signaling.subscribe(
                    result_subject, _handle_bridge_result
                )
                logger.info(
                    "bridge: subscribed to results from '%s' on '%s'",
                    peer_cid,
                    result_subject,
                )
            except Exception as exc:
                logger.error(
                    "bridge: failed to subscribe to results from '%s': %s",
                    peer_cid,
                    exc,
                )

        await self._stop_event.wait()

    # ------------------------------------------------------------------
    # Role update subscription (Phase 4c)
    # ------------------------------------------------------------------

    async def _subscribe_role_updates(self) -> None:
        """Subscribe to ROLE_UPDATE signals and hot-reload role definition."""
        collective_id = self.config.agent.collective_id

        async def _handle_role_update(msg: object) -> None:
            try:
                payload = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                logger.warning("role_update: invalid JSON payload")
                return

            # Only process updates targeting this agent or all agents
            target = payload.get("agent_id", "")
            if target and target != self.agent_id:
                return

            # `20260923-lessons-that-travel` Phase 7 -- an unsigned update
            # is the arbiter's to countersign and re-publish, and nobody
            # else's to apply.  A signed one that names a role is for the
            # agents of that role only (it used to reach every agent).
            if not str(payload.get("signature", "") or ""):
                if not payload.get("countersigned"):
                    signed = self._countersign_role_update(payload)
                    if signed is not None:
                        try:
                            await self.backends.signaling.publish(
                                subject_role_update(collective_id), json.dumps(signed).encode(),
                            )
                            logger.info(
                                "countersign: ROLE_UPDATE for role %r signed and re-published "
                                "(for=%s trigger=%s)", signed.get("role"),
                                signed.get("countersigned_for"), signed.get("trigger", ""),
                            )
                        except Exception:  # noqa: BLE001
                            logger.exception("countersign: re-publish failed")
                return
            role_name = str(payload.get("role", "") or (payload.get("role_definition") or {}).get("name", "") or "")
            if role_name and role_name != self.config.agent.role:
                return

            try:
                self._role_store.apply_update(payload)
                self._active_role = self._role_store.get_current()
                logger.info(
                    "role_update: applied (agent_id=%s version=%s)",
                    self.agent_id,
                    self._active_role.version,
                )
            except RoleUpdateRejectedError as exc:
                logger.warning("role_update: rejected (agent_id=%s): %s", self.agent_id, exc)

        try:
            await self.backends.signaling.subscribe(
                subject_role_update(collective_id), _handle_role_update
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("role_update: subscription error: %s", exc)

    # ------------------------------------------------------------------
    # ROLE_ASSIGN subscription — worker-pool runtime promotion (D-001)
    # ------------------------------------------------------------------

    async def _subscribe_role_assign(self) -> None:
        """D-001 (PR-J) — subscribe to ROLE_ASSIGN signals.

        Only acts on payloads whose ``target_agent_id`` matches this
        agent and whose Ed25519 signature verifies against the
        arbiter's registered key.  On a pass the dormant worker
        promotes itself in place: builds a CognitiveCore for the new
        role, transitions DORMANT → REGISTERING → ACTIVE on the next
        heartbeat, and publishes a fresh REGISTER signal so the TUI
        observes the role change immediately.

        Subscription is universal (every agent gets it) — already-
        active workers simply find their ``target_agent_id`` filter
        rejects every inbound payload, so the subscription is a
        no-op for them.  Keeping it universal means an agent
        accidentally booted with the wrong role can still be re-
        targeted at runtime without a restart.
        """
        collective_id = self.config.agent.collective_id

        async def _handle_role_assign(msg: object) -> None:
            try:
                payload = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, TypeError):
                logger.warning("role_assign: invalid JSON payload")
                return

            target = str(payload.get("target_agent_id", ""))
            if target != self.agent_id:
                # Silently drop assignments meant for another worker.
                logger.debug(
                    "role_assign: dropped (target=%r != self=%r)",
                    target, self.agent_id,
                )
                return

            try:
                verify_key_b64 = self._resolve_role_assign_verify_key()
                verify_role_assign(payload, verify_key_b64=verify_key_b64)
            except RoleAssignRejectedError as exc:
                logger.warning(
                    "role_assign: rejected (agent_id=%s): %s",
                    self.agent_id, exc,
                )
                return

            try:
                self._promote_from_dormant(payload)
            except Exception:
                logger.exception(
                    "role_assign: promotion failed (agent_id=%s) — "
                    "agent stays in current state",
                    self.agent_id,
                )

        try:
            await self.backends.signaling.subscribe(
                subject_role_assign(collective_id), _handle_role_assign,
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("role_assign: subscription error: %s", exc)

    def _resolve_role_assign_verify_key(self) -> str:
        """Return the Base64-encoded Ed25519 verify key the arbiter
        signs ROLE_ASSIGN payloads with.

        Reuses the same key the role_store uses for ROLE_UPDATE
        verification (proposal 011) — there's exactly one signing
        identity per collective (the arbiter), so a separate key
        for ROLE_ASSIGN would just be a footgun.  Pulled lazily so
        a missing-key configuration surfaces as a clean
        :class:`RoleAssignRejectedError` rather than a startup
        crash for agents that never receive a ROLE_ASSIGN.
        """
        # Best-effort traversal — security.ed25519.verify_key is the
        # canonical home; older configs may carry it elsewhere.
        cfg = getattr(self, "config", None)
        if cfg is None:
            return ""
        security = getattr(cfg, "security", None)
        if security is None:
            return ""
        # ``security.arbiter_verify_key`` is where ACC_ARBITER_VERIFY_KEY lands
        # (acc.config env map) and what docs/worker_pool_setup.md tells the
        # operator to set.  This resolver only read the ed25519 block below,
        # so a worker configured as documented rejected every assignment with
        # "verify_key not configured" (found 2026-10-05).
        key = getattr(security, "arbiter_verify_key", "")
        if isinstance(key, str) and key.strip():
            return key.strip()
        ed = getattr(security, "ed25519", None)
        if ed is not None:
            key = getattr(ed, "verify_key", "") or getattr(ed, "verify_key_b64", "")
            if key:
                return str(key)
        # Fallback: look on the role_store's already-loaded config.
        rs_cfg = getattr(self._role_store, "_config", None) if hasattr(self, "_role_store") else None
        if rs_cfg is not None:
            sec = getattr(rs_cfg, "security", None)
            if sec is not None:
                ed = getattr(sec, "ed25519", None)
                if ed is not None:
                    key = (
                        getattr(ed, "verify_key", "")
                        or getattr(ed, "verify_key_b64", "")
                    )
                    if key:
                        return str(key)
        return ""

    def _maybe_promote_pending_pack(self) -> bool:
        """Pack-role boot-and-wait — self-promote once our package lands.

        A pack-role agent whose ``role.yaml`` was not resolvable at boot (no
        installed package, no in-tree definition) booted DORMANT with no
        CognitiveCore (``_dormant_pending_pack``).  Each heartbeat tick this
        re-polls the *real* role sources; the moment the role's package is
        installed (an ``AccPackageInstall`` lands its ``role.yaml``) it promotes
        DORMANT -> ACTIVE — reusing :meth:`_promote_from_dormant`, the exact
        transition a signed ROLE_ASSIGN takes — and builds the deferred
        CognitiveCore.  Returns True if it promoted this call; a cheap no-op
        (False) once promoted or while the package has not yet arrived.
        """
        if not getattr(self, "_dormant_pending_pack", False):
            return False
        resolved = self._role_store.try_resolve_real_role()
        if resolved is None:
            return False
        self._dormant_pending_pack = False
        self._promote_from_dormant(
            {
                "role_definition": resolved.model_dump(),
                "role": self.config.agent.role,
            }
        )
        logger.info(
            "agent: role %r package now installed — self-promoted "
            "DORMANT->ACTIVE",
            self.config.agent.role,
        )
        return True

    def _promote_from_dormant(self, payload: dict) -> None:
        """Promote this agent from DORMANT to its assigned role.

        Pre-condition: ``payload`` has already passed
        :func:`acc.role_assign.verify_role_assign`.

        Steps (in order):

        1. Build a ``RoleDefinitionConfig`` from
           ``payload["role_definition"]``.
        2. Plug the new role into ``self._active_role`` and update
           ``self.config.agent.role`` so subsequent code paths
           (heartbeat ``role`` field, TASK_ASSIGN filter, role-update
           handler) see the new identity.
        3. Build a CognitiveCore if one isn't already live.
        4. Set ``ACC_CLUSTER_ID`` / ``ACC_AGENT_PURPOSE`` on
           ``os.environ`` so the heartbeat picks them up (these env
           vars are read by PR-D's HEARTBEAT serialisation).
        5. Flip ``self.state`` to STATE_ACTIVE.

        Synchronous — does NOT publish.  The next heartbeat tick
        broadcasts the new role + state, and any TUI watcher (e.g.
        InfuseScreen's apply_snapshot) sees the promotion via the
        existing heartbeat path.
        """
        from acc.config import RoleDefinitionConfig  # noqa: PLC0415

        role_def_dict = payload.get("role_definition") or {}
        role_name = (
            role_def_dict.get("name")
            or role_def_dict.get("role")
            or self.config.agent.role
        )

        # 1. validate + load the new role definition.
        new_role = RoleDefinitionConfig.model_validate(role_def_dict)

        # 2. wire it in.
        self._active_role = new_role
        # config.agent.role is a Pydantic-validated string field; assign
        # via model_copy to keep validation invariants.
        try:
            self.config.agent.role = str(role_name) if role_name else "worker"
        except Exception:
            # If the underlying model is frozen, fall back to direct attr.
            object.__setattr__(self.config.agent, "role", str(role_name) if role_name else "worker")

        # 2b. B4 / O3-runtime (proposal 044) — re-resolve this role's model.
        # A dormant worker booted on the global ACC_LLM_* default; the B6
        # overlay only runs at boot from ACC_AGENT_ROLE, so without this a
        # promoted specialist keeps the default (3B) model and the routed work
        # the Assistant just handed it runs on the wrong LLM — defeating the
        # finished loop.  Done BEFORE the CognitiveCore is built so the new
        # core (step 3) picks up the swapped backend; re-promotion swaps the
        # live core's llm too.
        self._reresolve_role_model(self.config.agent.role)

        # 2c. `20261003-assistant-orchestrated-infusion` Phase 5 -- the role's
        # memory, not this container's.  Before the core is built, so the new
        # core (and the reflection loop, which reads self.backends.vector at
        # call time) write to the role's store.
        self._switch_to_role_memory(
            self.config.agent.role, str(payload.get("cluster_id", "") or ""),
        )

        # 3. build CognitiveCore if not present (dormant boot path).
        if self._cognitive_core is None:
            # The registries were built in __init__ -- for a pack-role agent
            # that is BEFORE its package exists, so they hold none of the
            # skills and MCP servers the pack ships. The package that just
            # supplied the role supplies those too, so re-discover them here,
            # while the core that will use them is still being built. Without
            # this the promoted agent knows its role advertises
            # `mortgage_ai_underwriter` and answers "that MCP server is not
            # found in the registry" (bb3, 2026-09-15).
            self._skill_registry = self._build_skill_registry()
            self._mcp_registry = self._build_mcp_registry()
            peer_collectives = list(self.config.agent.peer_collectives)
            hub_cid = self.config.agent.hub_collective_id
            if hub_cid and hub_cid not in peer_collectives:
                peer_collectives.append(hub_cid)
            self._cognitive_core = CognitiveCore(
                agent_id=self.agent_id,
                collective_id=self.config.agent.collective_id,
                llm=self.backends.llm,
                vector=self.backends.vector,
                redis_client=self._redis,
                role_label=self.config.agent.role,
                peer_collectives=peer_collectives,
                bridge_enabled=self.config.agent.bridge_enabled,
                hub_collective_id=self.config.agent.hub_collective_id,
                skill_registry=self._skill_registry,
                mcp_registry=self._mcp_registry,
            )
            # Proposal `20260531-role-proposal-assistant-action-loop` Phase 1 —
            # cognitive_core needs a NATS handle so the Assistant's
            # perception step can issue capability + roster requests.
            # Set right after construction so non-Assistant cores get
            # the same handle (harmless; gated by role check inside).
            self._cognitive_core._bus = self.backends.signaling
            # Personalization overlay (proposal ``agent-personalization-overlay``,
            # role-scoped per DRAFT §0) — load this role's user-editable
            # soul.md / AGENTS.md (+ local skills/ / mcp/ candidates) from its
            # role dir onto the core.  No overlay files → core untouched →
            # legacy prompt unchanged.
            self._apply_overlay(self._cognitive_core, self.config.agent.role)
            # Phase 5 -- a core built on the role's store reads the role's
            # episodes, whichever pool worker wrote them.
            if getattr(self, "_role_memory_path", ""):
                self._cognitive_core._shared_role_memory = True

        # 4. operator-supplied tags propagate via env so the heartbeat
        # carries them per PR-D.
        cluster_id = str(payload.get("cluster_id", ""))
        purpose = str(payload.get("purpose", ""))
        if cluster_id:
            os.environ["ACC_CLUSTER_ID"] = cluster_id
        if purpose:
            os.environ["ACC_AGENT_PURPOSE"] = purpose

        # 5. flip state — DORMANT → ACTIVE.
        self.state = STATE_ACTIVE
        logger.info(
            "role_assign: promoted (agent_id=%s new_role=%s cluster_id=%r purpose=%r)",
            self.agent_id, self.config.agent.role, cluster_id, purpose,
        )

    def _switch_to_role_memory(self, role: str, cluster_id: str = "") -> str:
        """Open the role-keyed vector store for a promoted worker (Phase 5).

        Returns the path now in use, or ``""`` when nothing changed: the
        feature is off (``ACC_ROLE_MEMORY=0``), the backend is not LanceDB
        (Milvus collections and turbovec are left as they are, and logged),
        or the store could not be opened -- in which case the worker keeps its
        own store rather than failing the promotion.
        """
        from acc.role_memory import role_memory_enabled, role_memory_path  # noqa: PLC0415

        if not role_memory_enabled() or not role or role == "dormant":
            return ""
        try:
            from acc.backends.vector_lancedb import LanceDBBackend  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return ""
        current = self.backends.vector
        if not isinstance(current, LanceDBBackend):
            logger.info(
                "role_memory: %s backend keeps per-worker memory (role-keyed memory "
                "is LanceDB only)", type(current).__name__,
            )
            return ""
        path = role_memory_path(getattr(current, "_path", ""), role, cluster_id)
        if path == getattr(current, "_path", None):
            return ""
        try:
            os.makedirs(path, exist_ok=True)
            role_store = LanceDBBackend(path)
        except Exception:  # noqa: BLE001 -- never fail a promotion over memory
            logger.exception("role_memory: could not open %s; keeping the worker's store", path)
            return ""
        self.backends.vector = role_store
        self._role_memory_path = path
        core = getattr(self, "_cognitive_core", None)
        if core is not None and hasattr(core, "_vector"):
            core._vector = role_store
            core._shared_role_memory = True
        logger.info("role_memory: %s now remembers as %r at %s", self.agent_id, role, path)
        return path

    def _reresolve_role_model(self, role: str) -> None:
        """Re-bind a (typically just-promoted) agent to its ``role_models``
        model and hot-swap the LLM backend (proposal 044, B4 / O3-runtime).

        Resolves the model with the locked precedence (collective override via
        ACC_AGENT_MODEL_ID > models.yaml role_models[role] > the global default
        already in env), overlays the resolved model's env, and rebuilds the
        LLM via the same ``load_config`` → ``build_llm_backend`` path
        ``config.reload`` uses.  No-op when the role is unmapped, the registry
        is empty, or the agent is already on the resolved model.  Best-effort:
        any failure logs and keeps the current backend."""
        try:
            from acc.models import (  # noqa: PLC0415
                model_env_for_id,
                resolve_role_model_id,
                role_models_apply,
            )
            if not role_models_apply():
                return  # operator path: the CR, not a registry, names the model
            override = (os.environ.get("ACC_AGENT_MODEL_ID") or "").strip()
            model_id = resolve_role_model_id(role, override_model_id=override)
            if not model_id:
                return  # unmapped → keep the global default
            env = model_env_for_id(model_id)
            if not env or all(os.environ.get(k) == v for k, v in env.items()):
                return  # unknown model_id, or already on it → nothing to do
            for k, v in env.items():
                os.environ[k] = v
            new_cfg = load_config(self._config_path)
            new_llm = wrap_for_role(
                build_llm_backend(new_cfg), new_cfg.agent.role, new_cfg
            )
            self.backends.llm = new_llm
            self.config = new_cfg
            try:
                self._cognitive_core.llm = new_llm  # live core (re-promotion)
            except AttributeError:
                pass  # core not built yet — step 3 will use the new backend
            logger.info(
                "role_assign: re-resolved model for role=%s → %s (%s)",
                role, model_id, ", ".join(sorted(env)),
            )
        except Exception:
            logger.exception(
                "role_assign: model re-resolve failed for role=%s "
                "(keeping current backend)", role,
            )

    # ------------------------------------------------------------------
    # Worker-pool reconcile — arbiter side (PR-M, J-2)
    # ------------------------------------------------------------------

    async def _subscribe_worker_reconcile(self) -> None:
        """Arbiter-only.  Track the roster from HEARTBEATs and run a
        worker-pool reconcile when a ``collective.reconcile`` trigger
        arrives.

        Non-arbiter agents return immediately — only the arbiter
        holds the signing key and owns the desired-state authority.

        The single subscription does double duty: it listens on the
        broad ``acc.<cid>.>`` wildcard is NOT used (too noisy);
        instead two narrow subscriptions are registered — one on
        HEARTBEAT (roster tracking) and one on the reconcile trigger.
        """
        if self.config.agent.role != "arbiter":
            return

        collective_id = self.config.agent.collective_id

        async def _track_heartbeat(msg: object) -> None:
            try:
                data = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, TypeError):
                return
            aid = str(data.get("agent_id", ""))
            if not aid:
                return
            from acc.worker_reconcile import RosterEntry  # noqa: PLC0415
            self._worker_roster[aid] = RosterEntry(
                agent_id=aid,
                role=str(data.get("role", "")),
                state=str(data.get("state", "")),
                cluster_id=str(data.get("cluster_id", "")),
            )

        async def _on_reconcile(msg: object) -> None:
            # collective.yaml stays authoritative for what it declares, but
            # a trigger that NAMES a role (an approved PROPOSE_SPAWN) is a
            # desired slot in its own right — the agent containers don't
            # mount collective.yaml, so nothing else could carry it here.
            try:
                data = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, TypeError):
                data = {}
            if isinstance(data, dict):
                self._absorb_reconcile_trigger(data)
            try:
                await self._run_worker_reconcile(
                    trigger=data if isinstance(data, dict) else None,
                )
            except Exception:
                logger.exception("worker_reconcile: run failed")

        # Proposal `20260531-role-proposal-assistant-action-loop` Phase 1 — the
        # arbiter is the canonical owner of "who's heartbeating right
        # now," so it serves the roster_snapshot RPC.  The Assistant
        # calls this on its perception step before every task.  Phase 4
        # will swap to push-broadcast for zero hot-path latency.
        async def _handle_roster_snapshot(msg: object) -> None:
            reply_to = getattr(msg, "reply", None) or getattr(msg, "reply_to", "")
            if not reply_to:
                logger.debug(
                    "roster_snapshot: no reply_inbox on request — discarding"
                )
                return
            roster_by_role: dict[str, list[str]] = {}
            for aid, entry in self._worker_roster.items():
                role = getattr(entry, "role", "") or ""
                if not role:
                    continue
                roster_by_role.setdefault(role, []).append(aid)
            for role in roster_by_role:
                roster_by_role[role].sort()
            payload = msgpack.packb({
                "roster": roster_by_role,
                "ts": time.time(),
            })
            try:
                await self.backends.signaling.publish(reply_to, payload)
            except Exception as exc:
                logger.warning("roster_snapshot: reply publish failed: %s", exc)

        try:
            await self.backends.signaling.subscribe(
                subject_heartbeat(collective_id), _track_heartbeat,
            )
            await self.backends.signaling.subscribe(
                subject_collective_reconcile(collective_id), _on_reconcile,
            )
            from acc.signals import subject_roster_snapshot  # noqa: PLC0415
            await self.backends.signaling.subscribe(
                subject_roster_snapshot(collective_id), _handle_roster_snapshot,
            )
            # `20261003-assistant-orchestrated-infusion` Phase 2 -- approved
            # lifecycle intents in, signed requests out; and when the broker
            # has started a pool worker, assign the waiting role onto it.
            from acc.signals import (  # noqa: PLC0415
                subject_assistant_proposal,
                subject_lifecycle_intent,
            )

            async def _on_lifecycle_intent(msg: object) -> None:
                try:
                    data = json.loads(_payload_bytes(msg))
                except (json.JSONDecodeError, TypeError):
                    return
                if isinstance(data, dict):
                    await self._handle_lifecycle_intent(data)

            async def _on_proposal_outcome(msg: object) -> None:
                try:
                    data = json.loads(_payload_bytes(msg))
                except (json.JSONDecodeError, TypeError):
                    return
                if (isinstance(data, dict)
                        and data.get("trigger") == "lifecycle_result"
                        and data.get("action") == "scale"
                        and data.get("ok")):
                    await self._run_worker_reconcile()

            await self.backends.signaling.subscribe(
                subject_lifecycle_intent(collective_id), _on_lifecycle_intent,
            )
            await self.backends.signaling.subscribe(
                subject_assistant_proposal(collective_id), _on_proposal_outcome,
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("worker_reconcile: subscription error: %s", exc)

    async def _handle_lifecycle_intent(self, intent: dict) -> None:
        """Validate an approved lifecycle intent, sign it, publish the request.

        `20261003-assistant-orchestrated-infusion` Phase 2.  The arbiter is
        the authority between "approved" and "done": it refuses an action
        outside the vocabulary or a role it cannot resolve, and signs the
        rest with the same key as ROLE_ASSIGN, so the broker obeys nothing
        the arbiter did not issue.  Every refusal is published on the task
        that asked -- never a log line only.
        """
        from acc.lifecycle import (  # noqa: PLC0415
            REASON_UNKNOWN_ROLE,
            LifecycleRefused,
            normalise_action,
            publish_lifecycle_result,
            sign_request,
        )
        from acc.signals import subject_lifecycle_request  # noqa: PLC0415

        cid = self.config.agent.collective_id
        role = str(intent.get("role") or "").strip()
        try:
            if not normalise_action(intent.get("action", "")):
                raise LifecycleRefused("unknown_action", repr(intent.get("action")))
            if not role or self._role_definition_for(role) is None:
                raise LifecycleRefused(REASON_UNKNOWN_ROLE, repr(role))
            request = sign_request(
                collective_id=cid,
                action=intent.get("action", ""),
                role=role,
                cluster_id=str(intent.get("cluster_id") or ""),
                proposal_id=str(intent.get("proposal_id") or ""),
                task_id=str(intent.get("task_id") or ""),
                approver_id=self.agent_id,
                private_key_b64=getattr(self.config.security, "arbiter_signing_key", ""),
            )
        except LifecycleRefused as exc:
            logger.warning("lifecycle: intent refused (%s) %s", exc.reason, intent)
            await publish_lifecycle_result(
                self.backends.signaling, cid, intent,
                ok=False, reason=exc.reason, detail=exc.detail, by="arbiter",
            )
            return
        await self.backends.signaling.publish(subject_lifecycle_request(cid), request)
        logger.info(
            "lifecycle: signed request %s action=%s role=%r",
            request["request_id"], request["action"], role,
        )

    async def _run_worker_reconcile(self, trigger: dict | None = None) -> None:
        """Diff ``collective.yaml`` against the roster; publish signed
        ROLE_ASSIGN for each dormant worker that should be promoted.

        Best-effort and idempotent — running twice is a no-op once
        the promoted workers report ACTIVE on their next heartbeat.

        1.5: when the run assigns or leaves something unmet, or when
        *trigger* names a role (an assistant proposal), publish a
        ``reconcile_result`` outcome so the Prompt pane can say what
        happened — ``unmet`` was a log line in the arbiter container.
        """
        from acc.worker_reconcile import (  # noqa: PLC0415
            build_role_assign_payloads,
            compute_assignments,
        )

        signing_key = getattr(
            self.config.security, "arbiter_signing_key", "",
        )
        if not signing_key:
            logger.warning(
                "worker_reconcile: no arbiter_signing_key configured — "
                "cannot sign ROLE_ASSIGN; workers stay dormant",
            )
            # Say so to whoever asked.  Returning silently left the assistant
            # believing its spawn had worked: it routed the task to a role no
            # agent held, and the operator saw nothing (2026-10-03).
            from acc.worker_reconcile import (  # noqa: PLC0415
                REASON_NO_SIGNING_KEY,
                ReconcileResult,
            )
            role = str((trigger or {}).get("role") or "").strip()
            await self._publish_reconcile_result(
                ReconcileResult(unmet=[role] if role else []),
                trigger,
                reason=REASON_NO_SIGNING_KEY,
            )
            return

        spec = self._merge_proposed_agents(self._load_collective_spec())
        if spec is None:
            logger.info("worker_reconcile: no collective.yaml — nothing to do")
            return

        roster = list(self._worker_roster.values())
        result = compute_assignments(spec, roster)
        logger.info(
            "worker_reconcile: %d desired, %d already active, "
            "%d assigning, %d unmet",
            len(result.assignments) + result.already_satisfied + len(result.unmet),
            result.already_satisfied,
            len(result.assignments),
            len(result.unmet),
        )
        await self._publish_reconcile_result(result, trigger)
        if not result.assignments:
            return

        payloads = build_role_assign_payloads(
            result.assignments,
            approver_id=self.agent_id,
            private_key_b64=signing_key,
            role_definition_for=self._role_definition_for,
        )
        for payload in payloads:
            try:
                await self.backends.signaling.publish(
                    subject_role_assign(self.config.agent.collective_id),
                    payload,
                )
            except Exception:
                logger.exception(
                    "worker_reconcile: publish ROLE_ASSIGN failed for %s",
                    payload.get("target_agent_id"),
                )

    async def _publish_reconcile_result(
        self, result, trigger: dict | None, *, reason: str = "",
    ) -> None:
        """Best-effort ``reconcile_result`` outcome (1.5).  Silent for a bare
        manual nudge that had nothing to do.

        ``reason`` names why nothing could be assigned when the cause is not
        pool exhaustion (``acc.worker_reconcile.REASON_NO_SIGNING_KEY``); ``""`` keeps the old
        meaning of ``unmet``: no free dormant worker."""
        named_role = bool(trigger and str(trigger.get("role") or "").strip())
        if not (result.assignments or result.unmet or named_role):
            return
        try:
            from acc.signals import subject_assistant_proposal  # noqa: PLC0415
            await self.backends.signaling.publish(
                subject_assistant_proposal(self.config.agent.collective_id),
                {
                    "signal_type": "ASSISTANT_PROPOSAL_OUTCOME",
                    "trigger": "reconcile_result",
                    "proposal_id": str((trigger or {}).get("proposal_id") or ""),
                    "task_id": str((trigger or {}).get("task_id") or ""),
                    "role": str((trigger or {}).get("role") or ""),
                    "reason": reason,
                    "assigned": [
                        {"role": a.role, "target_agent_id": a.target_agent_id,
                         "cluster_id": a.cluster_id}
                        for a in result.assignments
                    ],
                    "unmet": list(result.unmet),
                    "already_active": int(result.already_satisfied),
                    "ts": time.time(),
                },
            )
        except Exception:
            logger.debug("worker_reconcile: result notice publish failed", exc_info=True)

    def _absorb_reconcile_trigger(self, data: dict) -> None:
        """Record the desired slot a ``collective.reconcile`` trigger names.

        ``_dispatch_spawn`` publishes ``{"trigger": "assistant_proposal",
        "role": ..., "cluster_id": ...}`` once per approved (or AUTO)
        PROPOSE_SPAWN — the exactly-once claim upstream means one
        approval bumps the slot once.  A bare ``{}`` nudge (the runbook's
        manual re-trigger) records nothing.
        """
        role = str(data.get("role") or "").strip()
        if not role:
            return
        cluster_id = str(data.get("cluster_id") or "").strip()
        key = (role, cluster_id)
        self._proposed_agents[key] = self._proposed_agents.get(key, 0) + 1
        logger.info(
            "worker_reconcile: trigger names role=%r cluster=%r — "
            "desired replicas now %d", role, cluster_id,
            self._proposed_agents[key],
        )

    def _merge_proposed_agents(self, spec):
        """Return *spec* with the trigger-named slots appended (a fresh
        spec when there is no collective.yaml but slots were proposed)."""
        if not self._proposed_agents:
            return spec
        from acc.collective import AgentSpec, CollectiveSpec  # noqa: PLC0415
        extra = [
            AgentSpec(role=role, cluster_id=cluster_id or None, replicas=n)
            for (role, cluster_id), n in self._proposed_agents.items()
        ]
        if spec is None:
            return CollectiveSpec(
                collective_id=self.config.agent.collective_id, agents=extra,
            )
        return spec.model_copy(update={"agents": list(spec.agents) + extra})

    def _load_collective_spec(self):
        """Load ``collective.yaml`` from the resolved path; None on any
        failure (absent file, parse error)."""
        try:
            from acc.collective import load_collective  # noqa: PLC0415
            import os as _os  # noqa: PLC0415
            from pathlib import Path  # noqa: PLC0415
            explicit = _os.environ.get("ACC_COLLECTIVE_PATH", "").strip()
            candidates = [
                Path(explicit) if explicit else None,
                Path("/app/collective.yaml"),
                Path("collective.yaml"),
            ]
            for c in candidates:
                if c is not None and c.is_file():
                    return load_collective(c)
        except Exception:
            logger.debug("worker_reconcile: collective.yaml load failed", exc_info=True)
        return None

    def _apply_overlay(self, core, role_label: str) -> None:
        """Load this role's personalization overlay onto *core* (role-scoped, §0/§0.5).

        Reads the user-editable ``soul.md`` / ``AGENTS.md`` from the role's own
        directory (``<roles-root>/<role-label>/``), plus a ``collective.md``
        beside ``collective.yaml`` in the CWD when present, and discovers any
        role-local ``skills/`` / ``mcp/`` def ids.  Sets ``core._overlay`` (the
        parsed sources) + ``core._overlay_local_skills`` / ``_overlay_local_mcps``
        (local capability candidates) + ``core._overlay_allow_unsigned``.

        ``_overlay_allow_unsigned`` gates whether a *user-added* (out-of-envelope)
        local def may be granted for this one agent.  It is **operator-explicit,
        off by default**, sourced from ``ACC_OVERLAY_ALLOW_UNSIGNED`` **and** hard-
        gated to ``dev`` operator mode (``ACC_OPERATOR_MODE``) — granting an
        unsigned capability is at least as privileged as a filesystem-mutating
        INFUSE, which ``assistant_proposal`` already restricts to ``dev``, so the
        env flag alone never grants in prod.  When the flag is set but ignored
        because the mode isn't ``dev`` we WARN; when it is honoured with local
        defs present we emit an audit log line.

        Never raises — overlays are optional and must not break agent boot.  When
        no overlay files / local defs exist, *core* is left untouched (legacy
        prompt).
        """
        try:
            import os as _os  # noqa: PLC0415
            from pathlib import Path as _Path  # noqa: PLC0415

            from acc.overlay import (  # noqa: PLC0415
                discover_local_capabilities,
                load_overlay_sources,
            )
            from acc.tui.path_resolution import (  # noqa: PLC0415
                resolve_manifest_root,
            )

            roles_root = _Path(str(resolve_manifest_root("ACC_ROLES_ROOT", "roles")))
            role_dir = roles_root / role_label
            cwd = _Path.cwd()
            # `20260906-acc-instance` -- an instance's cells get their overlay
            # dir from the environment; the cwd convention stays the fallback.
            env_dir = os.environ.get("ACC_COLLECTIVE_DIR", "").strip()
            if env_dir and (_Path(env_dir) / "collective.md").is_file():
                collective_dir = _Path(env_dir)
            else:
                collective_dir = cwd if (cwd / "collective.md").is_file() else None

            sources = load_overlay_sources(role_dir, collective_dir=collective_dir)
            local_skills, local_mcps = discover_local_capabilities(role_dir)
            if not sources and not local_skills and not local_mcps:
                return  # no overlay → leave the core (and the prompt) unchanged

            env_allow_unsigned = _os.environ.get(
                "ACC_OVERLAY_ALLOW_UNSIGNED", ""
            ).strip().lower() in ("1", "true", "yes")
            # Hard prod-guard: granting an UNSIGNED, out-of-envelope capability is
            # at least as privileged as a filesystem-mutating INFUSE, which the
            # security floor (``assistant_proposal._operator_mode_env``) restricts
            # to ``dev``.  The env flag alone must never grant in prod.
            try:
                from acc.assistant_proposal import (  # noqa: PLC0415
                    _operator_mode_env,
                )
                operator_mode = _operator_mode_env()
            except Exception:  # default to the safe (prod) posture if unreadable
                operator_mode = "prod"
            allow_unsigned = env_allow_unsigned and operator_mode == "dev"

            core._overlay = sources or None
            core._overlay_local_skills = tuple(local_skills)
            core._overlay_local_mcps = tuple(local_mcps)
            core._overlay_allow_unsigned = allow_unsigned

            if sources:
                logger.info(
                    "overlay: loaded %s for role %r",
                    [s.layer for s in sources], role_label,
                )
            if env_allow_unsigned and not allow_unsigned and (local_skills or local_mcps):
                logger.warning(
                    "overlay: ACC_OVERLAY_ALLOW_UNSIGNED is set but IGNORED for "
                    "role %r — operator mode is %r, not 'dev'; unsigned local "
                    "capabilities are NOT granted in prod (skills=%s mcps=%s).",
                    role_label, operator_mode,
                    list(local_skills), list(local_mcps),
                )
            elif allow_unsigned and (local_skills or local_mcps):
                logger.warning(
                    "overlay: ACC_OVERLAY_ALLOW_UNSIGNED is honoured (operator "
                    "mode=dev) — role %r may grant local UNSIGNED capabilities "
                    "(skills=%s mcps=%s); operator-gated + audited.",
                    role_label, list(local_skills), list(local_mcps),
                )
        except Exception:
            logger.debug(
                "overlay: load failed for role %r", role_label, exc_info=True
            )

    def _overlay_summary(self) -> dict:
        """Compact overlay view for the HEARTBEAT (proposal agent-personalization-overlay).

        Resolves this agent's overlay (the core's loaded sources + local-cap
        candidates, against the active role) into a small dict the TUI's
        Compliance "Role Overlay Profiles" panel renders:
        ``{user_profile, enabled: [skill_id], dropped: int, local_grants: [id],
        layers: [filename]}``.  ``{}`` when there is no overlay (the common
        case) or on any error — never breaks the heartbeat.
        """
        core = getattr(self, "_cognitive_core", None)
        role = getattr(self, "_active_role", None)
        sources = getattr(core, "_overlay", None) if core is not None else None
        if not sources or role is None:
            return {}
        try:
            from acc.overlay import (  # noqa: PLC0415
                LAYER_AGENTS,
                LAYER_COLLECTIVE,
                LAYER_SOUL,
                resolve_overlay,
            )

            prof = resolve_overlay(
                role,
                sources,
                local_skills=getattr(core, "_overlay_local_skills", ()),
                local_mcps=getattr(core, "_overlay_local_mcps", ()),
                allow_unsigned=getattr(core, "_overlay_allow_unsigned", False),
            )
            overlay_layers = {LAYER_COLLECTIVE, LAYER_AGENTS, LAYER_SOUL}
            enabled = [
                sid for sid, src in prof.provenance.items()
                if src in overlay_layers
            ]
            return {
                "user_profile": prof.user_profile,
                "enabled": enabled,
                "dropped": len(prof.dropped),
                "local_grants": (
                    prof.local_grant_skill_ids() + prof.local_grant_mcp_ids()
                ),
                "layers": list(prof.layers),
            }
        except Exception:
            logger.debug("overlay: heartbeat summary failed", exc_info=True)
            return {}

    def _role_definition_for(self, role_name: str) -> dict | None:
        """Resolve a role definition dict for the reconcile signer.

        Loads ``roles/<role_name>/role.yaml`` via RoleLoader and
        returns its ``model_dump()``.  None when the role can't be
        loaded — the signer skips that assignment.
        """
        try:
            from acc.role_loader import RoleLoader  # noqa: PLC0415
            import os as _os  # noqa: PLC0415
            roots = _os.environ.get("ACC_ROLES_ROOT", "roles")
            role_def = RoleLoader(roots, role_name).load()
            if role_def is None:
                return None
            return role_def.model_dump()
        except Exception:
            logger.debug(
                "worker_reconcile: role load failed for %r", role_name,
                exc_info=True,
            )
            return None

    # ------------------------------------------------------------------
    # config.reload subscription — TUI write-back hot-swap
    # ------------------------------------------------------------------

    def _llm_info(self) -> dict:
        """Return the live LLM-backend snapshot for the HEARTBEAT payload.

        Picks the right field per backend so the TUI's LIVE BACKENDS
        table shows a meaningful value regardless of which backend
        Pydantic-config slot is populated (legacy ollama / vllm /
        anthropic versus the universal model/base_url).  `health` is
        currently a placeholder "ok"; `p50_latency_ms` is 0.0 until
        per-call telemetry lands.  The columns turn into informative
        cells the moment this method ships — better than dashes.
        """
        llm = self.config.llm
        return {
            "backend": llm.backend,
            "model": (llm.model
                      or llm.anthropic_model
                      or llm.ollama_model
                      or ""),
            "base_url": (llm.base_url
                         or llm.vllm_inference_url
                         or llm.ollama_base_url
                         or llm.llama_stack_url
                         or ""),
            "health": "ok",
            "p50_latency_ms": 0.0,
        }

    # Hot-swap-safe env keys.  Anything outside this set is logged
    # and ignored on a `config.reload` — operator must restart agents
    # to apply NATS_URL / NKey / SPIFFE / collective_id changes.
    _CONFIG_RELOAD_HOT_KEYS = frozenset({
        "ACC_LLM_BACKEND",
        "ACC_LLM_MODEL",
        "ACC_LLM_BASE_URL",
        "ACC_LLM_TIMEOUT_S",
        "ACC_LLM_MAX_RETRIES",
        "ACC_LLM_API_KEY_ENV",
    })

    async def _on_config_reload(self, msg: object) -> None:
        """Handle one `config.reload` NATS message.

        Extracted as a method (not a closure) so unit tests can call
        it directly with a stub message.  Updates `os.environ`,
        re-reads the config, rebuilds ONLY the LLM backend, and
        atomically swaps the agent's references.  Never raises —
        any failure logs and keeps the old backend live.
        """
        import os  # noqa: PLC0415

        try:
            payload = json.loads(_payload_bytes(msg))
        except json.JSONDecodeError:
            logger.warning("config.reload: invalid JSON payload")
            return
        changes = payload.get("changes") or {}
        if not isinstance(changes, dict) or not changes:
            logger.warning("config.reload: empty / non-dict changes")
            return

        applied: dict[str, str] = {}
        for key, value in changes.items():
            if key in self._CONFIG_RELOAD_HOT_KEYS and value is not None:
                os.environ[key] = str(value)
                applied[key] = str(value)
        if not applied:
            logger.info(
                "config.reload: nothing hot-swappable in payload (got %s)",
                sorted(changes.keys()),
            )
            return

        # B6 (proposal 044) — re-assert the role→model overlay UNLESS this
        # reload explicitly changed an LLM model key.  An explicit operator
        # hot-swap (e.g. push ACC_LLM_MODEL via config.reload) wins for this
        # reload; otherwise a freshly-edited models.yaml ``role_models`` takes
        # effect here too.
        _MODEL_KEYS = {
            "ACC_LLM_BACKEND", "ACC_LLM_MODEL", "ACC_LLM_BASE_URL",
            "ACC_LLM_API_KEY_ENV", "ACC_ANTHROPIC_MODEL",
            "ACC_OLLAMA_MODEL", "ACC_OLLAMA_BASE_URL",
        }
        if not (set(applied) & _MODEL_KEYS):
            try:
                from acc.models import apply_role_model_env  # noqa: PLC0415
                apply_role_model_env()
            except Exception:
                logger.debug(
                    "config.reload: role→model overlay skipped", exc_info=True
                )

        # Rebuild only the LLM backend.  load_config() re-reads the
        # YAML and re-applies the env overlay so the result reflects
        # what's now in os.environ.
        try:
            new_cfg = load_config(self._config_path)
            new_llm = build_llm_backend(new_cfg)
        except Exception:
            logger.exception(
                "config.reload: failed to rebuild LLM (keeping old)"
            )
            return

        # Atomic swap.  In-flight LLM calls finish on the old client;
        # new calls hit the new one.
        old_llm = self.backends.llm
        self.backends.llm = new_llm
        self.config = new_cfg
        try:
            self._cognitive_core.llm = new_llm
        except AttributeError:
            pass

        logger.info(
            "config.reload: swapped LLM backend backend=%s model=%s "
            "base_url=%s (operator=%s)",
            new_cfg.llm.backend,
            getattr(new_cfg.llm, "model", "") or
                getattr(new_cfg.llm, "anthropic_model", ""),
            getattr(new_cfg.llm, "base_url", "") or
                getattr(new_cfg.llm, "vllm_inference_url", ""),
            payload.get("operator", "unknown"),
        )

        # Best-effort cleanup of the old backend if it exposes a
        # close()/aclose() hook.  Never raise.
        for hook in ("aclose", "close"):
            fn = getattr(old_llm, hook, None)
            if fn is None:
                continue
            try:
                result = fn()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.debug("config.reload: old LLM %s() failed", hook,
                             exc_info=True)
            break

        # The next HEARTBEAT tick (default 30s) carries the new
        # `llm_backend` dict, so the TUI's LIVE BACKENDS table reflects
        # the swap on the next interval.  A faster kick is future-work
        # (proposal acc-config-simplify §B.5).

    async def _subscribe_config_reload(self) -> None:
        """Subscribe to ``acc.<cid>.config.reload`` and hot-swap LLM.

        The TUI Configuration screen publishes this signal when the
        operator edits one of the four hot-swappable LLM knobs
        (`ACC_LLM_BACKEND`, `ACC_LLM_MODEL`, `ACC_LLM_BASE_URL`,
        `ACC_LLM_TIMEOUT_S`).
        """
        collective_id = self.config.agent.collective_id
        try:
            await self.backends.signaling.subscribe(
                subject_config_reload(collective_id), self._on_config_reload
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("config.reload: subscription error: %s", exc)

    # ------------------------------------------------------------------
    # CENTROID_UPDATE subscription (ACC-11)
    # ------------------------------------------------------------------

    async def _subscribe_centroid_updates(self) -> None:
        """Subscribe to CENTROID_UPDATE and cache the domain centroid (ACC-11).

        When the arbiter broadcasts a ``CENTROID_UPDATE`` that includes a
        ``domain_centroid_vector``, the agent caches it locally and updates the
        ``CognitiveCore`` so the next task uses the fresh domain centroid for
        ``domain_drift_score`` computation.

        Non-PARACRINE signal — no receptor filtering needed (ENDOCRINE mode).
        """
        from acc.signals import subject_centroid_update  # noqa: PLC0415
        collective_id = self.config.agent.collective_id

        async def _handle_centroid_update(msg: object) -> None:
            try:
                payload = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                logger.warning("centroid_update: invalid JSON payload")
                return

            domain_vector = payload.get("domain_centroid_vector")
            if domain_vector and isinstance(domain_vector, list):
                self._domain_centroid = domain_vector
                if self._cognitive_core is not None:
                    self._cognitive_core.set_domain_centroid(domain_vector)
                logger.debug(
                    "centroid_update: cached domain_centroid for domain='%s' "
                    "(agent_id=%s dim=%d)",
                    payload.get("domain_id", ""),
                    self.agent_id,
                    len(domain_vector),
                )

        try:
            await self.backends.signaling.subscribe(
                subject_centroid_update(collective_id), _handle_centroid_update
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("centroid_update: subscription error: %s", exc)

    # ------------------------------------------------------------------
    # ACC-12 OVERSIGHT_DECISION subscription (arbiter only)
    # ------------------------------------------------------------------

    async def _subscribe_oversight_decisions(self) -> None:
        """Receive operator approve/reject decisions and submit requests.

        Two NATS subjects fan into this loop on the arbiter:

        * ``acc.{cid}.oversight.{oversight_id}`` — OVERSIGHT_DECISION
          (approve/reject) emitted by the TUI Compliance screen or by
          ``acc-cli oversight approve|reject``.
        * ``acc.{cid}.oversight.submit`` — OVERSIGHT_SUBMIT emitted by
          ``acc-cli oversight submit`` to inject synthetic items for
          demos and integration testing.

        NOTE: despite the section header, this is NOT arbiter-only.  As
        of Phase 4.5 every agent is given a ``_oversight_queue`` (the
        CRITICAL-capability gate fires on whichever agent the LLM runs
        on), so the ``is None`` guard below never trips and EVERY agent
        subscribes.  That is deliberate — each agent must learn the
        outcome of items it submitted — but it means a single approval
        reaches N agents, so any side effect triggered from here has to
        be claimed exactly once.  See the claim in
        ``_maybe_dispatch_assistant_proposal``.

        Unknown payloads are logged at WARNING and dropped.
        """
        if self._oversight_queue is None:
            return
        from acc.signals import subject_oversight_decision_all  # noqa: PLC0415
        collective_id = self.config.agent.collective_id
        submit_subject = f"acc.{collective_id}.oversight.submit"

        async def _handle_decision(msg: object) -> None:
            try:
                payload = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                logger.warning("oversight: invalid JSON payload")
                return
            if payload.get("signal_type") == "MISSION_CONTROL":
                await self._handle_mission_control(payload)
                return

            oversight_id = payload.get("oversight_id", "")
            decision = (payload.get("decision") or "").upper()
            approver = payload.get("approver_id", "tui:anonymous")
            approver_tier = str(payload.get("approver_tier", "") or "")
            reason = payload.get("reason", "")
            # `20260911-question-envelope` -- the option chosen on a row that
            # asked a question; the queue refuses one that does not fit.
            answer = str(payload.get("answer", "") or "")
            answer_kw = {"answer": answer} if answer else {}

            if not oversight_id:
                logger.warning("oversight: decision payload missing oversight_id")
                return

            queue = self._oversight_queue  # already not None here
            assert queue is not None
            try:
                if decision == "APPROVE":
                    # `reason` on an APPROVE is the operator's note from the
                    # acc-prompt panel; it is kept on their approval record so a
                    # two-approver row carries a reason per signature.
                    if not await queue.approve(
                        oversight_id, approver, approver_tier, note=reason, **answer_kw,
                    ):
                        # Refused, or still waiting for another approver: the
                        # row was already decided the other way (or expired /
                        # not found), or it asks for more distinct operators
                        # than have approved.  Nothing may be dispatched on the
                        # strength of a late, conflicting or partial approval.
                        return
                    # Proposal 20260530-role-proposal-assistant-agent-of-agents
                    # Phase 2b — if this oversight item originated as
                    # an Assistant proposal, load the cached payload
                    # and dispatch the underlying mutation.
                    approvals: list[dict] = []
                    try:
                        row = await queue._load(oversight_id)
                        approvals = list(getattr(row, "approvals", None) or [])
                    except Exception:  # noqa: BLE001
                        logger.debug("oversight: approvals lookup failed", exc_info=True)
                    await self._maybe_dispatch_assistant_proposal(
                        collective_id, oversight_id, approver,
                        approver_tier=approver_tier, approvals=approvals,
                        answer=answer,
                    )
                elif decision == "DELEGATE":
                    # `20260925-decisions-that-wait-and-move` (UX-06) -- the
                    # row stays PENDING; only who is asked to look changes.
                    ts = payload.get("ts")
                    await queue.delegate(
                        oversight_id, approver, approver_tier,
                        str(payload.get("delegate_to", "") or ""), note=reason,
                        ts_ms=int(float(ts) * 1000) if isinstance(ts, (int, float)) else 0,
                    )
                    return
                elif decision == "REJECT":
                    if not await queue.reject(oversight_id, approver, reason, **answer_kw):
                        return
                    # Reject path — drop the cached proposal so it
                    # can't be re-dispatched on a future request with
                    # a stale oversight_id.
                    await self._discard_assistant_proposal_cache(
                        collective_id, oversight_id,
                    )
                else:
                    logger.warning("oversight: unknown decision %r", decision)
                    return
            except Exception:
                logger.exception("oversight: queue.%s failed", decision.lower())

        async def _handle_submit(msg: object) -> None:
            """Enqueue a new pending item from an OVERSIGHT_SUBMIT request."""
            try:
                payload = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                logger.warning("oversight: invalid SUBMIT payload")
                return

            queue = self._oversight_queue
            assert queue is not None
            # Every agent receives this event; enqueue ONE row under the
            # publisher's id (or the same derived id on every agent), not one
            # per agent.  A row that is already there is left as it is.
            from acc.oversight import synthetic_oversight_id  # noqa: PLC0415
            shared_id = synthetic_oversight_id(payload)
            try:
                if await queue._load(shared_id) is not None:
                    logger.debug("oversight: OVERSIGHT_SUBMIT %s already enqueued", shared_id)
                    return
                oid = await queue.submit(
                    task_id=str(payload.get("task_id", "")),
                    risk_level=str(payload.get("risk_level", "HIGH")),
                    summary=str(payload.get("summary", "")),
                    role_id=str(payload.get("role_id", "external")),
                    oversight_id=shared_id,
                )
                logger.info("oversight: enqueued via OVERSIGHT_SUBMIT → %s", oid)
            except Exception:
                logger.exception("oversight: submit failed")

        try:
            await self.backends.signaling.subscribe(
                subject_oversight_decision_all(collective_id),
                _handle_decision,
            )
            await self.backends.signaling.subscribe(
                submit_subject,
                _handle_submit,
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("oversight: subscription error: %s", exc)

    # ------------------------------------------------------------------
    # ACC-10 PLAN subscriptions (arbiter only)
    # ------------------------------------------------------------------

    async def _subscribe_plan_submit(self) -> None:
        """Receive PLAN submissions and hand them to the executor.

        Subject: ``acc.{cid}.plan.submit``.  The CLI / TUI / external
        orchestrator publishes a PLAN payload here; the arbiter calls
        :meth:`acc.plan.PlanExecutor.register_plan` which dispatches
        the first batch of TASK_ASSIGNs and re-broadcasts the PLAN
        with ``step_progress`` filled in.

        Non-arbiter roles return immediately — their ``_plan_executor``
        is ``None``.
        """
        if self._plan_executor is None:
            return
        from acc.signals import subject_plan_submit  # noqa: PLC0415
        collective_id = self.config.agent.collective_id

        async def _handle_submit(msg: object) -> None:
            try:
                payload = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                logger.warning("plan: invalid SUBMIT JSON payload")
                return
            executor = self._plan_executor
            assert executor is not None
            await executor.register_plan(payload)

        # `20260903-work-board-tui` -- a human's cancel / retry / reassign of
        # one step, from the Board (TUI or WebGUI).
        async def _handle_control(msg: object) -> None:
            try:
                payload = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                logger.warning("plan: invalid PLAN_STEP_CONTROL JSON payload")
                return
            executor = self._plan_executor
            assert executor is not None
            await executor.on_step_control(payload)

        try:
            from acc.signals import subject_plan_control  # noqa: PLC0415
            await self.backends.signaling.subscribe(
                subject_plan_submit(collective_id),
                _handle_submit,
            )
            await self.backends.signaling.subscribe(
                subject_plan_control(collective_id),
                _handle_control,
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("plan: submit subscription error: %s", exc)

    async def _subscribe_plan_task_completes(self) -> None:
        """Track TASK_COMPLETE messages relevant to active plans.

        Runs alongside the per-agent ``_task_loop`` (which subscribes to
        the sibling ``acc.{cid}.task.assign`` subject for its own role's
        TASK_ASSIGN handling — proposal 013 PR-1 split the two).  We
        filter strictly on ``signal_type == "TASK_COMPLETE"`` and let
        the executor's ``_task_index`` reject anything that is not one
        of our plan's tasks — so this loop is a no-op for tasks the
        arbiter did not orchestrate.
        """
        if self._plan_executor is None:
            return
        collective_id = self.config.agent.collective_id

        async def _handle_complete(msg: object) -> None:
            try:
                payload = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                return
            if payload.get("signal_type") != SIG_TASK_COMPLETE:
                return
            executor = self._plan_executor
            assert executor is not None
            await executor.on_task_complete(payload)

        try:
            await self.backends.signaling.subscribe(
                subject_task_complete(collective_id),
                _handle_complete,
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("plan: task_complete subscription error: %s", exc)

    async def _subscribe_kernel_events(self) -> None:
        """Subscribe to KERNEL_EVENT signals and feed those about this
        pod into the CognitiveCore's kernel-event buffer (proposal 015).

        The runtime-evidence bridge publishes kernel evidence for every
        agent pod in the collective on ``acc.{cid}.kernel``; each agent
        keeps only events whose ``pod_uid`` matches its own (from the
        downward-API ``ACC_POD_UID`` env).  A no-op when there is no
        CognitiveCore — the same guard the task loop uses.
        """
        if self._cognitive_core is None:
            return
        collective_id = self.config.agent.collective_id
        own_pod_uid = os.environ.get("ACC_POD_UID", "").strip()

        async def _handle_kernel(msg: object) -> None:
            try:
                payload = json.loads(_payload_bytes(msg))
            except json.JSONDecodeError:
                return
            # Keep only events about this pod.  When ACC_POD_UID is
            # unset (standalone / dev — one pod) accept everything.
            if own_pod_uid and payload.get("pod_uid") != own_pod_uid:
                return
            try:
                self._cognitive_core.record_kernel_event(payload)  # type: ignore[union-attr]
            except Exception:
                logger.exception("kernel: failed to record KERNEL_EVENT")

        try:
            await self.backends.signaling.subscribe(
                subject_kernel(collective_id),
                _handle_kernel,
            )
            await self._stop_event.wait()
        except Exception as exc:
            logger.error("kernel: subscription error: %s", exc)

    # ------------------------------------------------------------------
    # Main lifecycle (Phase 4e)
    # ------------------------------------------------------------------

    async def _run_reflection_once(self) -> None:
        """PR-MEM2 — one out-of-band reflection pass: consolidate recent
        episodes into durable memory notes, persist them to the
        ``memory_notes`` table, and refresh the role's Redis hot-cache.

        Best-effort: gated on the role's ``memory_reflection`` flag +
        a live CognitiveCore; any failure is logged, never raised — this
        runs off the task hot path and must not disturb it.
        """
        core = self._cognitive_core
        role = getattr(self, "_active_role", None)
        if core is None or role is None:
            return
        if not getattr(role, "memory_reflection", False):
            return
        try:
            from acc.memory_reflection import (  # noqa: PLC0415
                consolidate, persist_notes, write_hot_cache,
            )
            from acc.prompt_record import source as _prompt_source  # noqa: PLC0415

            episodes = core.recent_episodes()
            if not episodes:
                return
            # DS-01 — this loop runs out-of-band on the SAME backend object
            # the task loop uses.  Tagging the call path keeps its prompts out
            # of whichever task happens to write an audit record next.
            with _prompt_source("memory_reflection"):
                notes = await consolidate(
                    self.agent_id,
                    self.config.agent.role,
                    episodes,
                    self.backends.llm,
                )
            if not notes:
                return
            persist_notes(notes, self.backends.vector)
            write_hot_cache(
                self._redis,
                self.config.agent.collective_id,
                self.config.agent.role,
                notes,
            )
            logger.info(
                "reflection: wrote %d memory note(s) for role=%s",
                len(notes), self.config.agent.role,
            )
            # `20260923-lessons-that-travel` -- the ledger row per note
            # (Phase 2), and tell the collective (Phase 1).
            self._record_notes(notes)
            await self._publish_lessons(notes)
        except Exception:
            logger.exception("reflection: pass failed (non-fatal)")

    # ------------------------------------------------------------------
    # `20260923-lessons-that-travel` -- lessons on the wire
    # ------------------------------------------------------------------

    @staticmethod
    def _peer_lessons_enabled() -> bool:
        return os.environ.get("ACC_PEER_LESSONS", "1").strip().lower() not in ("0", "false", "no", "off")

    def _lessons_journal_id(self) -> str:
        """The tracelog session a lesson crossing this agent is recorded in.
        Lessons arrive between tasks, so they get the agent's own journal
        rather than a task's session."""
        return f"lessons-{self.agent_id}"

    def _lesson_domain_tag(self) -> str:
        """The ligand a lesson this agent publishes carries: its role's
        ``domain_id`` when one is assigned, else universal."""
        role = getattr(self, "_active_role", None)
        return str(getattr(role, "domain_id", "") or "").strip()

    async def _send_notes_to_assistant(self, block: dict, notes: list[str], data: dict) -> int:
        """Phase 4 -- a specialist's notes, as lessons meant for exactly the
        assistant that handed it the task (``target_agent_id``), so they reach
        its memory under the specialist's attribution.  Best-effort.

        Each lesson takes the scope and the ceiling of the task the notes
        were written for (*data*).  A hand-off that names no requester is
        unattributed, so its notes stay in ``local``; a carried one (a compat
        task, an evaluation run) keeps its notes in the requester's scope,
        where the review turn reads them and the assistant adopts them."""
        if not self._peer_lessons_enabled():
            return 0
        try:
            from acc.identity import ceiling_of as _ceiling_of  # noqa: PLC0415
            from acc.lessons import Lesson  # noqa: PLC0415
            from acc.memory_scope import scope_key as _scope_key  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return 0
        cid = self.config.agent.collective_id
        sent = 0
        for note in notes:
            try:
                lesson = Lesson(
                    collective_id=cid,
                    from_agent=self.agent_id,
                    role_label=self.config.agent.role,
                    kind="note",
                    scope=_scope_key(data),
                    ceiling=_ceiling_of(data),
                    trigger=f"hand-off {str(block.get('id', ''))[:8]} from {block.get('origin_agent', '')}",
                    summary=note,
                    target_agent_id=str(block.get("origin_agent") or ""),
                )
                body = lesson.model_dump()
                await self.backends.signaling.publish(
                    # Empty domain_tag = every receptor accepts it; the
                    # target_agent_id narrows it to the one assistant.
                    subject_knowledge_share(cid, "general"),
                    json.dumps(body).encode(),
                )
                self._store_lesson(cid, lesson.lesson_id, body)
                sent += 1
            except Exception:  # noqa: BLE001
                logger.debug("handover: note-to-assistant publish failed", exc_info=True)
        if sent:
            logger.info("handover: sent %d note(s) to %s", sent, block.get("origin_agent"))
        return sent

    async def _publish_lessons(self, notes: list) -> int:
        """Lift each reflected note onto ``acc.{cid}.knowledge.{tag}`` as a
        :class:`acc.lessons.Lesson` and keep a 7-day copy in Redis for
        ``acc-cli lessons``.  Best-effort, never raises; returns how many
        went out.  Off with ``ACC_PEER_LESSONS=0``."""
        if not notes or not self._peer_lessons_enabled():
            return 0
        try:
            from acc import tracelog  # noqa: PLC0415
            from acc.lessons import lesson_from_note  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return 0
        cid = self.config.agent.collective_id
        tag = self._lesson_domain_tag()
        sent = 0
        for note in notes:
            try:
                lesson = lesson_from_note(note, collective_id=cid, domain_tag=tag)
                body = lesson.model_dump()
                await self.backends.signaling.publish(
                    subject_knowledge_share(cid, tag or "general"),
                    json.dumps(body).encode(),
                )
                self._store_lesson(cid, lesson.lesson_id, body)
                tracelog.log_lesson(
                    self._lessons_journal_id(), lesson_id=lesson.lesson_id,
                    direction="published", from_agent=self.agent_id,
                    role=lesson.role_label, kind=lesson.kind, scope=lesson.scope,
                    ceiling=lesson.ceiling, summary=lesson.summary,
                    domain_tag=tag,
                )
                sent += 1
            except Exception:  # noqa: BLE001
                logger.debug("lessons: publish failed for one note", exc_info=True)
        if sent:
            logger.info("lessons: published %d lesson(s) role=%s tag=%s",
                        sent, self.config.agent.role, tag or "general")
        return sent

    def _store_lesson(self, cid: str, lesson_id: str, body: dict) -> None:
        redis = getattr(self, "_redis", None)
        if redis is None:
            return
        try:
            redis.set(redis_lesson_key(cid, lesson_id), json.dumps(body))
            redis.expire(redis_lesson_key(cid, lesson_id), 7 * 24 * 3600)
            redis.zadd(redis_lessons_index_key(cid), {lesson_id: float(body.get("ts", time.time()))})
        except Exception:  # noqa: BLE001
            logger.debug("lessons: redis store failed", exc_info=True)

    def _index_lessons_used(self, cid: str, task_id: str, lesson_ids: list) -> None:
        redis = getattr(self, "_redis", None)
        if redis is None or not task_id:
            return
        for lid in lesson_ids:
            try:
                key = redis_lesson_used_key(cid, str(lid))
                redis.sadd(key, task_id)
                redis.expire(key, 7 * 24 * 3600)
            except Exception:  # noqa: BLE001
                logger.debug("lessons: used-index write failed", exc_info=True)

    def _classify_lesson(self, payload: object) -> tuple[str, "Any"]:
        """Decide one inbound KNOWLEDGE_SHARE.  Returns ``(verdict, lesson)``:
        ``accepted`` (a note, now in the ring), ``role_patch`` (Phase 3: the
        caller queues a proposal), or a drop reason.  Pure apart from the
        ring offer, the adoption write and the journal."""
        from acc import tracelog  # noqa: PLC0415
        from acc.lessons import parse_lesson  # noqa: PLC0415
        core = getattr(self, "_cognitive_core", None)
        lesson = parse_lesson(payload)
        if lesson is None:
            return "invalid", None
        if lesson.from_agent == self.agent_id:
            return "own", lesson
        if lesson.target_agent_id and lesson.target_agent_id != self.agent_id:
            return "not-addressed", lesson
        role = getattr(self, "_active_role", None)
        receptors = list(getattr(role, "domain_receptors", []) or [])
        if not _receptor_allows(SIG_KNOWLEDGE_SHARE, lesson.domain_tag, receptors,
                                _domain_taxonomy_of(self)):
            return "no-receptor", lesson
        if lesson.kind == "role_patch":
            # Phase 3 -- never applied on receipt; it becomes a proposal a
            # person decides, with the lesson as its evidence.
            return "role_patch", lesson
        if lesson.kind != "note":
            return "kind-not-rendered", lesson
        if core is None or not core.receive_lesson(lesson):
            return ("no-core" if core is None else "not-accepted"), lesson
        tracelog.log_lesson(
            self._lessons_journal_id(), lesson_id=lesson.lesson_id,
            direction="received", from_agent=lesson.from_agent,
            role=lesson.role_label, kind=lesson.kind, scope=lesson.scope,
            ceiling=lesson.ceiling, summary=lesson.summary,
            domain_tag=lesson.domain_tag,
        )
        # Phase 4 -- durable adoption, on unless the role's signed definition
        # opted out (D-028).  A role object without the field takes the same
        # default as a definition that left it unset.
        from acc.config import ACCEPT_PEER_LESSONS_DEFAULT  # noqa: PLC0415
        if getattr(role, "accept_peer_lessons", ACCEPT_PEER_LESSONS_DEFAULT):
            self._adopt_lesson(lesson)
        return "accepted", lesson

    def _accept_lesson(self, payload: object) -> str:
        """The verdict alone (what the Phase 1 tests and the log line use)."""
        verdict, _lesson = self._classify_lesson(payload)
        return verdict

    def _adopt_lesson(self, lesson: "Any") -> bool:
        """Phase 4 -- a peer's note enters THIS role's shared tier for the
        lesson's scope, through :func:`acc.memory_reflection.publish_note`
        (probation applies: the reader waits ``PROBATION_S`` before it shapes
        a reply, the window a person has to revoke it).  Ledger row
        ``adopt``.  Best-effort."""
        try:
            from acc import refinements  # noqa: PLC0415
            from acc.memory_reflection import publish_note  # noqa: PLC0415
            cid = self.config.agent.collective_id
            role_label = self.config.agent.role
            ok = publish_note(
                self._redis, cid, role_label, lesson.summary, lesson.scope,
                dissent=lesson.evidence.dissent, ceiling=lesson.ceiling or "CRITICAL",
                source_requesters=list(lesson.source_requesters),
                note_id=lesson.lesson_id,
                source_ids=list(lesson.evidence.source_episode_ids),
            )
            if ok:
                refinements.record(
                    "adopt", redis_client=self._redis, collective_id=cid,
                    agent_id=self.agent_id, role_label=role_label,
                    trigger="accept_peer_lessons",
                    evidence={"lesson_id": lesson.lesson_id, "from_agent": lesson.from_agent,
                              "source_episode_ids": list(lesson.evidence.source_episode_ids)},
                    target={"store": "shared_notes", "id": lesson.lesson_id,
                            "destination": lesson.scope},
                    ceiling=lesson.ceiling, scope=lesson.scope,
                )
            return bool(ok)
        except Exception:  # noqa: BLE001
            logger.debug("lessons: adoption failed", exc_info=True)
            return False

    async def _propose_from_lesson(self, lesson: "Any") -> str:
        """Phase 3 -- a ``role_patch`` lesson becomes ONE ``role_update``
        proposal in the oversight queue, rationale = the lesson.  Nothing is
        applied here; approval dispatches a ROLE_UPDATE the RoleStore must
        still countersign.  Returns the oversight id ("" when refused)."""
        try:
            from acc.assistant_proposal import PROPOSAL_ROLE_UPDATE, AssistantProposal  # noqa: PLC0415
            patch = dict(lesson.patch or {})
            fields = patch.get("fields") if isinstance(patch.get("fields"), dict) else {}
            if not fields:
                logger.warning("lessons: role_patch %s carries no fields — refused", lesson.lesson_id[:8])
                return ""
            cid = self.config.agent.collective_id
            proposal = AssistantProposal(
                kind=PROPOSAL_ROLE_UPDATE, risk_level="HIGH",
                params={"role": str(patch.get("role") or self.config.agent.role),
                        "fields": fields, "lesson_id": lesson.lesson_id},
                summary=f"Lesson {lesson.lesson_id[:8]} from {lesson.role_label or lesson.from_agent}: "
                        f"set {', '.join(sorted(fields))} on {patch.get('role') or self.config.agent.role}",
                rationale=f"lesson {lesson.lesson_id}: {lesson.summary}"
                          + (f" (dissent: {lesson.evidence.dissent})" if lesson.evidence.dissent else ""),
                collective_id=cid, agent_id=self.agent_id,
            )
            oversight_id = await self._queue_assistant_proposal(proposal, cid)
            from acc import tracelog  # noqa: PLC0415
            tracelog.log_lesson(
                self._lessons_journal_id(), lesson_id=lesson.lesson_id,
                direction="proposed" if oversight_id else "dropped",
                from_agent=lesson.from_agent, role=lesson.role_label, kind=lesson.kind,
                scope=lesson.scope, ceiling=lesson.ceiling, summary=lesson.summary,
                oversight_id=oversight_id, reason="" if oversight_id else "no oversight queue",
            )
            return oversight_id
        except Exception:  # noqa: BLE001
            logger.debug("lessons: proposal from lesson failed", exc_info=True)
            return ""

    def _record_notes(self, notes: list) -> None:
        """Phase 2 -- one ledger row per reflected note."""
        try:
            from acc import refinements  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return
        cid = self.config.agent.collective_id
        for note in notes:
            try:
                refinements.record(
                    "note", redis_client=getattr(self, "_redis", None), collective_id=cid,
                    agent_id=self.agent_id, role_label=str(getattr(note, "role_label", "") or ""),
                    trigger="reflection",
                    evidence={"source_episode_ids": list(getattr(note, "source_ids", []) or []),
                              "dissent": str(getattr(note, "dissent", "") or ""),
                              "source_requesters": list(getattr(note, "source_requesters", []) or [])},
                    target={"store": "memory_notes", "id": str(getattr(note, "note_id", "") or "")},
                    ceiling=str(getattr(note, "ceiling", "") or ""),
                    scope=str(getattr(note, "scope", "") or ""),
                )
            except Exception:  # noqa: BLE001
                logger.debug("lessons: ledger row for note failed", exc_info=True)

    @staticmethod
    def lesson_outcome_delta(*, blocked: bool, verdict: str) -> tuple[str, float]:
        """Phase 5 -- ``(signal, delta)`` for one task outcome.  Objective
        signals only: a blocked task or a BAD / NEEDS_REVISE verdict counts
        against the lessons it saw, a GOOD verdict for them; an unreviewed
        task that merely finished is recorded and moves nothing."""
        v = (verdict or "").upper()
        if blocked:
            return "blocked", -0.10
        if v in ("BAD", "NEEDS_REVISE"):
            return f"verdict:{v}", -0.10
        if v == "GOOD":
            return "verdict:GOOD", 0.10
        if v == "PARTIAL":
            return "verdict:PARTIAL", 0.0
        return "completed", 0.0

    def _record_lesson_outcomes(self, cid: str, task_id: str, lesson_ids: list, *,
                                blocked: bool, verdict: str, score: float,
                                source: str = "self", fingerprint: str = "",
                                reviewer_task_id: str = "") -> None:
        """Phase 5 -- for every lesson this task rendered: the used-index (Phase
        1), one outcome observation, the confidence move on the lesson's copy,
        and a ledger row.  ``source`` is ``self`` (the task's own completion)
        or ``critic`` (a downstream reviewer's verdict, via the arbiter).
        Best-effort, never raises."""
        if source == "self":
            self._index_lessons_used(cid, task_id, lesson_ids)
        signal, delta = self.lesson_outcome_delta(blocked=blocked, verdict=verdict)
        redis = getattr(self, "_redis", None)
        obs = {"task_id": task_id, "agent_id": self.agent_id, "ts": time.time(),
               "blocked": bool(blocked), "verdict": (verdict or "").upper(),
               "compliance_health_score": float(score), "signal": signal, "delta": delta,
               "source": source, "harness_fingerprint": fingerprint,
               "reviewer_task_id": reviewer_task_id}
        try:
            from acc import refinements  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            refinements = None
        for lid in lesson_ids:
            lid = str(lid)
            confidence = None
            if redis is not None:
                try:
                    key = redis_lesson_outcomes_key(cid, lid)
                    redis.rpush(key, json.dumps(obs))
                    redis.expire(key, 7 * 24 * 3600)
                    if delta:
                        raw = redis.get(redis_lesson_key(cid, lid))
                        if raw:
                            body = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
                            confidence = max(0.0, min(1.0, float(body.get("confidence", 0.0) or 0.0) + delta))
                            body["confidence"] = confidence
                            redis.set(redis_lesson_key(cid, lid), json.dumps(body))
                            redis.expire(redis_lesson_key(cid, lid), 7 * 24 * 3600)
                except Exception:  # noqa: BLE001
                    logger.debug("lessons: outcome write failed", exc_info=True)
            if refinements is not None:
                try:
                    refinements.record(
                        "outcome", redis_client=redis, collective_id=cid,
                        agent_id=self.agent_id, role_label=self.config.agent.role,
                        trigger=f"{'critic' if source == 'critic' else 'task_complete'}:{signal}",
                        evidence={"task_id": task_id, "reviewer_task_id": reviewer_task_id,
                                  "harness_fingerprint": fingerprint},
                        target={"store": "lessons", "id": lid},
                        measured={**obs, "confidence": confidence},
                    )
                except Exception:  # noqa: BLE001
                    pass

    async def _subscribe_knowledge_share(self) -> None:
        """Hear what peers learned (``acc.{cid}.knowledge.*``) and hold it
        for this agent's next prompt.  No-op without a CognitiveCore or with
        ``ACC_PEER_LESSONS=0``; a malformed envelope is dropped and logged,
        never raised inside the callback."""
        if self._cognitive_core is None or not self._peer_lessons_enabled():
            return
        cid = self.config.agent.collective_id

        async def _handle(msg: object) -> None:
            try:
                data = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("lessons: invalid JSON on KNOWLEDGE_SHARE")
                return
            try:
                verdict, lesson = self._classify_lesson(data)
            except Exception:  # noqa: BLE001 -- never let the callback die
                logger.debug("lessons: accept failed", exc_info=True)
                return
            if verdict == "accepted":
                logger.info("lessons: accepted lesson %s from %s",
                            str(data.get("lesson_id", ""))[:8], data.get("from_agent", ""))
            elif verdict == "role_patch" and lesson is not None:
                oversight_id = await self._propose_from_lesson(lesson)
                logger.info("lessons: role_patch %s from %s → proposal %s",
                            lesson.lesson_id[:8], lesson.from_agent, oversight_id or "refused")
            else:
                logger.debug("lessons: dropped (%s)", verdict)

        try:
            await self.backends.signaling.subscribe(subject_knowledge_share_all(cid), _handle)
            logger.info("lessons: listening on %s", subject_knowledge_share_all(cid))
        except Exception as exc:  # noqa: BLE001
            logger.error("lessons: subscribe failed: %s", exc)
            return
        await self._stop_event.wait()

    def _record_critic_verdict(self, *, lesson_ids: list, reviewed_task_id: str,
                               reviewer_task_id: str, verdict: str,
                               plan_id: str = "", step_id: str = "") -> None:
        """Phase 5, the arbiter's half: a reviewer step's verdict lands on the
        lessons the step it reviewed had in its prompt.  ``source=critic`` --
        the one outcome an agent cannot give itself."""
        self._record_lesson_outcomes(
            self.config.agent.collective_id, reviewed_task_id, list(lesson_ids),
            blocked=False, verdict=verdict, score=1.0, source="critic",
            reviewer_task_id=reviewer_task_id,
        )

    # ------------------------------------------------------------------
    # `20260923-lessons-that-travel` Phase 9 -- routing through the arbiter
    # ------------------------------------------------------------------

    def _sender_seed(self) -> str:
        """This process's NKey seed text, read once.

        `20260923-lessons-that-travel` PA-09 Phase 1.  ``""`` when NKeys are
        off or the seed is unreadable -- a missing key means an ask goes out
        unsigned, never that the agent stops working.
        """
        cached = getattr(self, "_nkey_seed_cache", None)
        if cached is not None:
            return cached
        seed = ""
        nkey = _nkey_config_of(self)
        if getattr(nkey, "enabled", False):
            from acc.wire import read_seed  # noqa: PLC0415
            try:
                seed = read_seed(getattr(nkey, "seed_path", "") or "")
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "wire: NKey seed unreadable (%s) — asks go out unsigned", exc,
                )
        self._nkey_seed_cache = seed
        return seed

    def _sender_public_keys(self) -> dict:
        """The ``{identity: U…}`` key set this agent verifies against, read
        once.  Empty means "cannot verify", which is not an error: it is every
        deployment that has not distributed the key set yet."""
        cached = getattr(self, "_nkey_public_keys_cache", None)
        if cached is not None:
            return cached
        keys: dict = {}
        nkey = _nkey_config_of(self)
        if getattr(nkey, "enabled", False):
            from acc.wire import default_public_keys_path, load_public_keys  # noqa: PLC0415
            path = str(getattr(nkey, "public_keys_path", "") or "")
            if not path:
                path = str(default_public_keys_path(getattr(nkey, "seed_path", "") or ""))
            keys = load_public_keys(path)
            if not keys:
                logger.info(
                    "wire: no key set at %s — inbound asks are accepted "
                    "unverified (distribute public_keys.json to turn "
                    "verification on)", path,
                )
        self._nkey_public_keys_cache = keys
        return keys

    def _sign_ask(self, payload: dict) -> dict:
        """Attach this agent's sender proof to an ask that crosses a
        privilege boundary.  Returns *payload* unchanged when there is no
        seed to sign with."""
        seed = self._sender_seed()
        if not seed:
            return payload
        try:
            from acc.wire import sign_payload  # noqa: PLC0415
            return sign_payload(
                payload, identity=self._nkey_identity(), seed=seed,
                agent_id=self.agent_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("wire: could not sign the ask (%s) — sending unsigned", exc)
            return payload

    def _sender_refusal(self, payload: dict, *, claimed_role: str = "") -> str:
        """Why this payload's sender is not proven, or ``""``.

        Two checks, and the second is the one worth reading:

        * the signature verifies against the key set, so the message came
          from a holder of that bus identity and nothing in it was changed
          on the way; and
        * **when the claimed role is itself an NKey identity**, the signer
          must BE it.  That is what stops an `analyst` asking in the
          `arbiter`'s name.  A packaged role the matrix does not name
          (`orchestrator`, `assistant`) presents a worker identity, so its
          identity cannot prove its role -- for those the signed role
          definition and the roster stay the bound, and this returns "".

        With no key set readable, nothing is refused: the deployment has not
        turned verification on.
        """
        keys = self._sender_public_keys()
        if not keys:
            return ""
        from acc.nkeys import NKEY_IDENTITIES  # noqa: PLC0415
        from acc.wire import verify_payload  # noqa: PLC0415
        expected = claimed_role if claimed_role in NKEY_IDENTITIES else ""
        reason = verify_payload(payload, keys, expected_identity=expected)
        return f"sender not proven: {reason}" if reason else ""

    def _may_publish_task_assign(self) -> bool:
        """Whether this identity may publish ``task.assign`` itself.

        Inert unless ``security.nkey.enabled``, like the Phase 8 guard: with
        the matrix off the publish succeeds and routing behaves exactly as it
        did before any of this existed.
        """
        if not getattr(_nkey_config_of(self), "enabled", False):
            return True
        try:
            from acc.nats_permissions import may_publish  # noqa: PLC0415
            return may_publish(
                self._nkey_identity(),
                subject_task_assign(self.config.agent.collective_id),
            )
        except Exception:  # noqa: BLE001 -- never fail a route on the guard
            logger.debug("route: authority check failed", exc_info=True)
            return True

    async def _route_task(self, data: dict, route_to: str, reason: str,
                          collective_id: str) -> bool:
        """Hand the task to the role the orchestrator chose.

        Publishes the directed ``TASK_ASSIGN`` itself where the identity may,
        and otherwise asks the arbiter to (Phase 9).  Returns whether anything
        went out; never raises -- a failed route leaves the task unanswered,
        which the operator sees, rather than killing the task loop.
        """
        logger.info(
            "task_loop: orchestrator routing task '%s' → role '%s' — %s",
            data.get("task_id", ""), route_to, reason,
        )
        try:
            if self._may_publish_task_assign():
                await self.backends.signaling.publish(
                    subject_task_assign(collective_id),
                    build_routed_task(data, route_to, self.agent_id),
                )
                return True
            # The matrix is enforced here and `task.assign` is arbiter-only.
            # The routing DECISION is still this role's -- its signed
            # definition carries `can_route` -- and only the privileged
            # publish moves.  Asking is not a widening: the arbiter re-checks
            # `can_route` and the hop cap before it acts.
            await self.backends.signaling.publish(
                subject_route_request(collective_id),
                # PA-09 Phase 1 -- signed with the key this process
                # authenticates its own NATS connection with, so the arbiter
                # checks who sent it instead of who it says it is.
                self._sign_ask({
                    "signal_type": SIG_ROUTE_REQUEST,
                    "collective_id": collective_id,
                    "from_agent": self.agent_id,
                    "from_role": self.config.agent.role,
                    "target_role": route_to,
                    "reason": reason,
                    "task": data,
                    "ts": time.time(),
                }),
            )
            logger.info(
                "task_loop: asked the arbiter to route '%s' → '%s' "
                "(identity %s may not publish task.assign)",
                data.get("task_id", ""), route_to, self._nkey_identity(),
            )
            return True
        except Exception:
            logger.exception("task_loop: route re-dispatch failed")
            return False

    def _route_request_refusal(self, payload: dict) -> str:
        """Why this ROUTE_REQUEST must not be honoured, or ``""``.

        The arbiter re-checks everything the worker was trusted with, because
        a request is only as good as what the receiver verifies:

        * the requesting role's **signed definition** carries ``can_route`` --
          the authorisation the matrix cannot read, and the reason relaying is
          not a widening;
        * the roster agrees the asking agent holds that role;
        * the task is routable at all, and has not been routed already (the
          hop cap of one, re-applied here rather than trusted from the ask).

        Since PA-09 Phase 1 the sender is **proven** before any of that is
        weighed: the ask is signed with the key the sender authenticates its
        NATS connection with, and where the claimed role is itself an NKey
        identity the signer must be it (:meth:`_sender_refusal`).  What that
        still cannot prove is the role of an agent whose role the matrix does
        not name -- a packaged `orchestrator` presents a worker identity, so
        its identity says nothing about its role, and there the signed role
        definition and the roster remain the bound.  With no key set
        distributed, nothing is refused for being unsigned.
        """
        task = payload.get("task")
        if not isinstance(task, dict):
            return "no task payload"
        from_agent = str(payload.get("from_agent", "") or "")
        from_role = str(payload.get("from_role", "") or "")
        target_role = str(payload.get("target_role", "") or "")
        if not from_agent or not from_role or not target_role:
            return "incomplete request"
        # PA-09 Phase 1 -- before anything the payload says about itself is
        # weighed, establish that the payload is the sender's.
        sender = self._sender_refusal(payload, claimed_role=from_role)
        if sender:
            return sender
        if not _should_route_redispatch(target_role, task):
            return "task is not routable (no task_id, or already routed)"
        entry = (getattr(self, "_worker_roster", {}) or {}).get(from_agent)
        if entry is not None and str(getattr(entry, "role", "")) != from_role:
            return (f"roster says {from_agent} is "
                    f"{getattr(entry, 'role', '?')!r}, not {from_role!r}")
        definition = self._resolve_role_definition(from_role)
        if definition is None:
            return f"role {from_role!r} is not resolvable"
        if not definition.get("can_route", False):
            return f"role {from_role!r} does not carry can_route"
        return ""

    async def _handle_route_request(self, payload: dict) -> bool:
        """Honour one verified ROUTE_REQUEST by publishing the TASK_ASSIGN the
        asking role chose.  Arbiter-only; returns whether it routed."""
        if self.config.agent.role != "arbiter":
            return False
        refusal = self._route_request_refusal(payload)
        if refusal:
            logger.warning(
                "route: refused a request from %s (%s) → %r: %s",
                payload.get("from_agent"), payload.get("from_role"),
                payload.get("target_role"), refusal,
            )
            return False
        task = dict(payload["task"])
        routed = build_routed_task(
            task, str(payload["target_role"]), str(payload["from_agent"]),
        )
        try:
            await self.backends.signaling.publish(
                subject_task_assign(self.config.agent.collective_id), routed,
            )
        except Exception:
            logger.exception("route: re-dispatch publish failed")
            return False
        logger.info(
            "route: re-dispatched task '%s' → role '%s' on behalf of %s — %s",
            task.get("task_id", ""), payload.get("target_role"),
            payload.get("from_agent"), payload.get("reason", ""),
        )
        return True

    # ------------------------------------------------------------------
    # RDF-05 -- kg_propose writes: agent -> arbiter -> store
    # ------------------------------------------------------------------
    async def _submit_kg_write(self, payload: dict) -> bool:
        """Send one SHACL-checked write to the arbiter, signed.  The skill
        supplies requester / ceiling / task from the call context; this adds
        who is sending."""
        body = dict(payload)
        body["from_agent"] = self.agent_id
        body["from_role"] = self.config.agent.role
        body["collective_id"] = body.get("collective_id") or self.config.agent.collective_id
        try:
            await self.backends.signaling.publish(
                subject_kg_write(body["collective_id"]), self._sign_ask(body))
            return True
        except Exception:  # noqa: BLE001
            logger.exception("kg: could not send the write to the arbiter")
            return False

    def _kg_write_refusal(self, payload: dict) -> str:
        """Why this KG_WRITE must not be written, or ``""`` -- the sender is
        proven first, then its role's signed definition must carry
        ``knowledge_graph`` (the flag that granted ``kg_propose``)."""
        from_agent = str(payload.get("from_agent", "") or "")
        from_role = str(payload.get("from_role", "") or "")
        if not from_agent or not from_role or not payload.get("ntriples"):
            return "incomplete write"
        if str(payload.get("collective_id", "")) != self.config.agent.collective_id:
            return "write for another collective"
        sender = self._sender_refusal(payload, claimed_role=from_role)
        if sender:
            return sender
        entry = (getattr(self, "_worker_roster", {}) or {}).get(from_agent)
        if entry is not None and str(getattr(entry, "role", "")) != from_role:
            return f"roster says {from_agent} is {getattr(entry, 'role', '?')!r}, not {from_role!r}"
        definition = self._resolve_role_definition(from_role)
        if definition is None:
            return f"role {from_role!r} is not resolvable"
        if not definition.get("knowledge_graph", False):
            return f"role {from_role!r} does not carry knowledge_graph"
        return ""

    async def _handle_kg_write(self, payload: dict) -> str:
        """Arbiter: verify, re-validate, write the requester's private graph,
        and queue a kg_share proposal when asked.  Returns the private graph
        written ("" when refused)."""
        if self.config.agent.role != "arbiter":
            return ""
        refusal = self._kg_write_refusal(payload)
        if refusal:
            logger.warning("kg: refused a write from %s (%s): %s",
                           payload.get("from_agent"), payload.get("from_role"), refusal)
            return ""
        from acc.kg_shapes import load_shapes  # noqa: PLC0415
        from acc.kg_writes import apply_write, share_proposal, with_writer  # noqa: PLC0415
        try:
            shapes, source = load_shapes()
            name, n = await with_writer(self.config.agent.collective_id,
                                        lambda store: apply_write(store, payload, shapes))
        except Exception as exc:  # noqa: BLE001 -- refused shapes, a store locked past the wait
            logger.warning("kg: write from %s not written: %s", payload.get("from_agent"), exc)
            return ""
        logger.info("kg: wrote %d triple(s) for task %s into %s (shapes %s)",
                    n, payload.get("task_id", ""), name, source)
        if payload.get("share"):
            oversight_id = await self._queue_assistant_proposal(
                share_proposal(payload, name), self.config.agent.collective_id)
            logger.info("kg: share of task %s queued as %s", payload.get("task_id", ""),
                        oversight_id or "(no queue)")
        return name

    async def _subscribe_kg_writes(self) -> None:
        """Arbiter: hear kg_propose writes (the store's only writer)."""
        if self.config.agent.role != "arbiter":
            return
        collective_id = self.config.agent.collective_id

        async def _handle(msg: object) -> None:
            try:
                data = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("kg: invalid JSON on KG_WRITE")
                return
            try:
                await self._handle_kg_write(data)
            except Exception:  # noqa: BLE001 -- never let the callback die
                logger.debug("kg: write handling failed", exc_info=True)

        try:
            await self.backends.signaling.subscribe(subject_kg_write(collective_id), _handle)
            logger.info("kg: listening on %s", subject_kg_write(collective_id))
        except Exception as exc:  # noqa: BLE001
            logger.error("kg: subscribe failed: %s", exc)
            return
        await self._stop_event.wait()

    async def _subscribe_route_requests(self) -> None:
        """Arbiter: hear ``can_route`` roles asking for a re-dispatch."""
        if self.config.agent.role != "arbiter":
            return
        collective_id = self.config.agent.collective_id

        async def _handle(msg: object) -> None:
            try:
                data = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("route: invalid JSON on ROUTE_REQUEST")
                return
            try:
                await self._handle_route_request(data)
            except Exception:  # noqa: BLE001 -- never let the callback die
                logger.debug("route: request handling failed", exc_info=True)

        try:
            await self.backends.signaling.subscribe(
                subject_route_request(collective_id), _handle,
            )
            logger.info("route: listening on %s", subject_route_request(collective_id))
        except Exception as exc:  # noqa: BLE001
            logger.error("route: subscribe failed: %s", exc)
            return
        await self._stop_event.wait()

    # ------------------------------------------------------------------
    # `20260923-lessons-that-travel` Phase 8 -- may I dispatch this?
    # ------------------------------------------------------------------

    def _nkey_identity(self) -> str:
        """The NATS identity this process presents: ``security.nkey.role``
        when the deployment pins one, else its agent role (what the connect
        path derives)."""
        pinned = str(getattr(_nkey_config_of(self), "role", "") or "").strip()
        agent = getattr(getattr(self, "config", None), "agent", None)
        return pinned or str(getattr(agent, "role", "") or "")

    def _may_dispatch_proposal(self, kind: str) -> bool:
        """Whether THIS agent may publish the mutation that dispatching
        *kind* performs.

        Phase 8.  Dispatching an approved proposal is a control-plane
        publish, and the identity that happens to claim the approval is not
        always the identity the matrix lets make it: a worker may not publish
        ``role_update`` or ``task.assign``.  Until now nobody asked, so the
        publish went out and the server refused it -- silently, on the one
        deployment shape (NKeys enforced) where governance is strictest.

        **Only enforced where the server enforces it.** With
        ``security.nkey.enabled`` false the matrix is inert, the publish
        would succeed, and refusing it here would be this code inventing a
        restriction the deployment did not ask for -- so the answer is
        unconditionally yes, exactly as before this existed.
        """
        # RDF-05 -- a kg_share writes the knowledge store, and the arbiter is
        # its only writer: anywhere else, leave the approval unclaimed for it.
        # Enforced with or without NKeys -- the lock on the store is not.
        from acc.assistant_proposal import PROPOSAL_KG_SHARE  # noqa: PLC0415
        if kind == PROPOSAL_KG_SHARE:
            return self.config.agent.role == "arbiter"
        if not getattr(_nkey_config_of(self), "enabled", False):
            return True
        try:
            from acc.assistant_proposal import dispatch_subjects  # noqa: PLC0415
            from acc.nats_permissions import may_publish  # noqa: PLC0415
            subjects = dispatch_subjects(kind, self.config.agent.collective_id)
            if not subjects:
                logger.warning(
                    "assistant_proposal: kind %r has no known dispatch subject "
                    "— treating as not dispatchable by %s", kind, self.agent_id,
                )
                return False
            # EVERY subject: a dispatch that can publish two things and is
            # allowed only one performs half a mutation.
            identity = self._nkey_identity()
            return all(may_publish(identity, s) for s in subjects)
        except Exception:  # noqa: BLE001 -- never fail a dispatch on the guard
            logger.debug("assistant_proposal: authority check failed", exc_info=True)
            return True

    # ------------------------------------------------------------------
    # `20260923-lessons-that-travel` Phase 7 -- the arbiter countersigns
    # ------------------------------------------------------------------

    @staticmethod
    def _bump_role_version(version: str) -> str:
        """``0.1.0`` -> ``0.1.1``; ``7`` -> ``8``; anything else gets ``.1``."""
        v = str(version or "").strip()
        if v.isdigit():
            return str(int(v) + 1)
        parts = v.split(".")
        if parts and parts[-1].isdigit():
            parts[-1] = str(int(parts[-1]) + 1)
            return ".".join(parts)
        return f"{v}.1" if v else "0.1.1"

    def _resolve_role_definition(self, role_name: str) -> dict | None:
        """The current definition of *role_name* as the roster knows it:
        Redis first (a running agent's countersigned state), then the roles
        directory (the same loader every agent boots from)."""
        redis = getattr(self, "_redis", None)
        cid = self.config.agent.collective_id
        if redis is not None:
            try:
                for aid, entry in list(getattr(self, "_worker_roster", {}).items()):
                    if (getattr(entry, "role", "") or "") != role_name:
                        continue
                    raw = redis.get(redis_role_key(cid, aid))
                    if raw:
                        data = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
                        if isinstance(data, dict):
                            return data
            except Exception:  # noqa: BLE001
                logger.debug("countersign: redis role read failed", exc_info=True)
        try:
            from acc.cli._common import roles_root  # noqa: PLC0415
            from acc.role_loader import RoleLoader  # noqa: PLC0415
            role = RoleLoader(roles_root=roles_root(), role_name=role_name).load()
            if role is not None:
                return role.model_dump() if hasattr(role, "model_dump") else dict(role)
        except Exception:  # noqa: BLE001
            logger.debug("countersign: roles dir read failed", exc_info=True)
        return None

    def _countersign_role_update(self, payload: dict) -> dict | None:
        """Turn an unsigned ROLE_UPDATE into a signed one, or refuse.

        Two unsigned shapes reach the bus today and both ended in every
        RoleStore's ``rejected: missing_signature`` row: the approved
        proposal's ``{trigger: assistant_proposal, role, fields}``
        (``_dispatch_role_update``) and ``acc-cli role infuse``'s full
        ``role_definition`` with ``signature: ""``.  The arbiter -- the one
        identity whose key every RoleStore verifies -- resolves the target
        role, applies the fields, bumps the version and signs the canonical
        ``{approver_id, role_definition}`` message the RoleStore checks.
        The original approver stays on the payload as ``countersigned_for``:
        the signature says the arbiter relayed it, the audit says who decided.
        Returns the signed payload, or None with the reason logged.
        """
        if self.config.agent.role != "arbiter":
            return None
        signing_key = getattr(self.config.security, "arbiter_signing_key", "")
        if not signing_key:
            logger.warning("countersign: no arbiter_signing_key configured — cannot countersign ROLE_UPDATE")
            return None
        role_name = str(payload.get("role", "") or "")
        definition = payload.get("role_definition")
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
        if not isinstance(definition, dict) or not definition:
            if not role_name:
                logger.warning("countersign: ROLE_UPDATE names no role and carries no definition — refused")
                return None
            definition = self._resolve_role_definition(role_name)
            if definition is None:
                logger.warning("countersign: role %r not resolvable — refused", role_name)
                return None
        if not role_name:
            role_name = str(definition.get("name", "") or "")
        merged = dict(definition)
        for key, value in fields.items():
            merged[str(key)] = value
        if fields:
            merged["version"] = self._bump_role_version(str(merged.get("version", "") or ""))
        try:
            from acc.config import RoleDefinitionConfig  # noqa: PLC0415
            validated = RoleDefinitionConfig.model_validate(merged).model_dump()
        except Exception as exc:  # noqa: BLE001
            logger.warning("countersign: merged role definition invalid — refused: %s", str(exc).splitlines()[0])
            return None
        try:
            import base64  # noqa: PLC0415
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: PLC0415
            private_key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(signing_key))
            message = json.dumps(
                {"approver_id": self.agent_id, "role_definition": validated},
                sort_keys=True, separators=(",", ":"),
            ).encode()
            signature = base64.b64encode(private_key.sign(message)).decode("ascii")
        except Exception as exc:  # noqa: BLE001
            logger.warning("countersign: signing failed — refused: %s", exc)
            return None
        signed = {
            "signal_type": SIG_ROLE_UPDATE,
            "collective_id": self.config.agent.collective_id,
            "ts": time.time(),
            "role": role_name,
            "agent_id": str(payload.get("agent_id", "") or ""),
            "approver_id": self.agent_id,
            "signature": signature,
            "role_definition": validated,
            "countersigned": True,
            "countersigned_for": str(payload.get("approver_id", "") or payload.get("trigger", "") or ""),
        }
        for key in ("trigger", "proposal_id", "lesson_id", "rollback_of"):
            if payload.get(key):
                signed[key] = payload[key]
        return signed

    # ------------------------------------------------------------------
    # `20260923-lessons-that-travel` Phase 6 -- the inbox
    # ------------------------------------------------------------------

    def _messages_journal_id(self) -> str:
        return f"messages-{self.agent_id}"

    def _write_receipt(self, cid: str, message: "Any", status: str, **extra: "Any") -> None:
        """The receipt: Redis (``acc-cli msg tail``) and the journal."""
        body = {**message.model_dump(), "status": status, "received_ts": time.time(), **extra}
        redis = getattr(self, "_redis", None)
        if redis is not None:
            try:
                redis.set(redis_message_key(cid, message.message_id), json.dumps(body, default=str))
                redis.expire(redis_message_key(cid, message.message_id), 7 * 24 * 3600)
                lst = redis_agent_messages_key(cid, self.agent_id)
                redis.lpush(lst, message.message_id)
                redis.ltrim(lst, 0, 199)
                redis.expire(lst, 7 * 24 * 3600)
            except Exception:  # noqa: BLE001
                logger.debug("inbox: receipt write failed", exc_info=True)
        try:
            from acc import tracelog  # noqa: PLC0415
            tracelog.log_agent_message(
                self._messages_journal_id(), message_id=message.message_id, status=status,
                from_agent=message.from_agent, to_agent=message.to_agent,
                delivery=message.delivery, body=message.body, **extra,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _deliver_message(self, payload: object) -> str:
        """Decide and deliver one inbound AGENT_MESSAGE.  Returns the receipt
        status: ``delivered`` (steered into the task in flight), ``follow_up``
        (became a task) or ``dropped:<reason>``."""
        from acc.agent_messages import parse_message  # noqa: PLC0415
        cid = self.config.agent.collective_id
        message = parse_message(payload)
        if message is None:
            return "dropped:invalid"
        if message.to_agent != self.agent_id:
            return "dropped:not-addressed"
        # PA-09 (B1): a follow-up runs at the attribution the message carries,
        # so who signed it is checked before anything is delivered.
        from acc.agent_messages import sender_refusal  # noqa: PLC0415
        refusal = sender_refusal(payload, self._sender_public_keys())
        if refusal:
            logger.warning("inbox: dropped message %s from %r -- sender not proven: %s",
                           message.message_id[:8], message.from_agent, refusal)
            self._write_receipt(cid, message, "dropped", reason=f"sender not proven: {refusal}")
            return "dropped:sender-not-proven"
        core = getattr(self, "_cognitive_core", None)
        if core is None:
            self._write_receipt(cid, message, "dropped", reason="no-core")
            return "dropped:no-core"
        busy = int(getattr(self, "_tasks_in_flight", 0) or 0) > 0
        delivery = message.delivery
        if delivery == "auto":
            delivery = "steer" if busy else "follow_up"
        if delivery == "steer" and not busy:
            # Nothing to steer.  Said so on the receipt, delivered anyway.
            delivery = "follow_up"
        if delivery == "steer":
            core.receive_steer(message)
            self._write_receipt(cid, message, "delivered", resolved_delivery="steer")
            return "delivered"
        handler = getattr(self, "_local_task_handler", None)
        if handler is None:
            self._write_receipt(cid, message, "dropped", reason="no-task-loop")
            return "dropped:no-task-loop"
        task = message.follow_up_task(target_role=self.config.agent.role)
        self._write_receipt(cid, message, "follow_up", resolved_delivery="follow_up",
                            task_ref=task["task_id"])
        try:
            await handler(json.dumps(task).encode())
        except Exception:  # noqa: BLE001
            logger.exception("inbox: follow-up task failed (message=%s)", message.message_id[:8])
        return "follow_up"

    async def _subscribe_agent_inbox(self) -> None:
        """Hear messages addressed to this agent.  No-op without a
        CognitiveCore.  A malformed envelope is dropped and logged."""
        if self._cognitive_core is None:
            return
        cid = self.config.agent.collective_id

        async def _handle(msg: object) -> None:
            try:
                data = json.loads(_payload_bytes(msg))
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("inbox: invalid JSON on AGENT_MESSAGE")
                return
            try:
                status = await self._deliver_message(data)
            except Exception:  # noqa: BLE001
                logger.debug("inbox: delivery failed", exc_info=True)
                return
            logger.info("inbox: message %s from %s → %s",
                        str(data.get("message_id", ""))[:8], data.get("from_agent", ""), status)

        try:
            await self.backends.signaling.subscribe(subject_agent_inbox(cid, self.agent_id), _handle)
            logger.info("inbox: listening on %s", subject_agent_inbox(cid, self.agent_id))
        except Exception as exc:  # noqa: BLE001
            logger.error("inbox: subscribe failed: %s", exc)
            return
        await self._stop_event.wait()

    async def _curate_once(self) -> int:
        """One curator pass (`20260906-enterprise-brain-hub-scope` Phase 2).

        This collective is the hub.  Every shared note across the collectives
        on this Redis that rests on the quorum, is past probation and is not
        in the enterprise tier yet becomes ONE publish proposal into this hub,
        queued here (the hub's operators approve, at operator tier).  A note
        proposed once is not proposed again for a week (``curator:proposed``).
        Returns the number of proposals queued.  Never raises.
        """
        try:
            from acc.assistant_proposal import QuorumNotMet, build_publish_proposal  # noqa: PLC0415
            from acc.memory_curate import candidates  # noqa: PLC0415
            from acc.memory_reflection import hub_destination  # noqa: PLC0415
            hub = self.config.agent.collective_id
            redis = self._redis
            if redis is None or self._oversight_queue is None:
                return 0
            seen_key = f"acc:{hub}:curator:proposed"
            try:
                raw = redis.smembers(seen_key) or set()
                seen = {m.decode() if isinstance(m, (bytes, bytearray)) else str(m) for m in raw}
            except Exception:  # noqa: BLE001
                seen = set()
            queued = 0
            for c in candidates(redis, hub):
                fingerprint = c.note_id or f"{c.collective_id}:{c.role_label}:{c.summary[:80]}"
                if fingerprint in seen:
                    continue
                try:
                    proposal = build_publish_proposal(
                        c.note(), hub_destination(hub), collective_id=hub,
                        agent_id=self.agent_id, source_collective=c.collective_id,
                    )
                except QuorumNotMet:
                    continue
                proposal.collective_id = hub
                proposal.rationale = (
                    f"Published in {c.collective_id} ({c.scope}) by {c.people} people; "
                    f"past probation; not in the hub's enterprise tier yet."
                )
                oversight_id = await self._queue_assistant_proposal(proposal, hub)
                if not oversight_id:
                    continue
                queued += 1
                try:
                    redis.sadd(seen_key, fingerprint)
                    redis.expire(seen_key, 7 * 24 * 3600)
                except Exception:  # noqa: BLE001
                    pass
            if queued:
                logger.info("curator: queued %d hub promotion proposal(s)", queued)
            return queued
        except Exception:  # noqa: BLE001
            logger.exception("curator: pass failed (non-fatal)")
            return 0

    async def _curator_loop(self) -> None:
        """Run :meth:`_curate_once` every ``role.curate_interval_s`` seconds;
        returns at once for roles that do not curate."""
        role = getattr(self, "_active_role", None)
        interval = int(getattr(role, "curate_interval_s", 0) or 0)
        if interval <= 0:
            return
        logger.info("curator: enabled interval=%ds hub=%s", interval, self.config.agent.collective_id)
        while not self._stop_event.is_set():
            await self._curate_once()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _reflection_loop(self) -> None:
        """PR-MEM2 — periodic out-of-band memory consolidation.

        Disabled (returns immediately) unless ``ACC_REFLECTION_INTERVAL_S``
        > 0 and a CognitiveCore is present.  Sleeps on the stop-event so
        shutdown is prompt; never blocks the task loop.

        v0.3.40 (followup #51) — added boot-time INFO log lines so the
        on/off state is operator-visible.  Pre-v0.3.40 the loop was
        silent when disabled, hiding the fact that ``memory_notes``
        was empty by configuration rather than by failure.
        """
        try:
            interval = float(os.environ.get("ACC_REFLECTION_INTERVAL_S", "0") or "0")
        except ValueError:
            interval = 0.0
        if interval <= 0:
            logger.info(
                "memory_reflection: disabled (ACC_REFLECTION_INTERVAL_S=%s)",
                interval,
            )
            return
        if self._cognitive_core is None:
            return
        logger.info(
            "memory_reflection: enabled interval=%.0fs role=%s agent_id=%s",
            interval,
            self.config.agent.role,
            self.agent_id,
        )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            await self._run_reflection_once()

    # Proactive wakeup self-check prompt (operator decision 2026-06-09).
    _WAKEUP_PROMPT = (
        "Proactive self-check — you woke yourself on a timer; no operator is "
        "waiting. Read the '## Currently available' snapshot and look for work "
        "that needs attention: items in the oversight / Compliance queue, "
        "failed or idle specialists, a capability the collective lacks for a "
        "pending need. If something needs attention, take the SMALLEST useful "
        "action by emitting the right marker AFTER your </reasoning> "
        "(PROPOSE_ROUTE / PROPOSE_SPAWN / PROPOSE_INFUSE / PROPOSE_ROLE_UPDATE). "
        "If nothing needs attention, reply exactly 'nothing pending' and emit "
        "NO marker. Do not invent work — one concrete improvement, or none."
    )

    async def _proactive_wakeup_loop(self) -> None:
        """Periodic self-check so an opted-in agent stays active instead of
        only reacting to inbound tasks (operator decision 2026-06-09).

        No-op unless the active role sets ``proactive_wakeup: true`` and a
        CognitiveCore is present, so every other role is unaffected. Every
        ``wakeup_interval_s`` (floor 60s; env override ``ACC_WAKEUP_INTERVAL_S``)
        it injects a synthetic self-targeted TASK_ASSIGN that asks the agent to
        scan for work. That task flows through the normal ``_task_loop``
        pipeline, so any ``[PROPOSE_*]`` markers it emits are mode-gated by
        ``decide_dispatch`` (auto-act under AUTO, else queue on Compliance).
        Skipped while dormant — the reactive activator still wakes it on a
        real trigger, and an explicit ``/sleep`` is respected. Sleeps on the
        stop-event so shutdown is prompt.
        """
        role = self._active_role
        if self._cognitive_core is None or role is None:
            return
        if not bool(getattr(role, "proactive_wakeup", False)):
            return
        try:
            interval = float(
                os.environ.get("ACC_WAKEUP_INTERVAL_S", "")
                or getattr(role, "wakeup_interval_s", 300)
            )
        except (TypeError, ValueError):
            interval = 300.0
        interval = max(60.0, interval)  # floor: never hammer the LLM/budget
        logger.info(
            "proactive_wakeup: enabled interval=%.0fs role=%s agent_id=%s",
            interval, self.config.agent.role, self.agent_id,
        )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self._stop_event.is_set():
                break
            stress = getattr(self._cognitive_core, "stress", None)
            if bool(getattr(stress, "dormant", False)):
                logger.debug("proactive_wakeup: dormant — skipping self-check")
                continue
            try:
                await self._run_wakeup_scan_once()
            except Exception:
                logger.exception("proactive_wakeup: self-check publish failed")

    async def _run_wakeup_scan_once(self) -> None:
        """Publish one synthetic self-targeted TASK_ASSIGN asking this agent to
        scan for work. Reuses the normal task path (perception -> LLM ->
        markers -> mode-gated dispatch); ``target_agent_id`` pins it to THIS
        agent so peers ignore it. Fire-and-forget.
        """
        cid = self.config.agent.collective_id
        role = self._active_role
        mode = getattr(role, "default_operating_mode", "AUTO") or "AUTO"
        content = await self._wakeup_content(role)
        payload = {
            "signal_type": "TASK_ASSIGN",
            "task_id": uuid.uuid4().hex,
            "collective_id": cid,
            "from_agent": self.agent_id,
            "target_role": self.config.agent.role,
            "target_agent_id": self.agent_id,
            "task_type": "WAKEUP_SCAN",
            # Set both fields (like the TUI channel) — ``content`` is what
            # CognitiveCore reads; ``task_description`` is the legacy field.
            "task_description": content,
            "content": content,
            "operating_mode": mode,
            "priority": "LOW",
            "iteration_n": 0,
            "max_iterations": 1,
            "ts": time.time(),
        }
        await self.backends.signaling.publish(subject_task_assign(cid), payload)
        logger.info(
            "proactive_wakeup: published self-check (mode=%s) for %s",
            mode, self.agent_id,
        )

    async def _wakeup_content(self, role) -> str:
        """The self-check's task content: the role's own scan (``wakeup_prompt``)
        or the generic one, plus the results of its declared read-only
        prefetch (proposal 057). A failed prefetch never stops the wake-up --
        the model is told its data is missing instead."""
        prompt = (getattr(role, "wakeup_prompt", "") or "").strip() or self._WAKEUP_PROMPT
        markers = list(getattr(role, "wakeup_prefetch", None) or [])
        if not markers or self._cognitive_core is None:
            return prompt
        from acc.capability_dispatch import run_wakeup_prefetch  # noqa: PLC0415
        try:
            block = await run_wakeup_prefetch(markers, self._cognitive_core, role)
        except Exception:  # noqa: BLE001
            logger.exception("proactive_wakeup: prefetch failed")
            block = "Prefetch failed: the declared reads did not run; do not act on missing data."
        return prompt + "\n\n" + block if block else prompt

    async def _maybe_start_a2a_server(self):
        """Start the A2A inbound HTTP/JSON-RPC server (OpenSpec
        20260527-a2a-agent-interop, Phases 1b/2) when ``ACC_A2A_PORT`` is set.

        Opt-in, default off — no existing deployment is affected.  Skips when
        the agent has no active role / no CognitiveCore (dormant workers) or
        when the optional ``acc[a2a]`` extra (aiohttp) isn't installed.

        Returns the aiohttp AppRunner (caller awaits ``.cleanup()`` at
        shutdown) or ``None`` when A2A is disabled / unavailable.
        """
        try:
            from acc.a2a.server import env_base_url, env_host, env_port  # noqa: PLC0415
        except Exception as exc:  # noqa: BLE001
            logger.debug("a2a: import failed (extra not installed?): %s", exc)
            return None
        port = env_port()
        if port is None:
            return None
        role_label = str(self.config.agent.role or "").strip()
        if not role_label or role_label == "dormant":
            logger.info(
                "a2a: ACC_A2A_PORT set but agent has no active role (%r); skipping",
                role_label,
            )
            return None
        if self._cognitive_core is None or self._active_role is None:
            logger.info("a2a: ACC_A2A_PORT set but no CognitiveCore / active role; skipping")
            return None
        try:
            # build_app/start_server import aiohttp lazily, so importing the
            # module proves nothing; probe the extra itself.
            import aiohttp.web  # noqa: F401, PLC0415
            from acc.a2a.server import build_app, start_server  # noqa: PLC0415
        except ImportError as exc:
            logger.warning(
                "a2a: ACC_A2A_PORT set but the 'a2a' extra isn't installed (%s); skipping",
                exc,
            )
            return None
        host = env_host()
        base_url = env_base_url(host, port)
        app = build_app(
            core=self._cognitive_core,
            role=self._active_role,
            role_label=role_label,
            collective_id=self.config.agent.collective_id,
            agent_id=self.agent_id,
            base_url=base_url,
        )
        runner = await start_server(app, host, port)
        return runner

    async def _ensure_a2a_server(self) -> None:
        """Start the A2A server once the agent has a role to serve.

        :meth:`run` tries at boot.  An agent that booted DORMANT -- a pack role
        awaiting its package, a pool worker awaiting ROLE_ASSIGN -- had nothing
        to serve then, and nothing tried again: on bb3 (2026-11-10) five pack
        personas of an RHOAI AI Hub corpus ran ACTIVE with no agent card.  The
        heartbeat calls this every tick, so the server comes up on the first
        tick after the promotion.  One attempt per process: a no-op once it
        was tried with a role, and while the agent is still dormant.
        """
        if getattr(self, "_a2a_attempted", False):
            return
        if self._cognitive_core is None or self._active_role is None:
            return
        self._a2a_attempted = True
        try:
            self._a2a_runner = await self._maybe_start_a2a_server()
        except Exception:  # noqa: BLE001
            logger.exception("a2a: server did not start; the agent runs without an agent card")

    async def run(self) -> None:
        """Start the full agent lifecycle with all concurrent loops."""
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        await self.backends.signaling.connect()
        self._a2a_runner = await self._maybe_start_a2a_server()
        # Tried with a role: done.  Still dormant: the heartbeat tries again
        # after the promotion (_ensure_a2a_server).
        self._a2a_attempted = self._cognitive_core is not None and self._active_role is not None
        try:
            await self._register()
            # Proposal 20260530-role-proposal-assistant-agent-of-agents Phase 1 —
            # restore the Assistant's dormancy flag from Redis so a
            # container restart doesn't silently wake him.  Best-
            # effort: no-op when Redis isn't configured or when this
            # agent isn't the Assistant.
            await self._restore_dormancy_state()
            # Proposal 20260530-acc-self-improvement-policy-gradient
            # Phase 1 — wire the reward harness.  Opt-in via
            # ACC_POLICY_LAYER_ENABLED; the harness subscribes to
            # EVAL_OUTCOME / oversight_decision / alert and
            # accumulates an EWMA per reward kind.  No policy
            # updates land in SIP-P1 — this is observation only.
            await self._maybe_start_reward_harness()
            # Proposal 20260531-role-proposal-orchestrator-skills-mcp-specialist
            # Phase 1 — orchestrator-role agents build a CapabilityIndex
            # of roles + MCPs + skills, then serve queries on the
            # capability.query NATS subject (wired in _task_loop).  Cheap
            # for non-orchestrator roles (early-return on role check).
            self._maybe_build_capability_index()
            # Proposal 024 P3 — register the governed RAG document store
            # when this role opts in (document_store: true).  No-op for
            # every other role; needs a vector backend + an embedding-
            # capable LLM backend (both already built).
            self._maybe_register_document_store()
            # OKF P5 — index installed knowledge-pack bundles into the store for
            # a role that opts in (index_knowledge_packs: true).  No-op for every
            # other role; idempotent per (pack, collective).
            await self._maybe_index_knowledge_packs()
            # RDF-02 -- resolve the domain taxonomy now: a hub publishes its
            # pack for the instances bound to it, and a bound instance logs
            # which hub vocabulary its receptors will use.
            _domain_taxonomy_of(self)
            # RDF-05 -- a kg_propose call in this process sends through here.
            from acc.kg_writes import register_submitter  # noqa: PLC0415
            register_submitter(self._submit_kg_write)
            # Run heartbeat, task, role-update, bridge-result, centroid,
            # (arbiter only) oversight-decision and plan-orchestration
            # loops concurrently.  Non-arbiter agents' plan / oversight
            # subscribers return immediately because their executor /
            # queue references are None.
            await asyncio.gather(
                self._heartbeat_loop(),
                self._task_loop(),
                self._subscribe_role_updates(),
                # D-001 (PR-J) — worker-pool ROLE_ASSIGN subscription.
                # Universal: every agent listens but only promotes when
                # ``target_agent_id`` matches.  Dormant workers depend
                # on it; active workers no-op.
                self._subscribe_role_assign(),
                # PR-M (J-2) — arbiter-only worker-pool reconcile.
                # Tracks the roster from HEARTBEATs + reacts to a
                # collective.reconcile trigger.  No-ops on non-arbiters.
                self._subscribe_worker_reconcile(),
                # 20261003-assistant-orchestrated-infusion Phase 3.
                self._handover_loop(),
                self._review_loop(),
                self._subscribe_config_reload(),
                self._subscribe_bridge_results(),
                self._subscribe_centroid_updates(),
                self._subscribe_oversight_decisions(),
                self._subscribe_plan_submit(),
                self._subscribe_plan_task_completes(),
                self._subscribe_kernel_events(),
                # PR-MEM2 — out-of-band self-reflective memory loop.
                # No-ops unless ACC_REFLECTION_INTERVAL_S > 0 + a
                # CognitiveCore is present + the role opted in.
                self._reflection_loop(),
                self._curator_loop(),
                # `20260923-lessons-that-travel` -- peer lessons in (Phase 1)
                # and the inbox (Phase 6).
                self._subscribe_knowledge_share(),
                self._subscribe_agent_inbox(),
                # Phase 9 -- arbiter-only; a no-op on every other role.
                self._subscribe_route_requests(),
                self._subscribe_kg_writes(),
                # Proactive wakeup self-check (2026-06-09). No-ops unless the
                # active role sets proactive_wakeup: true (only the Assistant
                # does). Keeps an opted-in agent active instead of purely
                # reactive; markers are mode-gated (auto-act under AUTO).
                self._proactive_wakeup_loop(),
                return_exceptions=True,
            )
        finally:
            self.state = STATE_DRAINING
            logger.info("DRAINING: agent_id=%s", self.agent_id)
            if self._a2a_runner is not None:
                try:
                    await self._a2a_runner.cleanup()
                except Exception:  # noqa: BLE001
                    logger.exception("a2a: runner cleanup failed")
            await self.backends.signaling.close()

    def request_stop(self) -> None:
        """Signal all loops to exit cleanly."""
        self._stop_event.set()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    agent = Agent()

    loop = asyncio.new_event_loop()

    def _handle_signal() -> None:
        logger.info("Shutdown signal received")
        agent.request_stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _handle_signal)

    try:
        loop.run_until_complete(agent.run())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
