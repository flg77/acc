"""Settle a delegated task on its outcome, not on its first reply.

A task the assistant hands to a specialist completes several times under one
task id: the assistant's own reply (which is only the hand-off marker), the
specialist's answer, the assistant's review turn, and a refine round or two.
:meth:`acc.channels.tui.TUIPromptChannel.receive` resolves on the first of
those, which is right for a person following the thread in the prompt pane and
wrong for a caller that wants one answer.

:class:`TaskSettler` is fed every ``TASK_COMPLETE`` and
``ASSISTANT_PROPOSAL_OUTCOME`` of one task and says when the task has settled
and how:

=====================================================  ======================
Event                                                  Result
=====================================================  ======================
assistant reply that executed no hand-off              completed: that reply
assistant reply that executed a hand-off               keep waiting
``review_accepted`` + the review turn's reply          completed: the review reply
``review_refine``                                      keep waiting (next round)
``review_escalated`` + the review turn's reply         refused: the reason
``handover_parked`` / ``handover_dropped``             failed: role not staffed
``proposal_dispatch_failed``                           failed: the reason
a blocked assistant reply                              refused: the block reason
=====================================================  ======================

It is pure -- no bus, no clock -- so each row is a unit test.  Only the compat
endpoint's eval mode uses it (``openspec/changes/20261111-compat-eval-mode``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from acc.assistant_proposal import _RE_FENCED_BLOCK, _normalize_marker_delimiters

COMPLETED = "completed"
REFUSED = "refused"
FAILED = "failed"

# How a task settled (``Settled.settled_by``).
BY_REPLY = "assistant_reply"
BY_DECLINED_ONLY = "declined_only"
BY_REVIEW_ACCEPTED = "review_accepted"
BY_REVIEW_ESCALATED = "review_escalated"
BY_BLOCKED = "blocked"

_FAILURE_TRIGGERS = ("handover_parked", "handover_dropped", "proposal_dispatch_failed")

_RE_REASONING = re.compile(r"<(reasoning|think)>.*?</\1>", re.IGNORECASE | re.DOTALL)
#: A closing tag with no opener: the model dropped the opening tag, and what
#: precedes the tag is the reasoning.
_RE_REASONING_TAIL = re.compile(r"\A.*</(?:reasoning|think)>", re.IGNORECASE | re.DOTALL)
_RE_MARKER = re.compile(
    r"\[(?:PROPOSE_[A-Z_]+|REVIEW|NOTE_FOR_ASSISTANT)(?::[^\]]*)?\]"
)


def clean_answer(text: str) -> str:
    """The answer in a reply, without what is addressed to the collective.

    Removes ``<reasoning>`` / ``<think>`` blocks, ``PROPOSE_*`` markers (the
    three delimiter forms the proposal parser accepts), the review verdict and
    the notes a specialist leaves for the assistant.  Fenced code blocks are
    left alone: a fence is how a reply shows an example, and the parser does
    not act on it either.

    It removes what is *marked*.  Reasoning a model writes as plain prose
    before its answer cannot be told from the answer here.
    """
    if not text:
        return ""
    parts: list[str] = []
    last = 0
    for fence in _RE_FENCED_BLOCK.finditer(text):
        parts.append(_clean_prose(text[last:fence.start()]))
        parts.append(fence.group(0))
        last = fence.end()
    parts.append(_clean_prose(text[last:]))
    return re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()


def _clean_prose(text: str) -> str:
    text = _RE_REASONING.sub("", text)
    text = _RE_REASONING_TAIL.sub("", text)
    text = _RE_MARKER.sub("", _normalize_marker_delimiters(text))
    # A line that held only a marker leaves trailing blanks behind.
    return re.sub(r"[ \t]+\n", "\n", text)


def _usage_of(data: dict) -> dict[str, int] | None:
    raw = data.get("usage")
    if not isinstance(raw, dict):
        return None
    try:
        prompt = int(raw.get("prompt_tokens", 0) or 0)
        completion = int(raw.get("completion_tokens", 0) or 0)
        total = int(raw.get("total_tokens", 0) or 0) or prompt + completion
    except (TypeError, ValueError):
        return None
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total}


@dataclass
class Settled:
    """How one task ended, and what it took to get there."""

    status: str                      # completed | refused | failed
    settled_by: str
    answer: str = ""
    reason: str = ""
    turns: list[dict[str, Any]] = field(default_factory=list)
    executed: list[str] = field(default_factory=list)
    declined: list[dict[str, str]] = field(default_factory=list)
    review_rounds: int = 0
    #: Summed over every turn; ``None`` when any turn reported none ("unknown"
    #: must not read as a smaller number).
    usage: dict[str, int] | None = None

    def extension(self) -> dict[str, Any]:
        """The ``acc`` field of an eval-mode response: how ACC answered."""
        return {
            "mode": "eval",
            "turns": self.turns,
            "executed": self.executed,
            "declined": self.declined,
            "review_rounds": self.review_rounds,
            "settled_by": self.settled_by,
        }


class TaskSettler:
    """The state of one task between its first event and its outcome.

    Args:
        origin_role: The role the task was sent to.  Its own completions do
            not name a role (only a hand-off's completion does), so the
            ``turns`` list takes it from here.
    """

    def __init__(self, origin_role: str = "assistant") -> None:
        self._origin_role = origin_role
        self.settled: Settled | None = None
        self._turns: list[dict[str, Any]] = []
        self._usages: list[dict[str, int] | None] = []
        self._executed: list[str] = []
        self._declined: list[dict[str, str]] = []
        self._rounds = 0
        self._open = 0                       # hand-offs without a verdict yet
        self._verdicts: dict[str, tuple[str, str]] = {}
        self._review_replies: dict[str, str] = {}
        self._accepted: list[str] = []

    # ------------------------------------------------------------------

    def feed(self, data: dict) -> Settled | None:
        """Take one event of the task; return the outcome once there is one.

        Events after the task settled are ignored: a late completion must not
        turn a failure into an answer.
        """
        if self.settled is not None or not isinstance(data, dict):
            return self.settled
        signal = str(data.get("signal_type") or "")
        if signal == "TASK_COMPLETE":
            self._on_complete(data)
        elif signal == "ASSISTANT_PROPOSAL_OUTCOME":
            self._on_outcome(data)
        return self.settled

    # ------------------------------------------------------------------

    def _on_complete(self, data: dict) -> None:
        usage = _usage_of(data)
        self._usages.append(usage)
        self._turns.append({
            "role": str(data.get("role") or self._origin_role),
            "agent_id": str(data.get("agent_id") or ""),
            "tokens": usage["total_tokens"] if usage else None,
        })
        block = data.get("handover_block")
        if isinstance(block, dict) and block.get("id"):
            return  # a specialist's answer: the assistant reviews it next

        for item in data.get("proposals_declined") or []:
            if isinstance(item, dict):
                self._declined.append({k: str(item.get(k) or "") for k in ("kind", "summary", "reason")})
        if data.get("blocked"):
            self._settle(REFUSED, BY_BLOCKED, reason=str(data.get("block_reason") or "blocked"))
            return

        # Counted before a review reply is applied: a review turn can itself
        # hand the task on, and that hand-off must be waited for too.
        executed = [str(k) for k in data.get("proposals_executed") or []]
        self._executed.extend(executed)
        routes = executed.count("route")
        self._open += routes

        review = data.get("review_of")
        if isinstance(review, dict) and review.get("id"):
            rid = str(review["id"])
            self._review_replies[rid] = str(data.get("output") or "")
            self._apply_verdict(rid)
            return
        if routes:
            return
        self._settle(
            COMPLETED, BY_DECLINED_ONLY if self._declined else BY_REPLY,
            answer=clean_answer(str(data.get("output") or "")),
        )

    def _on_outcome(self, data: dict) -> None:
        trigger = str(data.get("trigger") or "")
        role = str(data.get("role") or "")
        reason = str(data.get("reason") or "")
        if trigger in ("review_accepted", "review_escalated"):
            self._verdicts[str(data.get("proposal_id") or "")] = (trigger, reason)
            self._apply_verdict(str(data.get("proposal_id") or ""))
        elif trigger == "review_refine":
            self._rounds += 1
            self._executed.append("route")
        elif trigger in _FAILURE_TRIGGERS:
            if trigger == "handover_parked" or reason == "not_staffed":
                reason = f"role {role or '?'} is not staffed in this collective"
            elif trigger == "handover_dropped":
                reason = f"the hand-off to {role or '?'} was dropped: {reason or 'no reason given'}"
            self._settle(FAILED, trigger, reason=reason or "the hand-off could not be dispatched")

    def _apply_verdict(self, rid: str) -> None:
        """A verdict settles once the review turn that gave it has completed:
        the review reply is the answer, and its tokens belong to the task."""
        if rid not in self._verdicts or rid not in self._review_replies:
            return
        trigger, reason = self._verdicts.pop(rid)
        reply = self._review_replies.pop(rid)
        if trigger == "review_escalated":
            self._settle(REFUSED, BY_REVIEW_ESCALATED,
                         reason=reason or "the review was escalated; an eval has no one to decide")
            return
        self._accepted.append(clean_answer(reply))
        self._open = max(0, self._open - 1)
        if self._open == 0:
            self._settle(COMPLETED, BY_REVIEW_ACCEPTED, answer="\n\n".join(a for a in self._accepted if a))

    def _settle(self, status: str, by: str, *, answer: str = "", reason: str = "") -> None:
        usage: dict[str, int] | None = None
        if self._usages and all(u is not None for u in self._usages):
            usage = {
                key: sum(u[key] for u in self._usages if u)
                for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            }
        self.settled = Settled(
            status=status, settled_by=by, answer=answer, reason=reason,
            turns=list(self._turns), executed=list(self._executed),
            declined=list(self._declined), review_rounds=self._rounds, usage=usage,
        )
