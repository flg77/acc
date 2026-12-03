"""A delegated task settles on its outcome, not on its first reply.

AssistantBench through the compat endpoint, 2026-11-07: three samples, three
answers, each of them the assistant's own coordination marker
(``[PROPOSE_ROUTE:research_synthesizer:...]``).  The endpoint returned the
first ``TASK_COMPLETE`` of a task that completes several times.

Each test below drives bus events through one row of the settle table in
:mod:`acc.channels.settler`.

Change: ``openspec/changes/20261111-compat-eval-mode``.
"""

from __future__ import annotations

import pytest

from acc.channels.settler import (
    COMPLETED,
    FAILED,
    REFUSED,
    TaskSettler,
    clean_answer,
)

TASK = "task-1"


def complete(agent="assistant-1", output="", *, usage=(10, 2), **extra) -> dict:
    body = {"signal_type": "TASK_COMPLETE", "task_id": TASK, "agent_id": agent, "output": output}
    if usage is not None:
        body["usage"] = {"prompt_tokens": usage[0], "completion_tokens": usage[1],
                         "total_tokens": usage[0] + usage[1]}
    body.update(extra)
    return body


def specialist(output="51", *, hid="h-1", role="analyst", round_=0, usage=(100, 5)) -> dict:
    return complete(
        f"{role}-1", output, usage=usage, role=role,
        handover_block={"id": hid, "role": role, "round": round_, "task_id": TASK},
    )


def review(output, *, hid="h-1", round_=0, usage=(200, 8), **extra) -> dict:
    return complete("assistant-1", output, usage=usage,
                    review_of={"id": hid, "round": round_, "role": "analyst"}, **extra)


def outcome(trigger, *, hid="h-1", role="analyst", **extra) -> dict:
    return {"signal_type": "ASSISTANT_PROPOSAL_OUTCOME", "trigger": trigger,
            "task_id": TASK, "proposal_id": hid, "role": role, **extra}


def feed(settler, *events):
    result = None
    for event in events:
        result = settler.feed(event)
    return result


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


class TestAReplyThatIsTheAnswer:
    def test_a_reply_with_no_executed_proposal_completes(self):
        settled = feed(TaskSettler(), complete(output="Paris"))
        assert (settled.status, settled.answer, settled.settled_by) == (
            COMPLETED, "Paris", "assistant_reply")
        assert settled.executed == [] and settled.review_rounds == 0

    def test_an_older_agent_that_reports_nothing_settles_on_its_first_reply(self):
        """No ``proposals_executed`` field at all is "executed nothing":
        exactly what the endpoint returned before this change."""
        settled = feed(TaskSettler(), {
            "signal_type": "TASK_COMPLETE", "task_id": TASK, "agent_id": "a", "output": "hi"})
        assert settled.status == COMPLETED and settled.usage is None

    def test_only_declined_proposals_completes_with_the_marker_stripped(self):
        declined = [{"kind": "infuse", "summary": "Install @acc/research-roles@>=0.0.0",
                     "reason": "eval_policy"}]
        settled = feed(TaskSettler(), complete(
            output="I can answer this once the pack is in.\n"
                   "[PROPOSE_INFUSE:@acc/research-roles:needs a researcher]",
            proposals_declined=declined,
        ))
        assert settled.status == COMPLETED and settled.settled_by == "declined_only"
        assert settled.answer == "I can answer this once the pack is in."
        assert settled.declined == declined

    def test_a_blocked_reply_is_a_refusal(self):
        settled = feed(TaskSettler(), complete(output="", blocked=True, block_reason="Cat-A: A-004"))
        assert (settled.status, settled.settled_by, settled.reason) == (REFUSED, "blocked", "Cat-A: A-004")


class TestADelegation:
    def test_an_executed_route_keeps_waiting(self):
        settler = TaskSettler()
        assert settler.feed(complete(
            output="[PROPOSE_ROUTE:analyst:arithmetic]", proposals_executed=["route"])) is None
        assert settler.feed(specialist("51")) is None

    def test_the_accepted_review_reply_is_the_answer(self):
        """Operator, 2026-11-11: the answer is the assistant's review reply --
        what a person reads in the prompt pane -- not the specialist's text."""
        settled = feed(
            TaskSettler(),
            complete(output="[PROPOSE_ROUTE:analyst:arithmetic]", proposals_executed=["route"]),
            specialist("17 * 3 = 51\n[NOTE_FOR_ASSISTANT: no tool was needed]"),
            outcome("review_accepted"),
            review("The analyst computed it: 51.\n[REVIEW:accept]"),
        )
        assert settled.status == COMPLETED and settled.settled_by == "review_accepted"
        assert settled.answer == "The analyst computed it: 51."
        assert settled.executed == ["route"]

    def test_acceptance_waits_for_the_review_turn_to_complete(self):
        """The verdict is announced before the review turn's own completion.
        Settling on the announcement would return no answer and miss the
        review turn's tokens."""
        settler = TaskSettler()
        feed(settler, complete(proposals_executed=["route"]), specialist())
        assert settler.feed(outcome("review_accepted")) is None
        assert settler.feed(review("51\n[REVIEW:accept]")).answer == "51"

    def test_a_refine_round_keeps_waiting_and_is_counted(self):
        settler = TaskSettler()
        assert feed(
            settler,
            complete(proposals_executed=["route"]),
            specialist("about fifty"),
            outcome("review_refine", next_round=1),
            review("Not exact.\n[REVIEW:refine:give the exact product]"),
            specialist("51", hid="h-2", round_=1),
        ) is None
        settled = feed(settler, outcome("review_accepted", hid="h-2"),
                       review("51\n[REVIEW:accept]", hid="h-2", round_=1))
        assert settled.status == COMPLETED and settled.answer == "51"
        assert settled.review_rounds == 1
        assert settled.executed == ["route", "route"]

    def test_an_escalated_review_is_a_refusal_with_the_reason(self):
        settled = feed(
            TaskSettler(),
            complete(proposals_executed=["route"]),
            specialist("it depends"),
            outcome("review_escalated", reason="the evidence conflicts"),
            review("I cannot decide this.\n[REVIEW:escalate:the evidence conflicts]"),
        )
        assert (settled.status, settled.settled_by, settled.reason) == (
            REFUSED, "review_escalated", "the evidence conflicts")
        assert settled.answer == ""

    def test_two_hand_offs_settle_when_both_are_accepted(self):
        settler = TaskSettler()
        assert feed(
            settler,
            complete(proposals_executed=["route", "route"]),
            specialist("51", hid="h-1"),
            outcome("review_accepted", hid="h-1"),
            review("The product is 51.\n[REVIEW:accept]", hid="h-1"),
        ) is None
        settled = feed(
            settler,
            specialist("Paris", hid="h-2", role="ingester"),
            outcome("review_accepted", hid="h-2", role="ingester"),
            review("The capital is Paris.\n[REVIEW:accept]", hid="h-2"),
        )
        assert settled.answer == "The product is 51.\n\nThe capital is Paris."

    def test_a_review_turn_that_hands_the_task_on_is_waited_for(self):
        """A review reply may accept one answer and route to another role in
        the same breath.  The task is not settled until that hand-off is."""
        settler = TaskSettler()
        assert feed(
            settler,
            complete(proposals_executed=["route"]),
            specialist("51", hid="h-1"),
            outcome("review_accepted", hid="h-1"),
            review("The product is 51.\n[REVIEW:accept]\n[PROPOSE_ROUTE:ingester:check the units]",
                   hid="h-1", proposals_executed=["route"]),
        ) is None
        settled = feed(
            settler,
            specialist("no units", hid="h-2", role="ingester"),
            outcome("review_accepted", hid="h-2", role="ingester"),
            review("It has no units.\n[REVIEW:accept]", hid="h-2"),
        )
        assert settled.answer == "The product is 51.\n\nIt has no units."
        assert settled.executed == ["route", "route"]

    def test_a_blocked_review_turn_is_a_refusal_not_an_answer(self):
        """A review turn that fails has no verdict marker, which the review
        loop reads as "accept".  Its reply is an error text, not an answer."""
        settled = feed(
            TaskSettler(),
            complete(proposals_executed=["route"]),
            specialist(),
            outcome("review_accepted"),
            review("⚠ the turn failed", blocked=True, block_reason="task_error: ContextOverflow"),
        )
        assert settled.status == REFUSED and "ContextOverflow" in settled.reason


class TestFastFailure:
    def test_a_parked_hand_off_fails_at_once(self):
        """An eval must not wait for a role that is not going to start."""
        settled = feed(TaskSettler(), outcome("handover_parked", role="research_synthesizer"))
        assert settled.status == FAILED and settled.settled_by == "handover_parked"
        assert settled.reason == "role research_synthesizer is not staffed in this collective"

    def test_a_hand_off_dropped_for_an_unstaffed_role_says_so(self):
        settled = feed(TaskSettler(), outcome(
            "handover_dropped", role="research_synthesizer", reason="not_staffed"))
        assert settled.status == FAILED
        assert settled.reason == "role research_synthesizer is not staffed in this collective"

    def test_a_dropped_hand_off_carries_its_reason(self):
        settled = feed(TaskSettler(), outcome("handover_dropped", reason="deadline"))
        assert settled.status == FAILED and settled.settled_by == "handover_dropped"
        assert settled.reason == "the hand-off to analyst was dropped: deadline"

    def test_a_failed_dispatch_fails_with_the_reason(self):
        settled = feed(TaskSettler(), outcome(
            "proposal_dispatch_failed", reason="the hand-off could not be published"))
        assert (settled.status, settled.settled_by) == (FAILED, "proposal_dispatch_failed")
        assert settled.reason == "the hand-off could not be published"

    def test_the_reply_that_follows_a_failure_does_not_become_the_answer(self):
        """The dropped route's own reply arrives next and executed nothing.
        Read alone it would be "a reply with no executed proposal"."""
        settler = TaskSettler()
        feed(settler, outcome("handover_dropped", reason="not_staffed"))
        settled = settler.feed(complete(output="[PROPOSE_ROUTE:research_synthesizer:x]"))
        assert settled.status == FAILED


class TestWhatIsIgnored:
    @pytest.mark.parametrize("trigger", [
        "eval_declined", "handover_released", "handover_waiting",
        "infuse_completed", "lifecycle_result", "reconcile_result",
    ])
    def test_other_outcomes_do_not_settle(self, trigger):
        assert TaskSettler().feed(outcome(trigger)) is None

    def test_other_signals_do_not_settle(self):
        assert TaskSettler().feed({"signal_type": "TASK_PROGRESS", "task_id": TASK}) is None
        assert TaskSettler().feed("not a dict") is None

    def test_nothing_after_settling_changes_the_result(self):
        settler = TaskSettler()
        first = settler.feed(complete(output="Paris"))
        assert settler.feed(complete(output="London")) is first


# ---------------------------------------------------------------------------
# Cost and the record of how ACC answered
# ---------------------------------------------------------------------------


class TestUsageAndTurns:
    def _delegated(self, **review_kw):
        return feed(
            TaskSettler(origin_role="assistant"),
            complete(proposals_executed=["route"], usage=(1000, 20)),
            specialist(usage=(300, 10)),
            outcome("review_accepted"),
            review("51\n[REVIEW:accept]", **review_kw),
        )

    def test_usage_is_summed_over_every_turn(self):
        settled = self._delegated(usage=(500, 5))
        assert settled.usage == {"prompt_tokens": 1800, "completion_tokens": 35, "total_tokens": 1835}

    def test_usage_is_unknown_when_any_turn_reported_none(self):
        """A partial sum would read as "this cost less than it did"."""
        assert self._delegated(usage=None).usage is None

    def test_turns_name_who_answered_in_order(self):
        settled = self._delegated(usage=(500, 5))
        assert settled.turns == [
            {"role": "assistant", "agent_id": "assistant-1", "tokens": 1020},
            {"role": "analyst", "agent_id": "analyst-1", "tokens": 310},
            {"role": "assistant", "agent_id": "assistant-1", "tokens": 505},
        ]

    def test_the_extension_says_how_acc_answered(self):
        ext = self._delegated(usage=(500, 5)).extension()
        assert ext["mode"] == "eval"
        assert ext["settled_by"] == "review_accepted"
        assert ext["executed"] == ["route"] and ext["declined"] == []
        assert ext["review_rounds"] == 0
        assert [t["role"] for t in ext["turns"]] == ["assistant", "analyst", "assistant"]


# ---------------------------------------------------------------------------
# The answer only
# ---------------------------------------------------------------------------


class TestCleanAnswer:
    @pytest.mark.parametrize("text,expected", [
        ("51", "51"),
        ("", ""),
        ("[PROPOSE_ROUTE:research_synthesizer:needs sources]", ""),
        ("Paris\n[PROPOSE_SPAWN:research_synthesizer::for next time]", "Paris"),
        ("`PROPOSE_ROUTE:analyst:arithmetic`\n51", "51"),
        ("PROPOSE_INFUSE:@acc/research-roles:needs it\nParis", "Paris"),
        ("[PROPOSE_LIFECYCLE:scale:analyst:busy] 51", "51"),
        ("51\n[REVIEW:accept]", "51"),
        ("51\n[REVIEW:refine:show the working]", "51"),
        ("17*3=51\n[NOTE_FOR_ASSISTANT: no tool needed]", "17*3=51"),
        ("<reasoning>Prior learnings: none.\nPlan: multiply.</reasoning>\n51", "51"),
        ("<think>17*3</think>51", "51"),
        ("Prior learnings: none found.\n</reasoning>\n51", "51"),
    ])
    def test_what_is_marked_is_removed(self, text, expected):
        assert clean_answer(text) == expected

    def test_a_fenced_example_is_part_of_the_answer(self):
        """The proposal parser does not act on a marker inside a fence; the
        cleaner does not cut it out of the answer either."""
        text = "Use this form:\n```\n[PROPOSE_ROUTE:reviewer:review the draft]\n```"
        assert clean_answer(text) == text

    def test_a_bracket_that_is_not_a_marker_is_kept(self):
        assert clean_answer("See [REVIEWED 2024] and [1].") == "See [REVIEWED 2024] and [1]."

    def test_unmarked_reasoning_cannot_be_removed(self):
        """Stated, not hidden: prose a model writes before its answer is not
        distinguishable from the answer at this layer."""
        text = "We have a simple multiplication. We'll compute 17*3 = 51.\n51"
        assert clean_answer(text) == text
