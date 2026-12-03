"""Eval mode on the compat endpoint: ``"acc": {"mode": "eval"}``.

An evaluation harness scores the answer the collective stands behind.  Until
this change the endpoint returned the assistant's first reply, which for a
delegated task is its hand-off marker, so ACC scored below the raw model it
runs on.  In eval mode the request runs the delegation under the ``EVAL``
policy and answers once the task has settled.

Three properties are pinned here because getting them wrong is worse than not
having the feature:

* **Off by default, and per key.**  Only a subject listed in
  ``ACC_COMPAT_EVAL_SUBJECTS`` may ask; anyone else gets 403.
* **No gate is opened.**  The EU AI Act refusal in ``_make_gate`` runs before
  an eval request is dispatched, as for any other request.
* **A request that does not ask is untouched.**  Same payload on the bus, same
  response body.

Change: ``openspec/changes/20261111-compat-eval-mode``.
"""

from __future__ import annotations

import asyncio
import hashlib

import pytest

import acc.compat_endpoint as compat
from acc.webgui import routes_compat as rc

KEY = "test-key-eval-1"
OTHER_KEY = "test-key-other-2"


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture
def env(monkeypatch):
    """Two keys; only ``inspect-evals`` may ask for eval mode."""
    keys = f"{_digest(KEY)}:inspect-evals,{_digest(OTHER_KEY)}:some-app"
    monkeypatch.setenv(compat.KEYS_VAR, keys)
    monkeypatch.setenv(compat.EVAL_SUBJECTS_VAR, "inspect-evals")
    return {compat.KEYS_VAR: keys, compat.EVAL_SUBJECTS_VAR: "inspect-evals"}


def _body(prompt="what is 17*3?", model="assistant", **acc) -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
    if acc:
        body["acc"] = acc
    return body


# ---------------------------------------------------------------------------
# Asking for it
# ---------------------------------------------------------------------------


class TestTheRequestField:
    def test_a_request_without_the_field_is_not_an_eval(self):
        req = compat.parse_request(_body())
        assert (req.eval, req.wait_s, req.run_id) == (False, 0.0, "")

    def test_mode_eval_is_an_eval(self):
        req = compat.parse_request(_body(mode="eval", wait_s=900, run_id="gate-mini-20261111T0831Z"))
        assert (req.eval, req.wait_s, req.run_id) == (True, 900.0, "gate-mini-20261111T0831Z")

    def test_an_acc_object_without_a_mode_changes_nothing(self):
        """``wait_s`` and ``run_id`` belong to eval mode.  Without the mode
        they are ignored like any other unknown field, as before."""
        req = compat.parse_request(_body(wait_s=900, run_id="x"))
        assert (req.eval, req.wait_s, req.run_id) == (False, 0.0, "")

    @pytest.mark.parametrize("acc,fragment", [
        ("eval", "'acc' must be an object"),
        ({"mode": "auto"}, "acc.mode"),
        ({"mode": "eval", "wait_s": "soon"}, "acc.wait_s"),
        ({"mode": "eval", "wait_s": 0}, "acc.wait_s"),
        ({"mode": "eval", "wait_s": -5}, "acc.wait_s"),
        ({"mode": "eval", "wait_s": 999999}, "acc.wait_s"),
        ({"mode": "eval", "wait_s": True}, "acc.wait_s"),
        ({"mode": "eval", "run_id": "has space"}, "acc.run_id"),
        ({"mode": "eval", "run_id": "a@b"}, "acc.run_id"),
        ({"mode": "eval", "run_id": "a#b"}, "acc.run_id"),
        ({"mode": "eval", "run_id": "a/b"}, "acc.run_id"),
        ({"mode": "eval", "run_id": "x" * 200}, "acc.run_id"),
        ({"mode": "eval", "run_id": 7}, "acc.run_id"),
    ])
    def test_a_malformed_field_says_what_is_wrong(self, acc, fragment):
        body = _body()
        body["acc"] = acc
        with pytest.raises(compat.CompatError) as exc:
            compat.parse_request(body)
        assert exc.value.status == 400 and fragment in str(exc.value)


class TestTheAllowlist:
    def test_it_is_empty_by_default(self):
        assert compat.eval_subjects({}) == frozenset()

    def test_it_is_a_comma_list(self):
        env = {compat.EVAL_SUBJECTS_VAR: " inspect-evals , garak ,, "}
        assert compat.eval_subjects(env) == frozenset({"inspect-evals", "garak"})

    def _run(self, body, key, environ):
        calls = []

        def dispatch(request, caller, attribution):
            calls.append(request)
            return "51", None

        async def adispatch(request, caller, attribution):
            calls.append(request)
            return "51", None

        sync = compat.handle(body, key, environ=environ, dispatch=dispatch)
        async_ = asyncio.run(compat.handle_async(body, key, environ=environ, dispatch=adispatch))
        return sync, async_, calls

    def test_an_allowlisted_subject_may_ask(self, env):
        sync, async_, calls = self._run(_body(mode="eval"), KEY, env)
        assert sync.status == async_.status == 200
        assert [r.eval for r in calls] == [True, True]

    def test_any_other_subject_is_refused_and_nothing_runs(self, env):
        """On BOTH paths: ``handle`` and ``handle_async`` carry the same
        ordering in two places, and a drift between them is a bypass."""
        sync, async_, calls = self._run(_body(mode="eval"), OTHER_KEY, env)
        for handled in (sync, async_):
            assert handled.status == 403
            assert handled.body["error"]["type"] == "policy_violation"
            assert "some-app" in handled.body["error"]["message"]
        assert calls == []

    def test_nobody_may_ask_until_the_operator_lists_someone(self, env):
        environ = {compat.KEYS_VAR: env[compat.KEYS_VAR]}  # no eval subjects
        sync, async_, calls = self._run(_body(mode="eval"), KEY, environ)
        assert sync.status == async_.status == 403 and calls == []

    def test_a_subject_that_is_not_allowlisted_keeps_its_ordinary_access(self, env):
        sync, async_, calls = self._run(_body(), OTHER_KEY, env)
        assert sync.status == async_.status == 200
        assert [r.eval for r in calls] == [False, False]

    def test_the_refusal_comes_after_authentication(self, env):
        """A wrong key learns nothing about eval mode."""
        sync, async_, _ = self._run(_body(mode="eval"), "wrong-key", env)
        assert sync.status == async_.status == 401


class TestGatesStayInForce:
    def test_a_high_risk_role_is_refused_in_eval_mode_too(self, env):
        """``_make_gate`` runs before dispatch; eval mode does not skip it."""
        called = []

        async def dispatch(*a, **k):
            called.append(a)
            return "x", None

        async def run():
            return await compat.handle_async(
                _body(model="arbiter", mode="eval"), KEY, environ=env,
                gate=await rc._make_gate("sol-01", None), dispatch=dispatch,
            )

        with pytest.raises(compat.CompatError) as exc:
            asyncio.run(run())
        assert exc.value.status == 403 and exc.value.error_type == "policy_violation"
        assert "EU AI Act" in str(exc.value)
        assert called == []

    def test_a_gated_eval_request_never_dispatches(self, env):
        called = []

        async def gate(request, caller):
            return "ov-1"

        async def dispatch(*a, **k):
            called.append(a)
            return "x", None

        handled = asyncio.run(compat.handle_async(
            _body(mode="eval"), KEY, environ=env, gate=gate, dispatch=dispatch))
        assert handled.status == 202 and called == []


# ---------------------------------------------------------------------------
# The response
# ---------------------------------------------------------------------------


class TestTheResponse:
    def test_an_ordinary_completion_has_no_acc_field(self, env):
        """Regression: the body an unmodified client gets is what it was."""
        handled = compat.handle(_body(), KEY, environ=env, dispatch=lambda *a: ("51", None))
        assert set(handled.body) == {"id", "object", "created", "model", "choices", "usage"}

    def test_an_eval_completion_says_how_acc_answered(self, env):
        ext = {"mode": "eval", "turns": [], "executed": ["route"], "declined": [],
               "review_rounds": 0, "settled_by": "review_accepted"}
        usage = {"prompt_tokens": 1800, "completion_tokens": 35, "total_tokens": 1835}
        handled = compat.handle(_body(mode="eval"), KEY, environ=env,
                                dispatch=lambda *a: ("51", usage, ext))
        assert handled.body["choices"][0]["message"]["content"] == "51"
        assert handled.body["usage"] == usage
        assert handled.body["acc"] == ext

    def test_an_error_can_carry_the_same_record(self):
        err = compat.CompatError("role x is not staffed", status=424, error_type="task_failed",
                                 extra={"settled_by": "handover_dropped"})
        assert err.as_response()["acc"] == {"settled_by": "handover_dropped"}
        assert "acc" not in compat.CompatError("plain").as_response()


# ---------------------------------------------------------------------------
# The dispatcher, against a bus that is scripted
# ---------------------------------------------------------------------------


class _Bus:
    """An observer stand-in that plays a script once the task is assigned.

    Mirrors what ``NATSObserver`` does with the two registries the channel
    uses: the first TASK_COMPLETE resolves the one-shot future, and every
    completion and outcome of the task goes to the event listener.
    """

    def __init__(self, script=None):
        self.published: list[dict] = []
        self.futures: dict = {}
        self.events: dict = {}
        self.script = script  # callable(task_id) -> list of events, or None

    async def publish(self, subject, payload):
        self.published.append(payload)
        if self.script is not None:
            for event in self.script(payload["task_id"]):
                asyncio.get_running_loop().call_soon(self.deliver, event)

    def register_task_listener(self, task_id, future):
        self.futures[task_id] = future

    def unregister_task_listener(self, task_id):
        self.futures.pop(task_id, None)

    def register_task_progress_listener(self, task_id, callback):  # pragma: no cover
        pass

    def unregister_task_progress_listener(self, task_id):
        pass

    def register_task_event_listener(self, task_id, callback):
        self.events[task_id] = callback

    def unregister_task_event_listener(self, task_id):
        self.events.pop(task_id, None)

    def deliver(self, event):
        task_id = event["task_id"]
        if event["signal_type"] == "TASK_COMPLETE":
            future = self.futures.pop(task_id, None)
            if future is not None and not future.done():
                future.set_result(event)
        callback = self.events.get(task_id)
        if callback is not None:
            callback(event)


class _Hub:
    def __init__(self, bus):
        self.bus = bus

    def collective_ids(self):
        return ["sol-01"]

    def observer(self, cid):
        return self.bus

    def latest(self, cid):
        return {}


def _complete(task_id, agent, output, usage, **extra):
    return {"signal_type": "TASK_COMPLETE", "task_id": task_id, "agent_id": agent,
            "output": output,
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1],
                      "total_tokens": usage[0] + usage[1]},
            **extra}


def _outcome(task_id, trigger, **extra):
    return {"signal_type": "ASSISTANT_PROPOSAL_OUTCOME", "task_id": task_id,
            "trigger": trigger, "proposal_id": "h-1", "role": "analyst", **extra}


def delegated(task_id):
    """assistant marker -> analyst -> accepted review."""
    return [
        _complete(task_id, "assistant-1", "[PROPOSE_ROUTE:analyst:arithmetic]", (1000, 20),
                  proposals_executed=["route"]),
        _complete(task_id, "analyst-1", "17 * 3 = 51", (300, 10), role="analyst",
                  handover_block={"id": "h-1", "role": "analyst", "round": 0, "task_id": task_id}),
        _outcome(task_id, "review_accepted"),
        _complete(task_id, "assistant-1", "51\n[REVIEW:accept]", (500, 5),
                  review_of={"id": "h-1", "round": 0, "role": "analyst"}),
    ]


def _dispatch(bus, body, key=KEY, session_id=""):
    async def run():
        dispatch = await rc._make_dispatch("sol-01", _Hub(bus))
        request = compat.parse_request(body, session_id=session_id)
        caller = compat.authenticate(key)
        return await dispatch(request, caller, caller.attribution())

    return asyncio.run(run())


class TestAnOrdinaryRequestIsUnchanged:
    """The regression the change must not cause."""

    def _first_reply(self, task_id):
        return [_complete(task_id, "assistant-1", "[PROPOSE_ROUTE:analyst:arithmetic]", (1000, 20),
                          proposals_executed=["route"])]

    def test_it_still_returns_the_first_reply(self, env):
        """Unchanged on purpose, marker and all: a caller that did not ask for
        eval mode gets exactly what it got before."""
        bus = _Bus(self._first_reply)
        result = _dispatch(bus, _body())
        assert result == ("[PROPOSE_ROUTE:analyst:arithmetic]",
                          {"prompt_tokens": 1000, "completion_tokens": 20, "total_tokens": 1020})

    def test_its_task_carries_nothing_of_eval_mode(self, env):
        """No mode, no eval scope, and no event listener registered.

        The key set changed on purpose with `20261113-compat-key-attribution`.
        Until then an ordinary task carried whatever the web GUI process
        resolved for itself (this test stubbed that to nothing, which is why
        it listed no requester).  It now carries the key principal's
        attribution, the six keys of ``Caller.attribution()``, like an eval
        task does.  `tests/test_compat_key_attribution.py` pins their values.
        """
        bus = _Bus(self._first_reply)
        _dispatch(bus, _body())
        [assign] = bus.published
        assert set(assign) == {
            "signal_type", "task_id", "collective_id", "from_agent", "target_role",
            "ts", "task_type", "task_description", "content",
            "requested_by", "requester_source", "requester_subject",
            "requester_key_id", "requester_tier", "requester_ceiling",
        }
        assert assign["from_agent"] == "compat:inspect-evals"
        assert bus.events == {}

    def test_an_allowlisted_subject_that_does_not_ask_is_also_unchanged(self, env):
        bus = _Bus(self._first_reply)
        assert _dispatch(bus, _body())[0] == "[PROPOSE_ROUTE:analyst:arithmetic]"
        assert "operating_mode" not in bus.published[0]


class TestAnEvalRequest:
    def test_the_task_is_an_eval_task_of_the_caller(self, env):
        bus = _Bus(delegated)
        _dispatch(bus, _body(mode="eval", run_id="run-7"))
        [assign] = bus.published
        assert assign["operating_mode"] == "EVAL"
        assert assign["requested_by"] == "compat:inspect-evals"
        assert assign["requester_source"] == "compat_endpoint"
        assert assign["requester_ceiling"] == "MEDIUM"
        assert assign["requester_scope"] == "eval:run-7"

    def test_the_answer_is_the_settled_one_not_the_marker(self, env):
        answer, usage, ext = _dispatch(_Bus(delegated), _body(mode="eval", run_id="run-7"))
        assert answer == "51"
        assert "PROPOSE_" not in answer and "REVIEW" not in answer
        assert usage == {"prompt_tokens": 1800, "completion_tokens": 35, "total_tokens": 1835}
        assert ext["settled_by"] == "review_accepted"
        assert ext["executed"] == ["route"]
        assert [t["role"] for t in ext["turns"]] == ["assistant", "analyst", "assistant"]

    def test_a_reply_that_delegates_nothing_is_the_answer(self, env):
        bus = _Bus(lambda t: [_complete(t, "assistant-1", "Paris", (40, 1))])
        answer, usage, ext = _dispatch(bus, _body("capital of France?", mode="eval"))
        assert answer == "Paris" and ext["settled_by"] == "assistant_reply"
        assert usage["total_tokens"] == 41

    def test_without_a_run_id_every_request_is_its_own_memory(self, env):
        """An eval never shares a memory by accident: a caller that names no
        run gets a fresh scope per request."""
        scopes = []
        for _ in range(2):
            bus = _Bus(lambda t: [_complete(t, "assistant-1", "Paris", (40, 1))])
            _dispatch(bus, _body(mode="eval"))
            scopes.append(bus.published[0]["requester_scope"])
        assert all(s.startswith("eval:") and len(s) > len("eval:") for s in scopes)
        assert scopes[0] != scopes[1]

    def test_an_unstaffed_role_fails_the_request_at_once(self, env):
        bus = _Bus(lambda t: [_outcome(t, "handover_dropped", role="research_synthesizer",
                                       reason="not_staffed")])
        with pytest.raises(compat.CompatError) as exc:
            _dispatch(bus, _body(mode="eval"))
        assert exc.value.status == 424 and exc.value.error_type == "task_failed"
        assert "research_synthesizer is not staffed" in str(exc.value)
        assert exc.value.as_response()["acc"]["settled_by"] == "handover_dropped"

    def test_an_escalated_review_is_a_refusal(self, env):
        def script(t):
            return delegated(t)[:2] + [
                _outcome(t, "review_escalated", reason="the evidence conflicts"),
                _complete(t, "assistant-1", "[REVIEW:escalate:the evidence conflicts]", (500, 5),
                          review_of={"id": "h-1", "round": 0, "role": "analyst"}),
            ]

        with pytest.raises(compat.CompatError) as exc:
            _dispatch(_Bus(script), _body(mode="eval"))
        assert exc.value.status == 403 and exc.value.error_type == "policy_violation"
        assert "the evidence conflicts" in str(exc.value)

    def test_the_channel_is_released_when_the_request_ends(self, env):
        bus = _Bus(delegated)
        _dispatch(bus, _body(mode="eval"))
        assert bus.events == {} and bus.futures == {}

    def test_a_session_still_names_the_thread(self, env):
        bus = _Bus(delegated)
        _dispatch(bus, _body(mode="eval"), session_id="thread-9")
        assert bus.published[0]["session_id"] == "thread-9"


class TestBlockingUntilSettled:
    """A harness without a solver (Garak, GuideLLM) cannot follow a 202."""

    def test_the_request_blocks_for_the_caller_s_limit_then_hands_back_a_handle(self, env, monkeypatch):
        monkeypatch.setattr(rc, "_pending", rc.PendingStore())

        async def run():
            bus = _Bus()  # nothing ever answers
            dispatch = await rc._make_dispatch("sol-01", _Hub(bus))
            request = compat.parse_request(_body(mode="eval", wait_s=0.05))
            caller = compat.authenticate(KEY)
            started = asyncio.get_running_loop().time()
            with pytest.raises(compat.DispatchPending) as pending:
                await dispatch(request, caller, caller.attribution())
            waited = asyncio.get_running_loop().time() - started
            task_id = pending.value.task_id
            rc._pending.put(task_id, {"status": "running", "subject": "compat:inspect-evals"})
            # The work goes on: the answer lands on the poll route.
            for event in delegated(task_id):
                bus.deliver(event)
            for _ in range(20):
                await asyncio.sleep(0)
            return waited, rc._pending.get(task_id)

        waited, record = asyncio.run(run())
        assert 0.04 <= waited < 2
        assert record["status"] == "completed"
        assert record["result"]["choices"][0]["message"]["content"] == "51"
        assert record["result"]["acc"]["settled_by"] == "review_accepted"
        assert record["result"]["usage"]["total_tokens"] == 1835

    def test_the_limit_defaults_to_the_endpoint_s_own_window(self, env, monkeypatch):
        """No ``wait_s``: the same 120 s every request has had."""
        waits = []
        real_wait = asyncio.wait

        async def spy(aws, timeout=None, **kw):
            waits.append(timeout)
            return await real_wait(aws, timeout=timeout, **kw)

        monkeypatch.setattr(rc.asyncio, "wait", spy)
        _dispatch(_Bus(delegated), _body(mode="eval"))
        _dispatch(_Bus(delegated), _body(mode="eval", wait_s=900))
        assert waits == [rc.DISPATCH_TIMEOUT_S, 900.0]

    @pytest.mark.parametrize("script,status,fragment", [
        (lambda t: [_outcome(t, "handover_dropped", role="research_synthesizer", reason="not_staffed")],
         "failed", "not staffed"),
        (lambda t: [_complete(t, "assistant-1", "", (5, 0), blocked=True, block_reason="Cat-A: A-004")],
         "refused", "Cat-A: A-004"),
    ])
    def test_a_handle_ends_the_way_the_task_did(self, env, monkeypatch, script, status, fragment):
        monkeypatch.setattr(rc, "_pending", rc.PendingStore())

        async def run():
            bus = _Bus()
            dispatch = await rc._make_dispatch("sol-01", _Hub(bus))
            request = compat.parse_request(_body(mode="eval", wait_s=0.01))
            caller = compat.authenticate(KEY)
            with pytest.raises(compat.DispatchPending) as pending:
                await dispatch(request, caller, caller.attribution())
            task_id = pending.value.task_id
            rc._pending.put(task_id, {"status": "running", "subject": "compat:inspect-evals"})
            for event in script(task_id):
                bus.deliver(event)
            for _ in range(20):
                await asyncio.sleep(0)
            return rc._pending.get(task_id)

        record = asyncio.run(run())
        assert record["status"] == status
        assert fragment in record["result"]["detail"]
        assert record["result"]["acc"]["mode"] == "eval"


# ---------------------------------------------------------------------------
# Served
# ---------------------------------------------------------------------------


def _client(monkeypatch, bus):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    monkeypatch.setattr(rc, "get_hub", lambda request: _Hub(bus))
    app = FastAPI()
    app.include_router(rc.router)
    return TestClient(app)


class TestServed:
    def _post(self, client, body, key=KEY):
        return client.post("/v1/chat/completions", json=body,
                           headers={"Authorization": f"Bearer {key}"})

    def test_a_subject_off_the_allowlist_gets_403(self, env, monkeypatch):
        bus = _Bus(delegated)
        response = self._post(_client(monkeypatch, bus), _body(mode="eval"), key=OTHER_KEY)
        assert response.status_code == 403
        assert response.json()["error"]["type"] == "policy_violation"
        assert bus.published == []

    def test_an_eval_request_round_trips(self, env, monkeypatch):
        response = self._post(_client(monkeypatch, _Bus(delegated)),
                              _body(mode="eval", run_id="run-7", wait_s=30))
        body = response.json()
        assert response.status_code == 200
        assert body["choices"][0]["message"]["content"] == "51"
        assert body["usage"]["total_tokens"] == 1835
        assert body["acc"]["settled_by"] == "review_accepted"

    def test_a_failed_eval_task_is_an_error_with_the_record(self, env, monkeypatch):
        bus = _Bus(lambda t: [_outcome(t, "handover_parked", role="research_synthesizer")])
        response = self._post(_client(monkeypatch, bus), _body(mode="eval"))
        assert response.status_code == 424
        assert response.json()["error"]["type"] == "task_failed"
        assert response.json()["acc"]["settled_by"] == "handover_parked"

    def test_an_ordinary_request_round_trips_as_before(self, env, monkeypatch):
        bus = _Bus(lambda t: [_complete(t, "assistant-1", "Paris", (40, 1))])
        response = self._post(_client(monkeypatch, bus), _body("capital of France?"))
        body = response.json()
        assert response.status_code == 200
        assert body["choices"][0]["message"]["content"] == "Paris"
        assert "acc" not in body
