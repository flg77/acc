"""The mobile API -- what the acc-mobile app talks to (vault proposal 064).

A small, versioned surface under ``/api/m`` instead of the whole WebGUI API.
It is mounted only when ``ACC_WEBGUI_MOBILE`` is on, for the same reason
``/v1`` is mounted only with keys: a surface that exists advertises itself.

**Sessions are personal.** A caller sees the sessions whose owner
(:attr:`acc.sessions.SessionInfo.owner`) is the requester the WebGUI stamps on
their prompts -- ``webgui:<user>`` (:class:`acc.channels.webgui.WebPromptChannel`).
A session that belongs to someone else answers 404, not 403, so an id cannot
be probed for existence.  Operator tier does not widen this: the phone is a
personal device, and the full view stays on the WebGUI and the TUI.

Slice 1 is read-only: instance info, my sessions, one session's transcript.

Slice 2 sends turns.  A phone sleeps and drops off networks, so a turn never
holds the request open: it answers **202 with a task handle** at once, the
reply is collected in the background, and ``GET /api/m/tasks/{id}`` reports
it.  Only the caller who sent a turn can poll its handle.

Slice 3 is the event stream: ``GET /api/m/events?after=<cursor>&wait=<s>``
long-polls the caller's own ``task.progress`` and ``task.done`` events, so a
phone that dropped off the network asks for exactly what it missed.

Slice 4 is decisions: the oversight rows raised on the caller's own work,
listed, answered, and announced on the stream as ``decision.raised`` /
``decision.settled``.

Slice 5 registers devices and pushes a content-free notice when a decision is
raised on someone's work (:mod:`acc.webgui.mobile_push`).

Slice 6 pairs a device with a key on the phone: ``POST /api/m/token`` returns
a token only that key can use (DPoP), and approving a HIGH-risk decision from
a paired phone needs a biometric signature (:mod:`acc.webgui.mobile_auth`).
Every route takes either that token or the WebGUI's own sign-in.

Slice 7 adds the decisions handed to the caller (delegated), and lets an
operator hand one on.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from acc.webgui import mobile_auth
from acc.webgui.auth import ROLE_OPERATOR, Principal, _role_satisfies, require_viewer
from acc.webgui.deps import get_hub
from acc.webgui.mobile_push import PLATFORMS, DeviceStore, Notifier, public_view
from acc.webgui.routes_compat import PendingStore

logger = logging.getLogger("acc.webgui.mobile")

#: How long a sent turn keeps being waited on.  Long enough for a gate on the
#: oversight queue to be decided -- from this same phone, in a later slice.
TURN_TIMEOUT_S = 3600

#: Bumped when a response shape changes incompatibly; the app degrades on it.
API_VERSION = 1

#: The record kinds a phone renders as a conversation.
_TRANSCRIPT_KINDS = {"prompt_in": "prompt", "reply_out": "reply"}

router = APIRouter(prefix="/api/m", tags=["mobile"])


def is_enabled() -> bool:
    return os.environ.get("ACC_WEBGUI_MOBILE", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def owner_of(principal: Principal) -> str:
    """The owner string the WebGUI's prompts write for *principal*."""
    from acc.identity import from_web  # noqa: PLC0415

    return f"webgui:{from_web(principal.user, principal.role).subject}"


def _refuse(reason: str) -> HTTPException:
    return HTTPException(status_code=401, detail=reason,
                         headers={"WWW-Authenticate": 'DPoP error="invalid_token"'})


def mobile_viewer(request: Request) -> Principal:
    """The caller: a paired phone (``Authorization: DPoP <token>`` plus a
    ``DPoP`` proof), or anyone the WebGUI itself signs in.  A paired phone's
    device is left on ``request.state.mobile_device``."""
    request.state.mobile_device = None
    request.state.mobile_claims = None
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "dpop":
        return require_viewer(request)
    proof = request.headers.get("DPoP", "")
    if not token.strip() or not proof:
        raise _refuse("a DPoP token needs a DPoP proof")
    try:
        claims = mobile_auth.verify_token(token.strip())
        jkt = str(claims["cnf"]["jkt"])
        mobile_auth.verify_proof(proof, method=request.method, path=request.url.path,
                                 jkt=jkt, access_token=token.strip())
    except mobile_auth.MobileAuthError as exc:
        raise _refuse(str(exc)) from exc
    principal = Principal(user=str(claims["sub"]), role=str(claims.get("role", "viewer")))
    device = _devices.get(owner_of(principal), str(claims["did"]))
    # Removing the device, or pairing it again, ends the token.
    if device is None or device.get("dpop_jkt") != jkt:
        raise _refuse("device is no longer paired")
    request.state.mobile_device = device
    request.state.mobile_claims = claims
    return principal


def mobile_operator(principal: Principal = Depends(mobile_viewer)) -> Principal:
    if not _role_satisfies(principal.role, ROLE_OPERATOR):
        raise HTTPException(status_code=403, detail="operator role required for this action")
    return principal


@router.get("/instance")
def instance(request: Request, principal: Principal = Depends(mobile_viewer)) -> dict:
    """Who you are on this instance and which mobile API it speaks."""
    return {
        "api_version": API_VERSION,
        "auth_mode": request.app.state.auth_config.mode,
        "user": principal.user,
        "role": principal.role,
        "owner": owner_of(principal),
    }


@router.get("/sessions")
def my_sessions(
    limit: int = Query(50, ge=1, le=500),
    principal: Principal = Depends(mobile_viewer),
) -> dict:
    """The caller's sessions, newest first."""
    from acc import sessions  # noqa: PLC0415

    owner = owner_of(principal)
    mine = [info.as_dict() for info in sessions.index() if info.owner == owner]
    return {"sessions": mine[:limit], "total": len(mine)}


@router.get("/sessions/{session_id}")
def session_transcript(
    session_id: str,
    after: int = Query(-1, ge=-1),
    principal: Principal = Depends(mobile_viewer),
) -> dict:
    """One of the caller's sessions: its summary and the turns after *after*.

    ``seq`` is the record's position in the append-only trace log, so a client
    that keeps the last ``seq`` it rendered asks only for what is new.
    """
    from acc import sessions, tracelog  # noqa: PLC0415

    info = sessions.get(session_id)
    if info is None or info.owner != owner_of(principal):
        raise HTTPException(status_code=404, detail="no such session")

    records = tracelog.load_session(session_id)
    turns = []
    for seq, record in enumerate(records):
        kind = _TRANSCRIPT_KINDS.get(str(record.get("kind", "")))
        if kind is None or seq <= after:
            continue
        turns.append({
            "seq": seq,
            "kind": kind,
            "ts": record.get("ts"),
            "task_id": record.get("task_id", ""),
            "role": record.get("role", ""),
            "text": record.get("prompt" if kind == "prompt" else "reply", ""),
            "blocked": bool(record.get("blocked", False)),
        })
    return {"session": info.as_dict(), "turns": turns}


# ---------------------------------------------------------------------------
# Slice 2 -- send a turn
# ---------------------------------------------------------------------------


class TurnRequest(BaseModel):
    collective_id: str
    content: str
    target_role: str = "assistant"
    operating_mode: str = "AUTO"
    """Normalised agent-side; an unknown value becomes AUTO, the stricter gate."""


#: In-process, like ``/v1``'s handles: a restart loses them, and a second
#: replica does not see the first's.  The reply itself is never lost -- it is
#: in the session's trace log, which the transcript route reads.
_tasks = PendingStore()
#: Background waiters, held so the event loop cannot garbage-collect them.
_waiters: set[asyncio.Task] = set()


# ---------------------------------------------------------------------------
# Slice 3 -- the event stream
# ---------------------------------------------------------------------------

#: Events kept per person.  A phone that was away longer than this many events
#: is told to ``reset`` -- refetch over REST -- instead of being handed a gap.
EVENT_BUFFER = 500
#: The longest a poll may wait for something to happen.
MAX_WAIT_S = 30.0


class EventLog:
    """Per-owner events, numbered by one counter so a cursor is a single int.

    A long poll rather than a socket: a phone that drops off LTE comes back
    with its cursor and gets exactly what it missed, through any proxy.  In
    process, like the task handles -- a restart or a second replica loses the
    buffer, and the client then sees ``reset`` and refetches.
    """

    def __init__(self) -> None:
        self.seq = 0
        self._buffers: dict[str, Any] = {}
        #: The newest seq each owner has lost to the ring.
        self._evicted: dict[str, int] = {}
        self._changed: asyncio.Event | None = None
        self._changed_loop: asyncio.AbstractEventLoop | None = None

    def publish(self, owner: str, event: dict[str, Any]) -> None:
        from collections import deque  # noqa: PLC0415

        self.seq += 1
        event = {"seq": self.seq, **event}
        buf = self._buffers.setdefault(owner, deque(maxlen=EVENT_BUFFER))
        if len(buf) == buf.maxlen:
            self._evicted[owner] = buf[0]["seq"]
        buf.append(event)
        if self._changed is not None:
            self._changed.set()
            self._changed = None

    def since(self, owner: str, after: int) -> tuple[list[dict[str, Any]], bool]:
        """Events newer than *after*, and whether some were already dropped."""
        events = [e for e in self._buffers.get(owner, ()) if e["seq"] > after]
        return events, after < self._evicted.get(owner, 0)

    async def wait(self, timeout: float) -> None:
        """Return when anyone's event is published, or after *timeout*."""
        loop = asyncio.get_running_loop()
        if self._changed is None or self._changed_loop is not loop:
            self._changed, self._changed_loop = asyncio.Event(), loop
        try:
            await asyncio.wait_for(self._changed.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass


_events = EventLog()


@router.get("/events")
async def events(
    after: int = Query(0, ge=0),
    wait: float = Query(0.0, ge=0.0, le=MAX_WAIT_S),
    principal: Principal = Depends(mobile_viewer),
) -> dict:
    """The caller's events after cursor *after*, waiting up to *wait* seconds
    when there are none yet.  Keep the returned ``cursor`` for the next poll."""
    owner = owner_of(principal)
    deadline = asyncio.get_running_loop().time() + wait
    found, reset = _events.since(owner, after)
    # Someone else's event wakes every poll; keep waiting until it is ours.
    while not found and not reset:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await _events.wait(remaining)
        found, reset = _events.since(owner, after)
    return {"events": found, "cursor": max(after, _events.seq), "reset": reset}


def _finish(task_id: str, status: str, result: dict | None = None) -> None:
    """Resolve a handle and tell its owner's event stream."""
    _tasks.resolve(task_id, status=status, result=result)
    record = _tasks.get(task_id)
    if record is not None:
        _events.publish(record["owner"], {
            "type": "task.done", "task_id": task_id,
            "session_id": record["session_id"], "status": status,
        })


async def _collect(channel: Any, task_id: str) -> None:
    """Wait for the reply to a sent turn and resolve its handle."""
    try:
        reply = await channel.receive(task_id, timeout=TURN_TIMEOUT_S)
    except asyncio.TimeoutError:
        _finish(task_id, "expired")
        return
    except Exception:  # noqa: BLE001 -- a background waiter must not escape
        logger.exception("mobile: waiting on task %s failed", task_id)
        _finish(task_id, "failed")
        return
    finally:
        await channel.close()
    _finish(
        task_id,
        "refused" if reply.blocked else "completed",
        {
            "output": reply.output,
            "agent_id": reply.agent_id,
            "blocked": reply.blocked,
            "block_reason": reply.block_reason,
            "heading": getattr(reply, "heading", None),
            "asks": getattr(reply, "asks", None),
        },
    )


async def _send_turn(
    request: Request, principal: Principal, req: TurnRequest, session_id: str,
) -> JSONResponse:
    from acc.channels.webgui import WebPromptChannel  # noqa: PLC0415

    obs = get_hub(request).observer(req.collective_id)
    if obs is None:
        raise HTTPException(status_code=404,
                            detail=f"collective {req.collective_id!r} not observed")
    channel = WebPromptChannel(
        obs, collective_id=req.collective_id,
        from_agent=f"webgui:{principal.user}",
        user=principal.user, role=principal.role,
    )
    owner = owner_of(principal)

    def on_progress(data: dict) -> None:
        progress = data.get("progress") or {}
        _events.publish(owner, {
            "type": "task.progress",
            "task_id": str(data.get("task_id", "")),
            "session_id": session_id,
            "step": progress.get("current_step"),
            "total": progress.get("total_steps_estimated"),
            "label": progress.get("step_label", ""),
        })

    try:
        task_id = await channel.send(
            prompt=req.content,
            target_role=req.target_role,
            session_id=session_id,
            operating_mode=req.operating_mode,
            on_progress=on_progress,
        )
    except Exception:
        await channel.close()
        raise
    _tasks.put(task_id, {"status": "running", "owner": owner, "session_id": session_id})
    waiter = asyncio.create_task(_collect(channel, task_id))
    _waiters.add(waiter)
    waiter.add_done_callback(_waiters.discard)
    return JSONResponse(status_code=202, content={
        "task_id": task_id, "session_id": session_id, "status": "running",
    })


@router.post("/sessions")
async def new_session(
    req: TurnRequest,
    request: Request,
    principal: Principal = Depends(mobile_operator),
) -> JSONResponse:
    """Start a conversation.  The server names it, so a client cannot pick an
    id that someone else's session already uses."""
    return await _send_turn(request, principal, req, f"sess-{uuid.uuid4().hex[:12]}")


@router.post("/sessions/{session_id}/turn")
async def send_turn(
    session_id: str,
    req: TurnRequest,
    request: Request,
    principal: Principal = Depends(mobile_operator),
) -> JSONResponse:
    """The next turn of one of the caller's sessions."""
    from acc import sessions  # noqa: PLC0415

    info = sessions.get(session_id)
    if info is None or info.owner != owner_of(principal):
        raise HTTPException(status_code=404, detail="no such session")
    return await _send_turn(request, principal, req, session_id)


@router.get("/tasks/{task_id}")
def task_status(task_id: str, principal: Principal = Depends(mobile_viewer)) -> dict:
    """What became of a sent turn.  Someone else's handle answers 404."""
    record = _tasks.get(task_id)
    if record is None or record.get("owner") != owner_of(principal):
        raise HTTPException(status_code=404, detail="no such task")
    return {
        "task_id": task_id,
        "session_id": record["session_id"],
        "status": record["status"],
        "result": record.get("result"),
    }


# ---------------------------------------------------------------------------
# Slice 4 -- decisions
# ---------------------------------------------------------------------------
#
# A decision is a row on a collective's oversight queue: a gated tool call, or
# a question the agent asked.  The arbiter's heartbeat lists every pending row
# with its ``requester`` (``agent._panel_fields``) -- the same
# ``webgui:<user>`` a session's owner is -- so "my decisions" are the rows
# raised on my own work.
#
# Slice 7 adds the rows handed to me (``20260925-decisions-that-wait-and-
# move``, UX-06): a row whose latest delegation names me, or my tier, is mine
# to look at too.  Delegation is visibility, never authority -- it does not
# narrow who may decide -- so the requester keeps seeing a row they handed on.

#: Delegation targets that are tiers rather than people (``acc.identity.Tier``).
_TIERS = frozenset({"viewer", "requester", "operator"})


def _delegation(item: dict) -> tuple[str, str]:
    """The row's latest delegation: ``(to, by)``, or ``("", "")``."""
    for entry in reversed(item.get("delegations") or []):
        if isinstance(entry, dict) and str(entry.get("to", "")).strip():
            return str(entry["to"]).strip(), str(entry.get("by", ""))
    return "", ""


def _decision_view(cid: str, item: dict) -> dict:
    """The row as a phone shows it -- the heartbeat's public surface only."""
    to, by = _delegation(item)
    return {
        "oversight_id": str(item.get("oversight_id", "")),
        "collective_id": cid,
        "task_id": str(item.get("task_id", "")),
        "summary": str(item.get("summary", "")),
        "risk_level": str(item.get("risk_level", "")),
        "submitted_at_ms": int(item.get("submitted_at_ms", 0) or 0),
        # The absolute deadline; an unanswered row is rejected at it.
        "decide_by_ms": int(item.get("timeout_ms", 0) or 0),
        "required_approvals": int(item.get("required_approvals", 1) or 1),
        "approvals": len(item.get("approvals") or []),
        "question": item.get("question") or None,
        "evidence": list(item.get("evidence") or []),
        "delegated_to": to or None,
        "delegated_by": by or None,
    }


def _pending(data: dict | None) -> dict[str, dict]:
    return {
        str(item["oversight_id"]): item
        for item in (data or {}).get("oversight_pending_items") or []
        if isinstance(item, dict) and item.get("oversight_id")
    }


def _relation(item: dict, owner: str, tier: str) -> str:
    """``mine`` (raised on my work), ``delegated`` (handed to me or my tier), or ``""``."""
    from acc.tui.acc_prompt import is_for_viewer  # noqa: PLC0415

    if item.get("requester") == owner:
        return "mine"
    to, _ = _delegation(item)
    return "delegated" if is_for_viewer(to, owner, tier) else ""


def _audience(item: dict) -> dict[str, str]:
    """Who a row is for, as ``{owner: relation}``.  A row handed to a tier
    reaches the people at that tier who registered a phone -- the stream and
    push know no one else; ``GET /decisions`` still shows it to everyone there."""
    from acc.attribution import person_of  # noqa: PLC0415

    out: dict[str, str] = {}
    to, _ = _delegation(item)
    if to.lower() in _TIERS:
        try:
            for owner in _devices.owners_at_tier(to.lower()):
                out[owner] = "delegated"
        except Exception:  # noqa: BLE001 -- a broken registry must not stop the stream
            logger.exception("mobile: device registry unreadable")
    elif to:
        out[person_of(to) or to] = "delegated"
    if item.get("requester"):
        out[str(item["requester"])] = "mine"
    return out


class DecisionWatcher:
    """Turns successive snapshots into events on the stream of everyone a row
    is for (:func:`_audience`):

    * ``decision.raised`` when a row reaches someone -- raised on their work,
      or handed to them -- with their ``relation`` to it;
    * ``decision.delegated`` to everyone who had it, when it is handed on;
    * ``decision.settled`` to everyone who had it, when it leaves the queue.

    The first snapshot after a start raises every row already pending: a phone
    that reconnects must learn what is waiting for it.  Clients key on
    ``oversight_id``, so seeing a row raised twice is harmless.
    """

    def __init__(self) -> None:
        self._previous: dict[str, dict[str, tuple[dict, dict[str, str]]]] = {}

    def on_snapshot(self, cid: str, data: dict) -> None:
        before = self._previous.get(cid, {})
        now: dict[str, tuple[dict, dict[str, str]]] = {}
        raised: dict[str, int] = {}
        for oid, item in _pending(data).items():
            audience = _audience(item)
            now[oid] = (item, audience)
            old_item, old_audience = before.get(oid, (None, {}))
            if old_item is not None and _delegation(old_item) != _delegation(item):
                to, by = _delegation(item)
                for owner in old_audience:
                    _events.publish(owner, {"type": "decision.delegated", "oversight_id": oid,
                                            "collective_id": cid, "to": to, "by": by})
            for owner, relation in audience.items():
                if owner in old_audience:
                    continue
                _events.publish(owner, {"type": "decision.raised", "relation": relation,
                                        **_decision_view(cid, item)})
                raised[owner] = raised.get(owner, 0) + 1
        self._previous[cid] = now
        # Slice 5 -- one content-free push per person per snapshot.
        for owner, count in raised.items():
            _notifier.notify(owner, "decision", count)
        recent = {
            str(r.get("oversight_id")): r
            for r in (data or {}).get("oversight_recent_items") or []
            if isinstance(r, dict)
        }
        for oid, (item, audience) in before.items():
            if oid in now:
                continue
            settled = recent.get(oid, {})
            for owner in audience:
                _events.publish(owner, {
                    "type": "decision.settled",
                    "oversight_id": oid,
                    "collective_id": cid,
                    "task_id": str(item.get("task_id", "")),
                    # "" when the row left the queue without appearing in the
                    # recent list (it expired between heartbeats, say).
                    "status": str(settled.get("status", "")),
                    "answer": str(settled.get("answer", "")),
                })


_devices = DeviceStore()
_notifier = Notifier(_devices)
_watcher = DecisionWatcher()


def attach(hub: Any) -> None:
    """Feed the hub's snapshots to the decision watcher (``create_app``)."""
    hub.add_snapshot_listener(_watcher.on_snapshot)


def _tier_of(principal: Principal) -> str:
    from acc.identity import from_web  # noqa: PLC0415

    return str(from_web(principal.user, principal.role).tier)


def _my_decisions(hub: Any, principal: Principal) -> list[tuple[str, dict, str]]:
    """``(collective, row, relation)`` for every pending row that is for the caller."""
    owner, tier = owner_of(principal), _tier_of(principal)
    out = []
    for cid in hub.collective_ids():
        for item in _pending(hub.latest(cid)).values():
            relation = _relation(item, owner, tier)
            if relation:
                out.append((cid, item, relation))
    return out


@router.get("/decisions")
def my_decisions(request: Request, principal: Principal = Depends(mobile_viewer)) -> dict:
    """The decisions waiting on the caller's own work, and those handed to
    them, oldest first."""
    rows = [{**_decision_view(cid, item), "relation": relation}
            for cid, item, relation in _my_decisions(get_hub(request), principal)]
    rows.sort(key=lambda r: r["submitted_at_ms"])
    return {"decisions": rows}


class DecisionRequest(BaseModel):
    collective_id: str
    decision: str  # APPROVE | REJECT (validated by OversightRequest) | DELEGATE
    reason: str = ""
    answer: str = ""
    #: With ``DELEGATE``: a person (``webgui:alice``) or a tier (``operator``).
    delegate_to: str = Field(default="", max_length=128)


_DELEGATE_TO = re.compile(r"^[A-Za-z0-9_.:@/-]{1,128}$")


@router.post("/decisions/{oversight_id}")
async def decide(
    oversight_id: str,
    req: DecisionRequest,
    request: Request,
    principal: Principal = Depends(mobile_operator),
) -> dict:
    """Approve, reject, answer or hand on a decision that is for the caller.

    Published exactly as the WebGUI's Compliance screen does
    (``routes_action.oversight_decision``), so the queue and the audit record
    cannot tell the two apart.  A row that is not for the caller -- raised on
    someone else's work and not handed to them -- answers 404, like one that
    does not exist.

    ``DELEGATE`` hands the row to ``delegate_to`` with ``reason`` as the note,
    as ``acc-cli oversight delegate`` does: it stays pending, and anyone who
    could decide it still can.  Handing on approves nothing, so it needs no
    step-up.
    """
    from pydantic import ValidationError  # noqa: PLC0415

    from acc.webgui.routes_action import (  # noqa: PLC0415
        OversightRequest, publish_oversight_decision,
    )

    hub = get_hub(request)
    mine = {
        (cid, str(item["oversight_id"])): item
        for cid, item, _ in _my_decisions(hub, principal)
    }
    item = mine.get((req.collective_id, oversight_id))
    if item is None:
        raise HTTPException(status_code=404, detail="no such decision")
    device = request.state.mobile_device
    device_id = str(device["device_id"]) if device else ""
    if req.decision.upper() == "DELEGATE":
        to = req.delegate_to.strip()
        if not _DELEGATE_TO.match(to):
            raise HTTPException(status_code=422,
                                detail="delegate_to must name a person or a tier")
        # Validated here, not by OversightRequest: its pattern is the WebGUI's.
        body = OversightRequest.model_construct(
            collective_id=req.collective_id, oversight_id=oversight_id,
            decision="DELEGATE", reason=req.reason[:500], answer="",
        )
        return await publish_oversight_decision(body, hub, principal, device_id=device_id,
                                                delegate_to=to)
    try:
        body = OversightRequest(
            collective_id=req.collective_id, oversight_id=oversight_id,
            decision=req.decision, reason=req.reason, answer=req.answer,
        )
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from exc
    if device is not None:
        _check_step_up(request, device, item, body)
    return await publish_oversight_decision(body, hub, principal, device_id=device_id)


def _check_step_up(request: Request, device: dict, item: dict, body: Any) -> None:
    """A paired phone approving a HIGH-risk row signs it with its biometric
    key (``ACC-Step-Up`` header).  Rejecting never needs it.

    Only paired phones are asked: whoever signs in to the WebGUI directly can
    approve on its Compliance screen anyway, and the step-up is about the phone
    in someone else's hand.
    """
    if body.decision.upper() != "APPROVE":
        return
    if str(item.get("risk_level", "")).upper() not in mobile_auth.STEP_UP_RISKS:
        return
    jwk = device.get("step_up_jwk")
    if not jwk:
        raise HTTPException(status_code=403, detail="step_up_unavailable: this phone has no "
                            "biometric key; approve on the WebGUI or pair it again with one")
    signature = request.headers.get("ACC-Step-Up", "")
    if not signature:
        raise HTTPException(status_code=403, detail="step_up_required")
    try:
        mobile_auth.verify_step_up(signature, jwk=jwk, oversight_id=body.oversight_id,
                                   decision=body.decision, answer=body.answer)
    except mobile_auth.MobileAuthError as exc:
        raise HTTPException(status_code=403, detail=f"step_up_refused: {exc}") from exc


# ---------------------------------------------------------------------------
# Slice 5 -- devices
# ---------------------------------------------------------------------------


class DeviceRequest(BaseModel):
    platform: str
    push_token: str
    name: str = ""


@router.post("/devices", status_code=201)
def register_device(req: DeviceRequest, request: Request,
                    principal: Principal = Depends(mobile_viewer)) -> dict:
    """Register the caller's phone for notices.  A viewer may: being told a
    decision waits is not deciding it.  A paired phone registering again
    updates itself, so a new push token keeps its pairing."""
    if req.platform not in PLATFORMS:
        raise HTTPException(status_code=422, detail=f"platform must be one of {list(PLATFORMS)}")
    token = req.push_token.strip()
    if not token or len(token) > 4096:
        raise HTTPException(status_code=422, detail="push_token must be 1-4096 characters")
    try:
        paired = request.state.mobile_device
        device = _devices.register(owner_of(principal), platform=req.platform,
                                   push_token=token, name=req.name.strip()[:64],
                                   device_id=paired["device_id"] if paired else None,
                                   tier=_tier_of(principal))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return public_view(device)


@router.get("/devices")
def my_devices(principal: Principal = Depends(mobile_viewer)) -> dict:
    return {"devices": [public_view(d) for d in _devices.for_owner(owner_of(principal))],
            "push_enabled": Notifier.enabled()}


@router.delete("/devices/{device_id}", status_code=204)
def remove_device(device_id: str, principal: Principal = Depends(mobile_viewer)) -> None:
    """Stop notifying a phone -- a lost one, say.  Someone else's is 404."""
    if not _devices.remove(owner_of(principal), device_id):
        raise HTTPException(status_code=404, detail="no such device")


# ---------------------------------------------------------------------------
# Slice 6 -- pairing a phone, and its tokens
# ---------------------------------------------------------------------------


class PairRequest(BaseModel):
    device_id: str = ""
    #: The biometric-gated public key (EC P-256 JWK), when the phone has one.
    step_up_jwk: dict | None = None


@router.post("/token")
def token(request: Request, req: PairRequest = Body(default_factory=PairRequest),
          principal: Principal = Depends(mobile_viewer)) -> dict:
    """Pair a device, or refresh a paired phone's token.

    **Pairing**: signed in the usual way, naming one of the caller's devices,
    with a ``DPoP`` proof whose key becomes the device's.  Pairing again
    replaces the keys and ends every token bound to the old ones.

    **Refresh**: ``Authorization: DPoP <token>`` and a proof, as on any call.
    A new token, until :data:`mobile_auth.SESSION_MAX_S` after the sign-in
    that paired the phone; after that, 401 and the phone pairs again.
    """
    import time  # noqa: PLC0415

    claims = request.state.mobile_claims
    if claims is not None:  # refresh
        if time.time() - int(claims["auth_time"]) > mobile_auth.SESSION_MAX_S:
            raise _refuse("sign in again")
        return mobile_auth.mint(user=principal.user, role=principal.role,
                                device_id=str(claims["did"]), jkt=str(claims["cnf"]["jkt"]),
                                auth_time=int(claims["auth_time"]))
    owner = owner_of(principal)
    if not req.device_id or _devices.get(owner, req.device_id) is None:
        raise HTTPException(status_code=404, detail="no such device")
    proof = request.headers.get("DPoP", "")
    if not proof:
        raise HTTPException(status_code=400, detail="pairing needs a DPoP proof")
    try:
        jkt, _ = mobile_auth.verify_proof(proof, method=request.method, path=request.url.path)
        step_up = (mobile_auth.public_ec_jwk(req.step_up_jwk)
                   if req.step_up_jwk is not None else None)
    except mobile_auth.MobileAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if step_up is not None and mobile_auth.thumbprint(step_up) == jkt:
        raise HTTPException(status_code=400,
                            detail="the step-up key must not be the DPoP key")
    _devices.bind(owner, req.device_id, dpop_jkt=jkt, step_up_jwk=step_up)
    return mobile_auth.mint(user=principal.user, role=principal.role, device_id=req.device_id,
                            jkt=jkt, auth_time=int(time.time()))
