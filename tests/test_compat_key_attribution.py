"""An ordinary compat request is the API key principal's task.

``Caller.attribution()`` has always described the requester a key stands for:
``compat:<subject>``, source ``compat_endpoint``, tier ``requester``, ceiling
MEDIUM (D-014).  ``_make_dispatch`` received it and did not pass it on, so the
TASK_ASSIGN of a request that did not ask for eval mode carried the principal
of the web GUI server process instead: source ``tui``, tier ``operator``,
ceiling CRITICAL, the pooled memory scope ``tui``.  Every key then shared one
memory with every other key and with the operator at the TUI, and no key was
held to the requester ceiling.

These tests pin the task on the bus and what the agent derives from it (the
ceiling, the memory scope, thread replay).  The serving process is stubbed as
an operator in every test, because that is what it resolves to on a host and
it is exactly what must not reach the task.

Change: ``openspec/changes/20261113-compat-key-attribution``.
"""

from __future__ import annotations

import asyncio

import pytest

import acc.compat_endpoint as compat
from acc import memory_scope
from acc.identity import ceiling_of, exceeds_ceiling
from acc.thread_continuity import replay_block
from tests.test_compat_eval_mode import (
    KEY,
    OTHER_KEY,
    _body,
    _Bus,
    _client,
    _complete,
    _digest,
    _dispatch,
)
from tests.test_thread_continuity import _write_turn

#: What ``acc.tui.actor.tui_attribution`` returns for a web GUI started by an
#: operator account.  A made-up subject: nothing here names a real host user.
SERVING_PROCESS = {
    "requested_by": "system:acc-webgui-svc",
    "requester_subject": "acc-webgui-svc",
    "requester_source": "tui",
    "requester_tier": "operator",
    "requester_ceiling": "CRITICAL",
    "requester_channel": "tui",
    "requester_scope": "direct",
}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    """Two keys, and a serving process that is an operator."""
    from acc.channels import tui as tui_channel

    monkeypatch.setenv(
        compat.KEYS_VAR, f"{_digest(KEY)}:inspect-evals,{_digest(OTHER_KEY)}:some-app")
    monkeypatch.setenv(compat.EVAL_SUBJECTS_VAR, "inspect-evals")
    monkeypatch.setattr(tui_channel, "_tui_attribution", lambda: dict(SERVING_PROCESS))
    monkeypatch.setenv("ACC_TRACELOG_ENABLED", "1")
    for var in ("ACC_THREAD_CONTINUITY", "ACC_THREAD_TURNS", "ACC_THREAD_CHARS"):
        monkeypatch.delenv(var, raising=False)


def _assigned(key=KEY, session_id="", **acc) -> dict:
    """The TASK_ASSIGN one request puts on the bus."""
    bus = _Bus(lambda t: [_complete(t, "assistant-1", "Paris", (40, 1))])
    _dispatch(bus, _body("capital of France?", **acc), key=key, session_id=session_id)
    [assign] = bus.published
    return assign


class TestTheTaskOnTheBus:
    def test_it_is_the_key_principals(self):
        assign = _assigned()
        assert assign["requested_by"] == "compat:inspect-evals"
        assert assign["requester_source"] == "compat_endpoint"
        assert assign["requester_tier"] == "requester"
        assert assign["requester_ceiling"] == "MEDIUM"
        assert assign["requester_subject"] == "inspect-evals"
        assert assign["requester_key_id"] == _digest(KEY)[:12]

    def test_nothing_of_the_serving_process_is_on_it(self):
        """The defect: the channel fell back to the process's own principal."""
        assign = _assigned()
        for key, value in SERVING_PROCESS.items():
            assert assign.get(key) != value, f"{key} is the serving process's"
        assert "acc-webgui-svc" not in repr(assign)

    def test_it_is_what_the_caller_s_attribution_says(self):
        """One description of a key's requester, not two that can drift."""
        assign = _assigned(key=OTHER_KEY)
        intended = compat.authenticate(OTHER_KEY).attribution()
        assert {k: assign.get(k) for k in intended} == intended

    def test_the_sender_is_still_named(self):
        assert _assigned()["from_agent"] == "compat:inspect-evals"

    def test_a_served_request_carries_it_too(self, monkeypatch):
        """Through the route, not only through ``_make_dispatch``."""
        bus = _Bus(lambda t: [_complete(t, "assistant-1", "Paris", (40, 1))])
        response = _client(monkeypatch, bus).post(
            "/v1/chat/completions", json=_body("capital of France?"),
            headers={"Authorization": f"Bearer {OTHER_KEY}"})
        assert response.status_code == 200
        [assign] = bus.published
        assert assign["requested_by"] == "compat:some-app"
        assert assign["requester_source"] == "compat_endpoint"
        assert assign["requester_tier"] == "requester"
        assert assign["requester_ceiling"] == "MEDIUM"


class TestTheCeiling:
    """D-014: a key is a requester, and a requester's work stops at MEDIUM."""

    def test_the_agent_reads_medium(self):
        assert ceiling_of(_assigned()) == "MEDIUM"

    def test_work_above_medium_is_above_it(self):
        ceiling = ceiling_of(_assigned())
        assert exceeds_ceiling("HIGH", ceiling) and exceeds_ceiling("CRITICAL", ceiling)
        assert not exceeds_ceiling("MEDIUM", ceiling) and not exceeds_ceiling("LOW", ceiling)


class TestTheMemory:
    def test_it_is_the_key_s_own(self):
        scope = memory_scope.scope_key(_assigned())
        assert scope == "compat_endpoint@compat:inspect-evals"
        assert memory_scope.source_of_scope(scope) == "compat_endpoint"

    def test_it_is_not_the_operator_s(self):
        """Until this change it was ``tui``: the scope of the person at the TUI."""
        assert memory_scope.scope_key(_assigned()) != memory_scope.scope_key(SERVING_PROCESS)

    def test_two_keys_do_not_share_one(self):
        assert memory_scope.scope_key(_assigned(KEY)) != memory_scope.scope_key(_assigned(OTHER_KEY))

    def test_it_is_never_distilled_into_durable_notes(self):
        """Unattended ingress must not write what every future prompt reads.
        Under the ``tui`` scope a compat task's episodes were distillable."""
        assert not memory_scope.is_distillable(memory_scope.scope_key(_assigned()))
        assert memory_scope.is_distillable(memory_scope.scope_key(SERVING_PROCESS))

    def test_it_is_apart_from_the_key_s_eval_runs(self):
        """An ordinary request names no run: it stays in the key's base scope,
        and an eval run stays in its own."""
        ordinary = _assigned()
        assert "requester_scope" not in ordinary and "operating_mode" not in ordinary
        run = _assigned(mode="eval", run_id="run-7")
        assert memory_scope.scope_key(run) == "compat_endpoint@compat:inspect-evals/eval:run-7"
        assert memory_scope.scope_key(run) != memory_scope.scope_key(ordinary)


class TestThreadReplay:
    """``X-ACC-Session`` names a thread; replay is filtered on the task's scope."""

    def test_a_key_continues_its_own_thread(self, tmp_path):
        first = _assigned(session_id="thread-1")
        _write_turn(tmp_path, "thread-1", task_id=first["task_id"],
                    scope=memory_scope.scope_key(first), prompt="my earlier turn", reply="noted")
        block = replay_block("thread-1", _assigned(session_id="thread-1"), root=tmp_path)
        assert "my earlier turn" in block

    def test_another_key_s_thread_replays_empty(self, tmp_path):
        """The promise in ``chat_completions``' docstring.  It did not hold
        between two keys while both ran under the scope ``tui``."""
        theirs = _assigned(OTHER_KEY, session_id="thread-1")
        _write_turn(tmp_path, "thread-1", task_id=theirs["task_id"],
                    scope=memory_scope.scope_key(theirs), prompt="their private turn", reply="noted")
        assert replay_block("thread-1", _assigned(KEY, session_id="thread-1"), root=tmp_path) == ""

    def test_the_operator_s_thread_replays_empty(self, tmp_path):
        _write_turn(tmp_path, "thread-1", task_id="t-operator",
                    scope=memory_scope.scope_key(SERVING_PROCESS),
                    prompt="the operator's turn at the TUI", reply="noted")
        assert replay_block("thread-1", _assigned(session_id="thread-1"), root=tmp_path) == ""

    def test_a_thread_from_before_this_change_replays_empty(self, tmp_path):
        """The upgrade note.  A compat turn recorded before this change carries
        the scope ``tui``, and a scope is applied when a turn is written, never
        re-derived when it is read (``acc.memory_scope``): the thread starts
        again rather than being handed to whoever names it."""
        _write_turn(tmp_path, "thread-1", task_id="t-before", scope="tui",
                    prompt="a turn this key sent before the upgrade", reply="noted")
        assert replay_block("thread-1", _assigned(session_id="thread-1"), root=tmp_path) == ""


def _through_the_core(task: dict, reply: str):
    """One task through ``CognitiveCore.process_task``; the result and the
    episode rows it stored."""
    from unittest.mock import AsyncMock, MagicMock

    from acc.cognitive_core import CognitiveCore
    from acc.config import RoleDefinitionConfig

    llm = MagicMock()
    llm.complete = AsyncMock(return_value={"content": reply, "usage": {"total_tokens": 10}})
    llm.embed = AsyncMock(return_value=[1.0] * 384)
    vector = MagicMock()
    vector.insert.return_value = 1
    core = CognitiveCore(
        agent_id="assistant-1", collective_id="c", llm=llm, vector=vector,
        redis_client=None, role_label="assistant",
    )
    role = RoleDefinitionConfig(
        purpose="route", persona="concise", seed_context="", version="0.1.0",
        can_route=True, reasoning_trace=True, perception_profile="none",
    )
    result = asyncio.run(core.process_task(task, role=role))
    episodes = [call.args[1][0] for call in vector.insert.call_args_list
                if call.args[0] == "episodes"]
    return result, episodes


class TestWhatAnAgentDoesWithIt:
    """The task as the endpoint now sends it, given to the agent's own code.

    The refusals are D-014's and are tested where they live
    (`tests/test_principal_ceiling.py`); these show that a compat task reaches
    them, which it did not while it carried the operator's ceiling.
    """

    INFUSE = "[PROPOSE_INFUSE:@acc/research-roles:need the research team]"

    def _process(self, task: dict, reply: str):
        return _through_the_core(task, reply)

    def test_a_proposal_above_medium_is_refused_not_queued(self):
        # AUTO, so the only thing that can stop the proposal is the ceiling.
        result, _ = self._process({**_assigned(), "operating_mode": "AUTO"}, self.INFUSE)
        assert result.assistant_proposals_executed == []
        assert result.assistant_proposals_queued == []
        assert "above the requester's ceiling MEDIUM" in result.reasoning

    def test_the_same_proposal_ran_under_the_process_s_attribution(self):
        """Guards the premise: what the task carried before this change let
        the proposal through."""
        before = {**_assigned(), **SERVING_PROCESS, "operating_mode": "AUTO"}
        result, _ = self._process(before, self.INFUSE)
        assert len(result.assistant_proposals_executed) == 1

    def test_a_capability_call_above_medium_is_refused_and_nobody_is_asked(self):
        from acc.capability_dispatch import dispatch_invocations
        from acc.config import RoleDefinitionConfig
        from acc.oversight import HumanOversightQueue
        from tests.test_principal_ceiling import _Core, _inv, _Manifest

        assign = _assigned()
        core = _Core({"deploy": _Manifest("HIGH"), "echo": _Manifest("LOW")})

        async def run():
            queue = HumanOversightQueue(redis_client=None, collective_id="t", timeout_s=1)
            role = RoleDefinitionConfig(allowed_skills=["deploy", "echo"], max_skill_risk_level="HIGH")
            outcomes = await dispatch_invocations(
                [_inv("deploy"), _inv("echo")], core, role, oversight_queue=queue,
                task_id=assign["task_id"], requester_ceiling=ceiling_of(assign),
            )
            return outcomes, await queue.pending()

        (refused, ran), pending = asyncio.run(run())
        assert refused.ok is False and "above the requester's ceiling MEDIUM" in refused.error
        assert ran.ok is True and core.calls == ["echo"]
        assert pending == []

    def test_its_episode_is_stored_under_the_key_s_scope(self):
        _, [row] = self._process(_assigned(), "Paris")
        assert row["scope"] == "compat_endpoint@compat:inspect-evals"
        assert row["requester"] == "compat:inspect-evals"


# ---------------------------------------------------------------------------
# The hand-off
# ---------------------------------------------------------------------------
#
# Operator, 2026-11-13: a compat task's hand-off carries the key's attribution
# in every operating mode, not only in an evaluation run.  Until then the
# assistant's turn was held to the key's scope and ceiling and the turns it
# delegated were not: the specialist's turn and the review turn ran
# unattributed (scope ``local``, no requester ceiling).


class _Redis:
    """The three calls the proposal cache makes.  ``delete`` returns how many
    keys it removed: the approval path claims a proposal with it."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}

    def set(self, key, value, ex=None):
        self.kv[key] = value

    def get(self, key):
        return self.kv.get(key)

    def delete(self, *keys):
        return sum(1 for key in keys if self.kv.pop(key, None) is not None)


def _assistant(mode: str):
    """The assistant of `tests/test_eval_mode_policy.py`, with *mode* as its
    role's default: a compat task names no mode, so the role's applies."""
    from types import SimpleNamespace

    from acc.agent import Agent
    from tests.test_eval_mode_policy import _agent

    agent = _agent(roster={"analyst": ["analyst-1"]})
    agent._active_role = SimpleNamespace(default_operating_mode=mode)
    agent._handover_store = None
    for name in ("_hold_staffing_in_plan", "_dispatch_plan", "_maybe_dispatch_assistant_proposal",
                 "_handover_store_for", "_publish_handover_outcome", "_apply_handover_decision"):
        setattr(agent, name, getattr(Agent, name).__get__(agent))
    return agent


def _route():
    from tests.test_eval_mode_policy import _proposal

    return _proposal("route", target_role="analyst")


def _handed_over(agent) -> list[dict]:
    """The hand-offs the agent put on the bus."""
    from tests.test_eval_mode_policy import _published

    return _published(agent, signal_type="TASK_ASSIGN")


def _assert_the_key_s(task: dict) -> None:
    assert task["requested_by"] == "compat:inspect-evals"
    assert task["requester_source"] == "compat_endpoint"
    assert task["requester_tier"] == "requester"
    assert task["requester_ceiling"] == "MEDIUM"
    assert ceiling_of(task) == "MEDIUM"
    assert memory_scope.scope_key(task) == "compat_endpoint@compat:inspect-evals"


class TestTheHandOff:
    @pytest.fixture(autouse=True)
    def _trace(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ACC_TRACELOG_DIR", str(tmp_path / "trace"))

    def _run(self, agent, task, *, executed=(), queued=()):
        from tests.test_eval_mode_policy import _result

        asyncio.run(agent._handle_assistant_proposals(
            _result(executed=executed, queued=queued), task, "sol-01"))

    def test_one_that_runs_at_once_is_the_key_s(self):
        agent = _assistant("AUTO")
        self._run(agent, _assigned(), executed=[_route()])
        [assign] = _handed_over(agent)
        assert assign["target_role"] == "analyst"
        _assert_the_key_s(assign)

    def test_it_is_not_made_an_evaluation_run(self):
        """Only the requester travels.  The mode and the per-run scope are
        eval mode's, and an ordinary request has neither."""
        agent = _assistant("AUTO")
        self._run(agent, _assigned(), executed=[_route()])
        [assign] = _handed_over(agent)
        assert "operating_mode" not in assign and "requester_scope" not in assign
        assert assign["handover_block"]["operating_mode"] == ""
        record = agent._oversight_queue.record_auto_approved.await_args
        assert record.kwargs["policy"] == "AUTO" and "approver" not in record.kwargs

    def test_the_review_turn_is_the_key_s_too(self):
        agent = _assistant("AUTO")
        self._run(agent, _assigned(), executed=[_route()])
        [assign] = _handed_over(agent)
        review = agent._review_task_for({
            "agent_id": "analyst-1", "task_id": assign["task_id"], "output": "51",
            "handover_block": assign["handover_block"],
        })
        _assert_the_key_s(review)

    def test_a_refine_round_is_the_key_s_too(self):
        from types import SimpleNamespace

        agent = _assistant("AUTO")
        self._run(agent, _assigned(), executed=[_route()])
        [first] = _handed_over(agent)
        review = agent._review_task_for({
            "agent_id": "analyst-1", "task_id": first["task_id"], "output": "50",
            "handover_block": first["handover_block"],
        })
        asyncio.run(agent._act_on_review(
            SimpleNamespace(output="Not quite.\n[REVIEW:refine:show the working]"), review))
        [_, second] = _handed_over(agent)
        assert second["handover_block"]["round"] == 1
        _assert_the_key_s(second)

    def test_one_a_person_approves_from_the_queue_is_the_key_s(self):
        """The proposal waits in the cache, as JSON, until someone decides."""
        agent = _assistant("ASK_PERMISSIONS")
        agent._redis = _Redis()
        self._run(agent, _assigned(), queued=[_route()])
        assert _handed_over(agent) == []          # nothing ran before the decision
        asyncio.run(agent._maybe_dispatch_assistant_proposal(
            "sol-01", "ov-1", approver_id="tui:operator"))
        [assign] = _handed_over(agent)
        _assert_the_key_s(assign)

    def test_one_held_in_a_plan_card_is_the_key_s_once_confirmed(self):
        """The assistant's own default, ASK_ONCE: the route is folded into a
        plan card and runs when the operator confirms it.  The confirmation
        re-enters the handler with a task that names no requester, so the
        route has to have kept its own."""
        from types import SimpleNamespace

        from acc import plan_card

        agent = _assistant("ASK_ONCE")
        agent._redis = _Redis()
        agent._oversight_queue = SimpleNamespace(
            _redis=None, _cid="sol-01", _timeout_s=300,
            submit=agent._oversight_queue.submit,
            record_auto_approved=agent._oversight_queue.record_auto_approved,
        )
        self._run(agent, _assigned(), executed=[_route()])
        assert _handed_over(agent) == []          # held, not run
        asyncio.run(agent._maybe_dispatch_assistant_proposal(
            "sol-01", "ov-1", approver_id="tui:operator", answer=plan_card.ANSWER_STEPS))
        [assign] = _handed_over(agent)
        _assert_the_key_s(assign)

    def test_one_that_waits_for_its_role_to_be_spawned_is_the_key_s(self):
        """A route to a role the same reply spawns is parked until an agent
        holds the role, then released from what was stored."""
        from acc.handover import RELEASE, Decision
        from tests.test_eval_mode_policy import _proposal

        agent = _assistant("AUTO")
        spawn = _proposal("spawn", role="analyst", cluster_id="")
        self._run(agent, _assigned(), executed=[spawn, _route()])
        assert _handed_over(agent) == []          # parked, not run
        [parked] = agent._handover_store_for("sol-01").all()
        asyncio.run(agent._apply_handover_decision(Decision(RELEASE, parked)))
        [assign] = _handed_over(agent)
        _assert_the_key_s(assign)

    def test_the_specialist_s_episode_is_stored_under_the_key_s_scope(self):
        agent = _assistant("AUTO")
        self._run(agent, _assigned(), executed=[_route()])
        [assign] = _handed_over(agent)
        _, [row] = _through_the_core(assign, "17 * 3 = 51")
        assert row["scope"] == "compat_endpoint@compat:inspect-evals"
        assert row["requester"] == "compat:inspect-evals"

    @pytest.mark.parametrize("task", [
        {},
        dict(SERVING_PROCESS),
        {"requested_by": "webgui:alice", "requester_subject": "alice", "requester_source": "webgui",
         "requester_tier": "operator", "requester_ceiling": "CRITICAL"},
        {"requested_by": "slack:U1@C1", "requester_subject": "U1", "requester_source": "slack",
         "requester_tier": "requester", "requester_ceiling": "MEDIUM", "requester_scope": "C1"},
    ], ids=["unattributed", "tui", "webgui", "slack"])
    def test_another_surface_s_hand_off_is_as_it_was(self, task):
        """The decision is about the compat endpoint.  Every other surface's
        hand-off still names no requester."""
        agent = _assistant("AUTO")
        self._run(agent, {"task_id": "task-1", **task}, executed=[_route()])
        [assign] = _handed_over(agent)
        assert not any(key.startswith("request") for key in assign)
        assert "carry" not in assign["handover_block"]


# ---------------------------------------------------------------------------
# The specialist's notes for the assistant
# ---------------------------------------------------------------------------
#
# Operator, 2026-11-13: a ``[NOTE_FOR_ASSISTANT: …]`` lesson takes the scope of
# the task that produced it.  It carried the task's ceiling and the default
# scope ``local``, so a note written while serving a key (or during an eval
# run) was adopted into the assistant's notes for unattributed work.  The
# lessons code already keeps an adopted note inside the lesson's scope
# (`tests/test_lessons.py`); the sender never said which scope that was.


KEY_SCOPE = "compat_endpoint@compat:inspect-evals"


def _note_lessons(task: dict, note: str = "sshd allows passwords") -> list[dict]:
    """The lessons a specialist working on *task* publishes for the assistant."""
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from acc.agent import Agent

    worker = SimpleNamespace(
        agent_id="analyst-1",
        config=SimpleNamespace(agent=SimpleNamespace(collective_id="sol-01", role="analyst")),
        backends=SimpleNamespace(signaling=MagicMock(publish=AsyncMock())),
        _peer_lessons_enabled=lambda: True,
        _store_lesson=lambda *a, **k: None,
    )
    block = task.get("handover_block") or {"id": "h-1", "origin_agent": "assistant-1"}
    asyncio.run(Agent._send_notes_to_assistant(worker, block, [note], task))
    return [json.loads(call.args[1]) for call in worker.backends.signaling.publish.await_args_list]


def _compat_hand_off() -> tuple:
    """The assistant and the specialist's task of one compat hand-off."""
    from tests.test_eval_mode_policy import _result

    agent = _assistant("AUTO")
    asyncio.run(agent._handle_assistant_proposals(
        _result(executed=[_route()]), _assigned(), "sol-01"))
    [assign] = _handed_over(agent)
    return agent, assign


class TestTheSpecialistsNotes:
    @pytest.fixture(autouse=True)
    def _journals(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ACC_TRACELOG_DIR", str(tmp_path / "trace"))
        monkeypatch.setenv("ACC_REFINEMENTS_PATH", str(tmp_path / "refinements.jsonl"))
        monkeypatch.delenv("ACC_PEER_LESSONS", raising=False)

    def test_a_note_from_a_compat_hand_off_is_in_the_key_s_scope(self):
        _, assign = _compat_hand_off()
        [lesson] = _note_lessons(assign)
        assert lesson["scope"] == KEY_SCOPE == memory_scope.scope_key(assign)
        assert lesson["ceiling"] == "MEDIUM"
        assert lesson["target_agent_id"] == "assistant-1"

    def test_the_review_turn_reads_it_and_nobody_else_does(self):
        from acc.lessons import Lesson, PeerLessonRing

        agent, assign = _compat_hand_off()
        [lesson] = _note_lessons(assign)
        ring = PeerLessonRing()
        ring.offer(Lesson(**lesson))

        # The assistant's unattributed work, and another key's request.
        assert ring.take(reader_ceiling="", reader_scope=memory_scope.LOCAL_SCOPE, limit=3) == []
        other = _assigned(OTHER_KEY)
        assert ring.take(reader_ceiling=ceiling_of(other),
                         reader_scope=memory_scope.scope_key(other), limit=3) == []

        review = agent._review_task_for({
            "agent_id": "analyst-1", "task_id": assign["task_id"], "output": "51",
            "handover_block": assign["handover_block"],
        })
        [taken] = ring.take(reader_ceiling=ceiling_of(review),
                            reader_scope=memory_scope.scope_key(review), limit=3)
        assert taken.summary == "sshd allows passwords"

    def test_the_assistant_keeps_it_in_the_key_s_notes_not_its_own(self):
        """Adoption (`_adopt_lesson`) writes the note into the assistant's
        shared notes for the lesson's scope.  That was ``local``."""
        import json

        from acc.agent import Agent
        from acc.memory_reflection import read_hot_cache
        from acc.signals import redis_shared_notes_key
        from tests.test_lessons import _agent_stub, _core, _FakeRedis

        _, assign = _compat_hand_off()
        [lesson] = _note_lessons(assign)
        core, _ = _core(agent_id="assistant-1", role_label="reviewer")
        redis = _FakeRedis()
        assistant = _agent_stub(agent_id="assistant-1", core=core, redis=redis)

        assert Agent._accept_lesson(assistant, lesson) == "accepted"

        adopted = [key for key in redis.kv if "memory_notes_shared" in key]
        assert adopted == [redis_shared_notes_key("c", "reviewer", KEY_SCOPE)]
        for key in adopted:                                    # past probation
            entries = json.loads(redis.kv[key])
            for entry in entries:
                entry["at"] = 0
            redis.kv[key] = json.dumps(entries)
        assert read_hot_cache(redis, "c", "reviewer", memory_scope.LOCAL_SCOPE) == []
        assert read_hot_cache(redis, "c", "reviewer", KEY_SCOPE, reader_ceiling="MEDIUM") == [
            "sshd allows passwords"]

    def test_an_eval_run_s_note_is_in_the_run_s_scope(self):
        """An eval hand-off has carried its requester since
        `20261111-compat-eval-mode`; its notes left the run's memory the same
        way.  One run is one memory, notes included."""
        from tests.test_eval_mode_policy import EVAL_TASK

        [lesson] = _note_lessons(dict(EVAL_TASK))
        assert lesson["scope"] == f"{KEY_SCOPE}/eval:run-7"

    @pytest.mark.parametrize("task", [{}, dict(SERVING_PROCESS)], ids=["unattributed", "tui"])
    def test_a_note_from_any_other_hand_off_stays_where_it_was(self, task):
        """A hand-off that names no requester is unattributed work, and so is
        the note its specialist leaves: scope ``local``, no ceiling."""
        from tests.test_eval_mode_policy import _result

        agent = _assistant("AUTO")
        asyncio.run(agent._handle_assistant_proposals(
            _result(executed=[_route()]), {"task_id": "task-1", **task}, "sol-01"))
        [assign] = _handed_over(agent)
        [lesson] = _note_lessons(assign)
        assert lesson["scope"] == memory_scope.LOCAL_SCOPE and lesson["ceiling"] == ""
