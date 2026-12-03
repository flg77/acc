"""The ``EVAL`` operating mode: what an evaluation run may do on its own.

An eval client measures the collective, so the assistant's delegation has to
run without a person -- and nothing else may.  ``EVAL`` executes a hand-off
(``route``, and the refine rounds of its review) and **declines** every other
proposal kind: a spawn or an infuse would change the system being measured,
and the rest need a human who is not there.

"Declined" is not "queued".  A declined proposal is recorded
(``eval_declined``) and creates no oversight item and no plan card; an eval
run must leave the operator's queue as it found it.

Change: ``openspec/changes/20261111-compat-eval-mode``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from acc.assistant_proposal import (
    DISPATCH_DECLINE,
    DISPATCH_EXECUTE,
    PROPOSAL_KINDS,
    PROPOSAL_ROUTE,
    AssistantProposal,
    _dispatch_route,
    decide_dispatch,
)
from acc.operating_modes import (
    ALL_MODES,
    MODE_ASK_ONCE,
    MODE_AUTO,
    MODE_EVAL,
    MODE_LABELS,
    normalise,
    should_gate_invocation,
)

# ---------------------------------------------------------------------------
# The mode
# ---------------------------------------------------------------------------


class TestTheMode:
    def test_eval_is_a_known_mode(self):
        assert normalise("eval") == MODE_EVAL

    def test_eval_is_not_offered_to_an_operator(self):
        """``ALL_MODES`` is what the surfaces offer (the web GUI's list is
        tested against it) and ``MODE_LABELS`` names them.  EVAL is in
        neither: an operator has no use for a mode that asks them nothing."""
        assert MODE_EVAL not in ALL_MODES
        assert MODE_EVAL not in MODE_LABELS

    @pytest.mark.parametrize("risk,target,expected", [
        ("LOW", "read_file", False),
        ("CRITICAL", "read_file", True),       # CRITICAL is asked in every mode
        ("LOW", "shell_exec", True),           # system access
        ("LOW", "gmail_send", True),           # acts on the user's behalf
    ])
    def test_capability_gates_are_auto_s_gates(self, risk, target, expected):
        """EVAL changes what happens to *proposals*.  A capability call is
        gated exactly as under AUTO -- eval mode opens no gate."""
        kw = dict(kind="skill", target=target, risk_level=risk)
        assert should_gate_invocation(MODE_EVAL, **kw) is expected
        assert should_gate_invocation(MODE_EVAL, **kw) == should_gate_invocation(MODE_AUTO, **kw)


# ---------------------------------------------------------------------------
# The dispatch policy -- every kind
# ---------------------------------------------------------------------------


class TestDispatchPolicy:
    def test_a_hand_off_executes(self):
        assert decide_dispatch(MODE_EVAL, PROPOSAL_ROUTE) == DISPATCH_EXECUTE

    @pytest.mark.parametrize("kind", sorted(PROPOSAL_KINDS - {PROPOSAL_ROUTE}))
    def test_every_other_kind_is_declined(self, kind):
        """spawn, infuse, role_update, publish, role_gap, kg_share, plan and
        all four lifecycle actions (operator, 2026-11-11: roles are staffed
        before the run)."""
        assert decide_dispatch(MODE_EVAL, kind) == DISPATCH_DECLINE

    def test_an_unknown_kind_is_declined_not_queued(self):
        """Every other mode queues what it does not recognise.  An eval has
        nobody to ask, and a queued item is exactly what it must not leave."""
        assert decide_dispatch(MODE_EVAL, "shut_down_nats") == DISPATCH_DECLINE

    def test_the_policy_never_queues_or_plans(self):
        decisions = {decide_dispatch(MODE_EVAL, k) for k in PROPOSAL_KINDS}
        assert decisions == {DISPATCH_EXECUTE, DISPATCH_DECLINE}

    @pytest.mark.parametrize("mode", list(ALL_MODES))
    def test_no_other_mode_ever_declines(self, mode):
        """Decline exists for EVAL only; every other mode's table is as it was."""
        assert DISPATCH_DECLINE not in {decide_dispatch(mode, k) for k in PROPOSAL_KINDS}


# ---------------------------------------------------------------------------
# The agent: decline, record, and leave the queue alone
# ---------------------------------------------------------------------------


EVAL_TASK = {
    "task_id": "task-1",
    "operating_mode": "EVAL",
    "requested_by": "compat:inspect-evals",
    "requester_subject": "inspect-evals",
    "requester_source": "compat_endpoint",
    "requester_tier": "requester",
    "requester_ceiling": "MEDIUM",
    "requester_scope": "eval:run-7",
}


def _agent(*, roster=None, may_dispatch=True, stale_roster=False):
    """An Agent stand-in carrying only what the proposal handlers touch."""
    from acc.agent import Agent

    agent = MagicMock()
    agent.agent_id = "assistant-1"
    agent.config.agent.role = "assistant"
    agent.config.agent.collective_id = "sol-01"
    agent._active_role = SimpleNamespace(default_operating_mode="ASK_ONCE")
    agent._redis = None
    agent.backends.signaling.publish = AsyncMock()
    agent._oversight_queue = MagicMock()
    agent._oversight_queue.submit = AsyncMock(return_value="ov-1")
    agent._oversight_queue.pending = AsyncMock(return_value=[])
    agent._oversight_queue.record_auto_approved = AsyncMock(return_value="ov-auto")
    agent._may_dispatch_proposal = MagicMock(return_value=may_dispatch)
    agent._cognitive_core._perception = (
        None if roster is None
        else SimpleNamespace(roster=roster, stale_roster=stale_roster)
    )
    for name in (
        "_handle_assistant_proposals", "_record_auto_approved",
        "_record_eval_declined", "_eval_route_failed", "_publish_eval_outcome",
        "_eval_routes_that_can_go", "_act_on_review",
        "_review_task_for", "_review_max_rounds",
    ):
        setattr(agent, name, getattr(Agent, name).__get__(agent))
    return agent


def _published(agent, signal_type=None, trigger=None):
    out = []
    for call in agent.backends.signaling.publish.await_args_list:
        payload = call.args[1]
        if isinstance(payload, (bytes, bytearray)):
            payload = json.loads(payload)
        if signal_type and payload.get("signal_type") != signal_type:
            continue
        if trigger and payload.get("trigger") != trigger:
            continue
        out.append(payload)
    return out


def _proposal(kind, **params):
    return AssistantProposal(
        kind=kind, params=params, summary=f"{kind} {params}", rationale="because",
        collective_id="sol-01", agent_id="assistant-1", task_id="task-1",
        goal_text="what is 17*3?",
    )


def _result(executed=(), declined=(), queued=(), output=""):
    return SimpleNamespace(
        assistant_proposals_executed=list(executed),
        assistant_proposals_declined=list(declined),
        assistant_proposals_queued=list(queued),
        output=output,
    )


@pytest.fixture(autouse=True)
def _no_tracelog(monkeypatch, tmp_path):
    monkeypatch.setenv("ACC_TRACELOG_DIR", str(tmp_path))


class TestDeclined:
    @pytest.mark.asyncio
    async def test_a_declined_proposal_is_recorded_and_nothing_is_queued(self):
        agent = _agent(roster={"analyst": ["analyst-1"]})
        spawn = _proposal("spawn", role="research_synthesizer", cluster_id="")
        infuse = _proposal("infuse", name="@acc/research-roles", constraint=">=0.0.0")
        result = _result(declined=[spawn, infuse])

        await agent._handle_assistant_proposals(result, dict(EVAL_TASK), "sol-01")

        declined = _published(agent, trigger="eval_declined")
        assert [d["kind"] for d in declined] == ["spawn", "infuse"]
        assert all(d["task_id"] == "task-1" for d in declined)
        assert all(d["approver_id"] == "eval-policy:inspect-evals" for d in declined)
        # The operator's queue is as it was: nothing asked, nothing recorded
        # as approved, no plan card.
        agent._oversight_queue.submit.assert_not_awaited()
        agent._oversight_queue.record_auto_approved.assert_not_awaited()
        assert not _published(agent, signal_type="ASSISTANT_PROPOSAL")

    @pytest.mark.asyncio
    async def test_no_plan_card_under_eval_even_though_the_role_defaults_to_ask_once(self):
        """The assistant's own default is ASK_ONCE, which folds a route into a
        plan card.  The task's EVAL mode wins."""
        agent = _agent(roster={"analyst": ["analyst-1"]})
        route = _proposal("route", target_role="analyst")

        await agent._handle_assistant_proposals(
            _result(executed=[route]), dict(EVAL_TASK), "sol-01")

        agent._oversight_queue.submit.assert_not_awaited()
        assert [p["target_role"] for p in _published(agent, signal_type="TASK_ASSIGN")] == ["analyst"]


class TestExecuted:
    @pytest.mark.asyncio
    async def test_an_executed_route_is_recorded_under_the_eval_policy(self):
        agent = _agent(roster={"analyst": ["analyst-1"]})
        route = _proposal("route", target_role="analyst")

        await agent._handle_assistant_proposals(
            _result(executed=[route]), dict(EVAL_TASK), "sol-01")

        record = agent._oversight_queue.record_auto_approved.await_args
        assert record.kwargs["approver"] == "eval-policy:inspect-evals"
        assert record.kwargs["policy"] == "EVAL"
        assert record.kwargs["outcome"] == "dispatched"

    @pytest.mark.asyncio
    async def test_the_hand_off_carries_the_mode_and_the_requester(self):
        """The specialist's episode and the review turn must land in the eval
        run's memory scope, and the review turn must still be an EVAL turn --
        so the route carries the mode and the attribution out and back."""
        agent = _agent(roster={"analyst": ["analyst-1"]})
        route = _proposal("route", target_role="analyst")

        await agent._handle_assistant_proposals(
            _result(executed=[route]), dict(EVAL_TASK), "sol-01")

        [assign] = _published(agent, signal_type="TASK_ASSIGN")
        assert assign["requested_by"] == "compat:inspect-evals"
        assert assign["requester_source"] == "compat_endpoint"
        assert assign["requester_scope"] == "eval:run-7"
        assert assign["requester_ceiling"] == "MEDIUM"
        assert assign["handover_block"]["operating_mode"] == "EVAL"
        # The specialist keeps its own role's gating: the mode is for the
        # assistant's review turn, not a grant to the specialist.
        assert "operating_mode" not in assign

        complete = {
            "agent_id": "analyst-1", "task_id": "task-1", "output": "51",
            "handover_block": assign["handover_block"],
        }
        review = agent._review_task_for(complete)
        assert review["operating_mode"] == "EVAL"
        assert review["requested_by"] == "compat:inspect-evals"
        assert review["requester_scope"] == "eval:run-7"

    @pytest.mark.asyncio
    async def test_a_route_outside_eval_carries_none_of_it(self):
        """Regression: a hand-off under any other mode is byte-for-byte what
        it was -- no attribution, no mode on the block."""
        agent = _agent()
        route = _proposal("route", target_role="analyst")
        task = {"task_id": "task-1", "operating_mode": "AUTO",
                "requested_by": "tui:alice", "requester_source": "tui"}

        await agent._handle_assistant_proposals(_result(executed=[route]), task, "sol-01")

        [assign] = _published(agent, signal_type="TASK_ASSIGN")
        assert "requested_by" not in assign and "requester_source" not in assign
        assert assign["handover_block"]["operating_mode"] == ""
        assert "carry" not in assign["handover_block"]
        record = agent._oversight_queue.record_auto_approved.await_args
        assert "approver" not in record.kwargs and record.kwargs["policy"] == "AUTO"


class TestFastFailure:
    @pytest.mark.asyncio
    async def test_a_route_to_a_role_nobody_holds_is_dropped_at_once(self):
        """lighthouse, 2026-11-07: the assistant routed to research_synthesizer,
        which no agent held.  Outside eval the route waits for a spawn; an eval
        declines the spawn, so the route would wait for ever."""
        agent = _agent(roster={"analyst": ["analyst-1"]})
        route = _proposal("route", target_role="research_synthesizer")

        await agent._handle_assistant_proposals(
            _result(executed=[route]), dict(EVAL_TASK), "sol-01")

        assert not _published(agent, signal_type="TASK_ASSIGN")
        [dropped] = _published(agent, trigger="handover_dropped")
        assert dropped["task_id"] == "task-1"
        assert dropped["role"] == "research_synthesizer"
        assert dropped["reason"] == "not_staffed"

    @pytest.mark.asyncio
    async def test_a_route_to_the_role_a_declined_spawn_named_is_dropped(self):
        """The assistant said itself that the role has to be started first."""
        agent = _agent(roster=None)  # no roster to consult
        route = _proposal("route", target_role="research_synthesizer")
        spawn = _proposal("spawn", role="research_synthesizer", cluster_id="")

        await agent._handle_assistant_proposals(
            _result(executed=[route], declined=[spawn]), dict(EVAL_TASK), "sol-01")

        assert not _published(agent, signal_type="TASK_ASSIGN")
        assert _published(agent, trigger="handover_dropped")[0]["reason"] == "not_staffed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("roster,stale", [(None, False), ({}, True)])
    async def test_an_unknown_roster_does_not_drop_a_route(self, roster, stale):
        """No snapshot, or a stale one, is not evidence that a role is absent."""
        agent = _agent(roster=roster, stale_roster=stale)
        route = _proposal("route", target_role="analyst")

        await agent._handle_assistant_proposals(
            _result(executed=[route]), dict(EVAL_TASK), "sol-01")

        assert len(_published(agent, signal_type="TASK_ASSIGN")) == 1

    @pytest.mark.asyncio
    async def test_a_route_this_identity_may_not_publish_fails_instead_of_queueing(self):
        """Outside eval such a route is queued for a person.  In eval it is a
        failed dispatch, said on the bus with the task's id."""
        agent = _agent(roster={"analyst": ["analyst-1"]}, may_dispatch=False)
        route = _proposal("route", target_role="analyst")

        await agent._handle_assistant_proposals(
            _result(executed=[route]), dict(EVAL_TASK), "sol-01")

        agent._oversight_queue.submit.assert_not_awaited()
        [failed] = _published(agent, trigger="proposal_dispatch_failed")
        assert failed["task_id"] == "task-1" and failed["kind"] == "route"

    @pytest.mark.asyncio
    async def test_a_route_that_fails_to_publish_says_so(self):
        agent = _agent(roster={"analyst": ["analyst-1"]})

        async def publish(subject, payload):
            if isinstance(payload, dict) and payload.get("signal_type") == "TASK_ASSIGN":
                raise RuntimeError("bus down")

        agent.backends.signaling.publish = AsyncMock(side_effect=publish)
        route = _proposal("route", target_role="analyst")

        await agent._handle_assistant_proposals(
            _result(executed=[route]), dict(EVAL_TASK), "sol-01")

        [failed] = _published(agent, trigger="proposal_dispatch_failed")
        assert failed["task_id"] == "task-1"
        assert agent._oversight_queue.record_auto_approved.await_args.kwargs["outcome"] == "dispatch_failed"

    @pytest.mark.asyncio
    async def test_what_was_executed_and_declined_is_left_on_the_result(self):
        """TASK_COMPLETE reports from these: only what really went out counts
        as executed."""
        agent = _agent(roster={"analyst": ["analyst-1"]})
        ok = _proposal("route", target_role="analyst")
        gone = _proposal("route", target_role="research_synthesizer")
        spawn = _proposal("spawn", role="x", cluster_id="")
        result = _result(executed=[ok, gone], declined=[spawn])

        await agent._handle_assistant_proposals(result, dict(EVAL_TASK), "sol-01")

        assert result.assistant_proposals_dispatched == ["route"]


class TestReviewUnderEval:
    def _review_data(self, round_=0):
        return {
            **EVAL_TASK,
            "task_type": "review",
            "review": {
                "id": "h-1", "role": "analyst", "round": round_, "task_id": "task-1",
                "goal": "what is 17*3?", "brief": "compute it", "operating_mode": "EVAL",
                "carry": {k: v for k, v in EVAL_TASK.items() if k.startswith("request")},
            },
        }

    @pytest.mark.asyncio
    async def test_a_refine_round_executes(self):
        agent = _agent()
        result = SimpleNamespace(output="Not quite.\n[REVIEW:refine:show the working]")

        await agent._act_on_review(result, self._review_data())

        [assign] = _published(agent, signal_type="TASK_ASSIGN")
        assert assign["target_role"] == "analyst"
        assert assign["handover_block"]["round"] == 1
        assert assign["handover_block"]["operating_mode"] == "EVAL"
        assert assign["requester_scope"] == "eval:run-7"
        assert _published(agent, trigger="review_refine")
        agent._oversight_queue.submit.assert_not_awaited()
        assert agent._oversight_queue.record_auto_approved.await_args.kwargs["approver"] == (
            "eval-policy:inspect-evals")

    @pytest.mark.asyncio
    async def test_an_escalation_asks_nobody(self):
        """Outside eval an escalated review becomes a console decision.  In an
        eval there is no one to decide: the outcome is announced, with the
        reason, and the queue is left alone."""
        agent = _agent()
        result = SimpleNamespace(output="[REVIEW:escalate:the evidence conflicts]")

        await agent._act_on_review(result, self._review_data())

        agent._oversight_queue.submit.assert_not_awaited()
        [escalated] = _published(agent, trigger="review_escalated")
        assert escalated["reason"] == "the evidence conflicts"
        assert escalated["oversight_id"] == ""

    @pytest.mark.asyncio
    async def test_an_escalation_outside_eval_still_reaches_the_console(self):
        """Regression: the console decision is unchanged for every other mode."""
        agent = _agent()
        data = self._review_data()
        data["operating_mode"] = "ASK_ONCE"
        data["review"]["operating_mode"] = "ASK_ONCE"
        result = SimpleNamespace(output="[REVIEW:escalate:the evidence conflicts]")

        await agent._act_on_review(result, data)

        agent._oversight_queue.submit.assert_awaited_once()
        assert _published(agent, trigger="review_escalated")[0]["oversight_id"] == "ov-1"

    @pytest.mark.asyncio
    async def test_a_refine_that_cannot_be_published_fails_instead_of_queueing(self):
        agent = _agent(may_dispatch=False)
        result = SimpleNamespace(output="[REVIEW:refine:show the working]")

        await agent._act_on_review(result, self._review_data())

        agent._oversight_queue.submit.assert_not_awaited()
        assert _published(agent, trigger="proposal_dispatch_failed")[0]["task_id"] == "task-1"


class TestRouteCarry:
    @pytest.mark.asyncio
    async def test_dispatch_route_stamps_what_the_proposal_carries(self):
        signaling = MagicMock()
        signaling.publish = AsyncMock()
        route = _proposal(
            "route", target_role="analyst", operating_mode="EVAL",
            carry={"requested_by": "compat:x", "requester_scope": "eval:r"},
        )

        assert await _dispatch_route(signaling, "sol-01", route) is True

        payload = signaling.publish.await_args.args[1]
        assert payload["requested_by"] == "compat:x"
        assert payload["handover_block"]["carry"] == {
            "requested_by": "compat:x", "requester_scope": "eval:r"}

    @pytest.mark.asyncio
    async def test_a_carry_cannot_overwrite_the_route_s_own_fields(self):
        """Only attribution travels: a carry naming ``target_role`` or
        ``task_id`` must not redirect the hand-off."""
        signaling = MagicMock()
        signaling.publish = AsyncMock()
        route = _proposal(
            "route", target_role="analyst",
            carry={"target_role": "arbiter", "task_id": "other", "requested_by": "compat:x"},
        )

        await _dispatch_route(signaling, "sol-01", route)

        payload = signaling.publish.await_args.args[1]
        assert payload["target_role"] == "analyst" and payload["task_id"] == "task-1"
        assert payload["handover_block"]["carry"] == {"requested_by": "compat:x"}


def test_ask_once_is_untouched():
    """The neighbouring mode keeps its table (058): a route still executes,
    and a plan is still the question."""
    assert decide_dispatch(MODE_ASK_ONCE, PROPOSAL_ROUTE) == DISPATCH_EXECUTE
    assert decide_dispatch(MODE_ASK_ONCE, "plan") == "queue"


class TestWhatACompletionSays:
    """``TASK_COMPLETE`` names its place in a delegated task."""

    def test_nothing_to_say_adds_nothing(self):
        """Regression: an ordinary completion is the body it always was."""
        from acc.agent import _settle_fields

        assert _settle_fields([], [], None) == {}

    def test_the_kinds_dispatched(self):
        from acc.agent import _settle_fields

        assert _settle_fields(["route"], [], None) == {"proposals_executed": ["route"]}

    def test_what_was_declined_and_why(self):
        from acc.agent import _settle_fields

        spawn = _proposal("spawn", role="x", cluster_id="")
        infuse = _proposal("infuse", name="@acc/p", constraint=">=0.0.0", declined_reason="above_ceiling")
        fields = _settle_fields([], [spawn, infuse], None)
        assert [(d["kind"], d["reason"]) for d in fields["proposals_declined"]] == [
            ("spawn", "eval_policy"), ("infuse", "above_ceiling")]

    def test_a_review_turn_names_the_hand_off_it_judged(self):
        from acc.agent import _settle_fields

        review = {"id": "h-1", "round": 1, "role": "analyst", "goal": "long text"}
        assert _settle_fields([], [], review) == {
            "review_of": {"id": "h-1", "round": 1, "role": "analyst"}}


# ---------------------------------------------------------------------------
# The real cognitive core, with a scripted model
# ---------------------------------------------------------------------------


def _assistant_core(reply: str):
    from acc.cognitive_core import CognitiveCore
    from acc.config import RoleDefinitionConfig

    llm = MagicMock()
    llm.complete = AsyncMock(return_value={
        "content": reply, "usage": {"prompt_tokens": 100, "completion_tokens": 10}})
    llm.embed = AsyncMock(return_value=[0.0] * 384)
    core = CognitiveCore(agent_id="assistant-1", collective_id="sol-01", llm=llm,
                         vector=None, redis_client=None, role_label="assistant")
    role = RoleDefinitionConfig.model_validate(
        {"purpose": "p", "persona": "concise", "version": "0.1.0", "memory_retrieval": False})
    return core, role


REPLY = (
    "I will hand this to the analyst.\n"
    "[PROPOSE_ROUTE:analyst:arithmetic]\n"
    "[PROPOSE_SPAWN:research_synthesizer::for the sources]\n"
    "[PROPOSE_INFUSE:@acc/research-roles:the pack it needs]\n"
    "[PROPOSE_LIFECYCLE:scale:analyst:it is busy]\n"
)


class TestClassifiedByTheCore:
    @pytest.mark.asyncio
    async def test_eval_splits_a_reply_into_executed_and_declined(self):
        core, role = _assistant_core(REPLY)
        result = await core.process_task(
            {"content": "what is 17*3?", "task_id": "task-1", "operating_mode": "EVAL"}, role=role)
        assert [p.kind for p in result.assistant_proposals_executed] == ["route"]
        assert sorted(p.kind for p in result.assistant_proposals_declined) == [
            "infuse", "lifecycle_scale", "spawn"]
        assert result.assistant_proposals_queued == []

    @pytest.mark.asyncio
    async def test_a_proposal_above_the_caller_s_ceiling_is_declined_with_that_reason(self):
        """D-014 drops it before the mode is consulted.  The eval's record
        still says the assistant wanted it."""
        core, role = _assistant_core(REPLY)
        result = await core.process_task(dict(EVAL_TASK, content="what is 17*3?"), role=role)
        reasons = {p.kind: (p.params or {}).get("declined_reason") for p in result.assistant_proposals_declined}
        assert reasons["infuse"] == "above_ceiling"     # HIGH, above the requester's MEDIUM
        assert reasons["spawn"] is None                  # declined by the eval policy itself
        assert [p.kind for p in result.assistant_proposals_executed] == ["route"]

    @pytest.mark.asyncio
    async def test_the_same_reply_outside_eval_declines_nothing(self):
        """Regression: under AUTO the four proposals execute, as before."""
        core, role = _assistant_core(REPLY)
        result = await core.process_task(
            {"content": "what is 17*3?", "task_id": "task-1", "operating_mode": "AUTO"}, role=role)
        assert result.assistant_proposals_declined == []
        assert sorted(p.kind for p in result.assistant_proposals_executed) == [
            "infuse", "lifecycle_scale", "route", "spawn"]


def test_the_task_loop_reports_what_the_first_pass_dispatched():
    """Pinned in ``agent.py`` the way the other task-loop shapes are: the
    dispatched kinds are captured before a tool-result turn replaces
    ``result``, and they reach the TASK_COMPLETE body."""
    import inspect

    from acc import agent as agent_mod

    src = inspect.getsource(agent_mod)
    start = src.index("await self._handle_assistant_proposals(result, data, collective_id)")
    second_turn = src.index("if should_take_tool_result_turn(self._active_role", start)
    publish = src.index("complete_payload = json.dumps(complete_body).encode()", second_turn)
    assert '_dispatched = getattr(result, "assistant_proposals_dispatched", None)' in src[start:second_turn]
    assert 'complete_body.update(_settle_fields(_dispatched, _declined, data.get("review")))' in src[second_turn:publish]
