"""The mobile API, slice 1 (vault proposal 064).

The test that matters is `test_someone_elses_session_is_not_found`: the phone
is a personal device, and a session id must not open another person's
conversation -- nor reveal that it exists.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from acc import tracelog  # noqa: E402

OP = {"Authorization": "Bearer op-secret"}
VIEW = {"Authorization": "Bearer view-secret"}
OP_OWNER = "webgui:token:operator"
VIEW_OWNER = "webgui:token:viewer"


class _FakeObserver:
    #: The last observer built, so a test can see what was published and
    #: deliver a TASK_COMPLETE.
    last: "_FakeObserver | None" = None

    def __init__(self, nats_url, collective_id, update_queue, nkey_seed_path=None):
        self.collective_id = collective_id
        self.published: list[tuple] = []
        self.listeners: dict = {}
        self.progress_listeners: dict = {}
        _FakeObserver.last = self

    async def connect(self):
        return None

    async def subscribe(self):
        return None

    async def close(self):
        return None

    async def publish(self, subject, payload):
        self.published.append((subject, payload))

    def register_task_listener(self, task_id, future):
        self.listeners[task_id] = future

    def unregister_task_listener(self, task_id):
        self.listeners.pop(task_id, None)

    def register_task_progress_listener(self, task_id, callback):
        self.progress_listeners.setdefault(task_id, []).append(callback)

    def unregister_task_progress_listener(self, task_id):
        return None

    def progress(self, task_id, **progress):
        """Deliver TASK_PROGRESS, on the app's loop like the real routing path."""
        loop = self.listeners[task_id].get_loop()
        data = {"task_id": task_id, "progress": progress}
        for cb in self.progress_listeners.get(task_id, []):
            loop.call_soon_threadsafe(cb, data)

    def complete(self, task_id, **payload):
        """Deliver TASK_COMPLETE from the test thread to the app's loop."""
        future = self.listeners.pop(task_id)
        future.get_loop().call_soon_threadsafe(
            future.set_result, {"task_id": task_id, "agent_id": "a1", **payload})


def _app(monkeypatch, tmp_path, *, mobile: bool = True):
    import acc.tui.client as tui_client

    monkeypatch.setattr(tui_client, "NATSObserver", _FakeObserver)
    monkeypatch.setenv("ACC_COLLECTIVE_IDS", "sol-01")
    monkeypatch.setenv("ACC_WEBGUI_AUTH_MODE", "token")
    monkeypatch.setenv("ACC_WEBGUI_OPERATOR_TOKEN", "op-secret")
    monkeypatch.setenv("ACC_WEBGUI_VIEWER_TOKEN", "view-secret")
    monkeypatch.setenv("ACC_TRACELOG_DIR", str(tmp_path))
    monkeypatch.delenv("ACC_TRACELOG_ENABLED", raising=False)
    if mobile:
        monkeypatch.setenv("ACC_WEBGUI_MOBILE", "1")
    else:
        monkeypatch.delenv("ACC_WEBGUI_MOBILE", raising=False)
    from acc.webgui.app import create_app

    return TestClient(create_app())


def _turn(session_id: str, owner: str, prompt: str, reply: str, task_id: str = "t1"):
    tracelog.emit(session_id, tracelog.KIND_SESSION_START)
    tracelog.emit(session_id, tracelog.KIND_PROMPT_IN, task_id=task_id,
                  role="assistant", prompt=prompt, requested_by=owner)
    tracelog.emit(session_id, tracelog.KIND_REPLY_OUT, task_id=task_id,
                  role="assistant", reply=reply, blocked=False)


class TestMounting:
    def test_off_by_default(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path, mobile=False) as c:
            assert c.get("/api/m/instance", headers=OP).status_code == 404

    def test_needs_authentication(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            assert c.get("/api/m/instance").status_code == 401
            assert c.get("/api/m/sessions").status_code == 401

    def test_instance_says_who_you_are(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            body = c.get("/api/m/instance", headers=VIEW).json()
        assert body == {"api_version": 1, "auth_mode": "token",
                        "user": "token:viewer", "role": "viewer", "owner": VIEW_OWNER}


class TestMySessions:
    def test_lists_only_mine(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _turn("s-op", OP_OWNER, "hello", "hi")
            _turn("s-view", VIEW_OWNER, "status?", "green")
            tracelog.emit("s-nobody", tracelog.KIND_SESSION_START)
            body = c.get("/api/m/sessions", headers=OP).json()
        assert [s["session_id"] for s in body["sessions"]] == ["s-op"]
        assert body["total"] == 1

    def test_transcript_in_order_with_cursor(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _turn("s1", OP_OWNER, "first", "one", task_id="t1")
            _turn("s1", OP_OWNER, "second", "two", task_id="t2")
            full = c.get("/api/m/sessions/s1", headers=OP).json()
            texts = [(t["kind"], t["text"]) for t in full["turns"]]
            assert texts == [("prompt", "first"), ("reply", "one"),
                             ("prompt", "second"), ("reply", "two")]
            cursor = full["turns"][1]["seq"]
            newer = c.get(f"/api/m/sessions/s1?after={cursor}", headers=OP).json()
        assert [t["text"] for t in newer["turns"]] == ["second", "two"]
        assert full["session"]["owner"] == OP_OWNER

    def test_someone_elses_session_is_not_found(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _turn("s-view", VIEW_OWNER, "private", "reply")
            theirs = c.get("/api/m/sessions/s-view", headers=OP)
            missing = c.get("/api/m/sessions/no-such", headers=OP)
        assert theirs.status_code == missing.status_code == 404
        assert theirs.json() == missing.json()


class TestTheAgentRecordsTheOwner:
    """Without this the list above is empty for every live session."""

    def _fake(self):
        return SimpleNamespace(config=SimpleNamespace(agent=SimpleNamespace(role="assistant")),
                               _active_role=None, _agent_id="a1")

    def test_prompt_in_carries_the_requester(self, monkeypatch, tmp_path):
        from acc import sessions
        from acc.agent import Agent

        monkeypatch.setenv("ACC_TRACELOG_DIR", str(tmp_path))
        monkeypatch.delenv("ACC_TRACELOG_ENABLED", raising=False)
        Agent._tracelog_prompt_in(self._fake(), {
            "task_id": "t1", "session_id": "s1", "content": "hi",
            "requested_by": OP_OWNER, "requester_source": "webgui",
        }, "sol-01")
        assert sessions.get("s1").owner == OP_OWNER

    def test_no_requester_writes_no_field(self, monkeypatch, tmp_path):
        from acc.agent import Agent

        monkeypatch.setenv("ACC_TRACELOG_DIR", str(tmp_path))
        monkeypatch.delenv("ACC_TRACELOG_ENABLED", raising=False)
        Agent._tracelog_prompt_in(self._fake(), {
            "task_id": "t2", "session_id": "s2", "content": "hi",
        }, "sol-01")
        (rec,) = [r for r in tracelog.load_session("s2") if r["kind"] == "prompt_in"]
        assert "requested_by" not in rec


# ---------------------------------------------------------------------------
# Slice 2 -- send a turn
# ---------------------------------------------------------------------------

TURN = {"collective_id": "sol-01", "content": "what changed today?"}


def _poll(c, task_id, headers, until=("completed", "refused")):
    import time

    for _ in range(100):
        body = c.get(f"/api/m/tasks/{task_id}", headers=headers).json()
        if body["status"] in until:
            return body
        time.sleep(0.02)
    raise AssertionError(f"task {task_id} stayed {body['status']}")


class TestSendATurn:
    def test_a_new_session_answers_202_at_once(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            r = c.post("/api/m/sessions", json=TURN, headers=OP)
            assert r.status_code == 202
            body = r.json()
            assert body["status"] == "running"
            assert body["session_id"].startswith("sess-")
            (subject, payload), = _FakeObserver.last.published
            assert subject.endswith("task.assign")
            assert payload["session_id"] == body["session_id"]
            assert payload["requested_by"] == OP_OWNER
            assert payload["target_role"] == "assistant"
            running = c.get(f"/api/m/tasks/{body['task_id']}", headers=OP).json()
            assert running["status"] == "running" and running["result"] is None

    def test_the_handle_resolves_with_the_reply(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            task_id = c.post("/api/m/sessions", json=TURN, headers=OP).json()["task_id"]
            _FakeObserver.last.complete(task_id, output="three merges")
            done = _poll(c, task_id, OP)
        assert done["status"] == "completed"
        assert done["result"]["output"] == "three merges"
        assert done["result"]["blocked"] is False

    def test_a_blocked_reply_is_refused_not_completed(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            task_id = c.post("/api/m/sessions", json=TURN, headers=OP).json()["task_id"]
            _FakeObserver.last.complete(task_id, blocked=True, block_reason="Cat-A A-017")
            done = _poll(c, task_id, OP)
        assert done["status"] == "refused"
        assert done["result"]["block_reason"] == "Cat-A A-017"

    def test_a_turn_continues_my_session(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _turn("s-op", OP_OWNER, "hello", "hi")
            r = c.post("/api/m/sessions/s-op/turn", json=TURN, headers=OP)
            assert r.status_code == 202
            assert r.json()["session_id"] == "s-op"
            (_, payload), = _FakeObserver.last.published
        assert payload["session_id"] == "s-op"

    def test_cannot_write_into_someone_elses_session(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _turn("s-view", VIEW_OWNER, "private", "reply")
            theirs = c.post("/api/m/sessions/s-view/turn", json=TURN, headers=OP)
            missing = c.post("/api/m/sessions/no-such/turn", json=TURN, headers=OP)
            assert theirs.status_code == missing.status_code == 404
            assert theirs.json() == missing.json()
            assert _FakeObserver.last.published == []

    def test_viewers_cannot_send(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            assert c.post("/api/m/sessions", json=TURN, headers=VIEW).status_code == 403

    def test_unknown_collective_is_404(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            r = c.post("/api/m/sessions", json={**TURN, "collective_id": "nope"}, headers=OP)
        assert r.status_code == 404

    def test_only_the_sender_can_poll_the_handle(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            task_id = c.post("/api/m/sessions", json=TURN, headers=OP).json()["task_id"]
            theirs = c.get(f"/api/m/tasks/{task_id}", headers=VIEW)
            missing = c.get("/api/m/tasks/no-such", headers=VIEW)
        assert theirs.status_code == missing.status_code == 404
        assert theirs.json() == missing.json()


# ---------------------------------------------------------------------------
# Slice 3 -- the event stream
# ---------------------------------------------------------------------------


def _cursor(c, headers):
    """Where the stream is now; events left by earlier tests sit behind it."""
    return c.get("/api/m/events", headers=headers).json()["cursor"]


def _events_until(c, headers, after, count):
    import time

    got = []
    for _ in range(100):
        body = c.get(f"/api/m/events?after={after}", headers=headers).json()
        got += body["events"]
        after = body["cursor"]
        if len(got) >= count:
            return got, after
        time.sleep(0.02)
    raise AssertionError(f"expected {count} events, got {got}")


class TestEventStream:
    def test_needs_authentication(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            assert c.get("/api/m/events").status_code == 401

    def test_progress_then_done_reach_the_sender(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            start = _cursor(c, OP)
            sent = c.post("/api/m/sessions", json=TURN, headers=OP).json()
            obs = _FakeObserver.last
            obs.progress(sent["task_id"], current_step=1, total_steps_estimated=3,
                         step_label="Reading the board")
            obs.complete(sent["task_id"], output="done")
            got, cursor = _events_until(c, OP, start, 2)
            again = c.get(f"/api/m/events?after={cursor}", headers=OP).json()
        progress, done = got
        assert progress["type"] == "task.progress"
        assert (progress["step"], progress["total"], progress["label"]) == (1, 3, "Reading the board")
        assert done == {"seq": done["seq"], "type": "task.done", "task_id": sent["task_id"],
                        "session_id": sent["session_id"], "status": "completed"}
        assert progress["seq"] < done["seq"]
        assert again["events"] == [] and again["reset"] is False

    def test_nobody_else_sees_my_events(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            start = _cursor(c, VIEW)
            task_id = c.post("/api/m/sessions", json=TURN, headers=OP).json()["task_id"]
            _FakeObserver.last.complete(task_id, output="mine")
            _poll(c, task_id, OP)
            theirs = c.get(f"/api/m/events?after={start}", headers=VIEW).json()
        assert theirs["events"] == []

    def test_a_waiting_poll_wakes_on_my_event(self, monkeypatch, tmp_path):
        import threading
        import time

        with _app(monkeypatch, tmp_path) as c:
            start = _cursor(c, OP)
            task_id = c.post("/api/m/sessions", json=TURN, headers=OP).json()["task_id"]
            result = {}

            def poll():
                t0 = time.monotonic()
                result["body"] = c.get(f"/api/m/events?after={start}&wait=10", headers=OP).json()
                result["took"] = time.monotonic() - t0

            waiter = threading.Thread(target=poll)
            waiter.start()
            time.sleep(0.2)
            _FakeObserver.last.complete(task_id, output="ok")
            waiter.join(timeout=10)
        assert [e["type"] for e in result["body"]["events"]] == ["task.done"]
        assert result["took"] < 5

    def test_an_empty_wait_returns_after_the_timeout(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            start = _cursor(c, VIEW)
            body = c.get(f"/api/m/events?after={start}&wait=0.2", headers=VIEW).json()
        assert body == {"events": [], "cursor": start, "reset": False}

    def test_wait_is_capped(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            assert c.get("/api/m/events?wait=31", headers=OP).status_code == 422


def test_a_client_away_too_long_is_told_to_reset(monkeypatch):
    from acc.webgui import routes_mobile as m

    monkeypatch.setattr(m, "EVENT_BUFFER", 3)
    log = m.EventLog()
    for i in range(5):
        log.publish("webgui:a", {"type": "task.progress", "n": i})
    log.publish("webgui:b", {"type": "task.progress"})

    kept, reset = log.since("webgui:a", 0)
    assert [e["n"] for e in kept] == [2, 3, 4] and reset is True
    # A cursor at or past the newest lost event has missed nothing.
    assert log.since("webgui:a", 2) == (kept, False)
    assert log.since("webgui:b", 0)[1] is False


# ---------------------------------------------------------------------------
# Slice 4 -- decisions
# ---------------------------------------------------------------------------


def _row(oid, requester, **extra):
    return {"oversight_id": oid, "task_id": f"task-{oid}", "risk_level": "HIGH",
            "summary": f"run {oid}", "submitted_at_ms": 1000, "status": "PENDING",
            "requester": requester, "timeout_ms": 9_000, "evidence": ["rm -rf build/"],
            **extra}


def _seed(c, pending, recent=()):
    """Put a snapshot where the hub keeps the latest, then tell the watcher, as
    the hub's drain loop does."""
    from acc.webgui import routes_mobile

    data = {"collective_id": "sol-01", "oversight_pending_items": list(pending),
            "oversight_recent_items": list(recent)}
    c.app.state.hub._latest["sol-01"] = data
    routes_mobile._watcher.on_snapshot("sol-01", data)


DECIDE = {"collective_id": "sol-01", "decision": "APPROVE"}


class TestDecisions:
    def test_lists_only_decisions_on_my_work(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_row("o1", OP_OWNER), _row("o2", VIEW_OWNER), _row("o3", "")])
            mine = c.get("/api/m/decisions", headers=OP).json()["decisions"]
        assert [d["oversight_id"] for d in mine] == ["o1"]
        assert mine[0]["decide_by_ms"] == 9_000
        assert mine[0]["evidence"] == ["rm -rf build/"]
        assert mine[0]["collective_id"] == "sol-01"

    def test_approving_publishes_what_the_webgui_publishes(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_row("o1", OP_OWNER)])
            r = c.post("/api/m/decisions/o1", json={**DECIDE, "reason": "from my phone"},
                       headers=OP)
            (subject, payload), = _FakeObserver.last.published
        assert r.status_code == 200 and r.json()["decision"] == "APPROVE"
        from acc.signals import subject_oversight_decision
        assert subject == subject_oversight_decision("sol-01", "o1")
        assert payload["signal_type"] == "OVERSIGHT_DECISION"
        assert payload["oversight_id"] == "o1"
        assert payload["approver_id"] == "webgui:token:operator"
        assert payload["reason"] == "from my phone"

    def test_an_answer_travels_with_the_decision(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_row("o1", OP_OWNER, question={"prompt": "allow?"})])
            c.post("/api/m/decisions/o1", json={**DECIDE, "answer": "1"}, headers=OP)
            (_, payload), = _FakeObserver.last.published
        assert payload["answer"] == "1"

    def test_cannot_decide_someone_elses(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_row("o2", VIEW_OWNER)])
            theirs = c.post("/api/m/decisions/o2", json=DECIDE, headers=OP)
            missing = c.post("/api/m/decisions/nope", json=DECIDE, headers=OP)
            wrong_collective = c.post("/api/m/decisions/o2",
                                      json={**DECIDE, "collective_id": "sol-02"}, headers=OP)
            assert theirs.status_code == missing.status_code == wrong_collective.status_code == 404
            assert theirs.json() == missing.json()
            assert _FakeObserver.last.published == []

    def test_a_bad_decision_is_422_and_publishes_nothing(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_row("o1", OP_OWNER)])
            r = c.post("/api/m/decisions/o1", json={**DECIDE, "decision": "MAYBE"}, headers=OP)
            assert r.status_code == 422
            assert _FakeObserver.last.published == []

    def test_viewers_cannot_decide(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_row("o9", VIEW_OWNER)])
            assert c.post("/api/m/decisions/o9", json=DECIDE, headers=VIEW).status_code == 403


class TestDecisionEvents:
    def test_raised_then_settled_reach_the_requester_only(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [])
            op_start, view_start = _cursor(c, OP), _cursor(c, VIEW)
            _seed(c, [_row("e1", OP_OWNER)])
            _seed(c, [_row("e1", OP_OWNER)])  # unchanged: nothing new
            _seed(c, [], recent=[{"oversight_id": "e1", "status": "APPROVED", "answer": "1"}])
            mine = c.get(f"/api/m/events?after={op_start}", headers=OP).json()["events"]
            theirs = c.get(f"/api/m/events?after={view_start}", headers=VIEW).json()["events"]
        raised, settled = mine
        assert raised["type"] == "decision.raised" and raised["oversight_id"] == "e1"
        assert raised["summary"] == "run e1" and raised["decide_by_ms"] == 9_000
        assert settled == {"seq": settled["seq"], "type": "decision.settled",
                           "oversight_id": "e1", "collective_id": "sol-01",
                           "task_id": "task-e1", "status": "APPROVED", "answer": "1"}
        assert theirs == []

    def test_a_row_that_vanished_unseen_settles_with_no_status(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [])
            start = _cursor(c, OP)
            _seed(c, [_row("e2", OP_OWNER)])
            _seed(c, [])
            events = c.get(f"/api/m/events?after={start}", headers=OP).json()["events"]
        assert [(e["type"], e.get("status")) for e in events] == [
            ("decision.raised", None), ("decision.settled", "")]


def test_the_hub_feeds_snapshot_listeners(monkeypatch):
    import asyncio

    import acc.tui.client as tui_client
    from acc.webgui.observers import ObserverHub

    monkeypatch.setattr(tui_client, "NATSObserver", _FakeObserver)
    seen = []

    async def _exercise():
        hub = ObserverHub("nats://x:4222", ["sol-01"])

        def broken(cid, data):
            raise RuntimeError("a listener bug must not stop the fan-out")

        hub.add_snapshot_listener(broken)
        hub.add_snapshot_listener(lambda cid, data: seen.append((cid, data)))
        await hub.start()
        await hub._queues["sol-01"].put({"collective_id": "sol-01"})
        await asyncio.sleep(0.05)
        latest = hub.latest("sol-01")
        await hub.stop()
        return latest

    latest = asyncio.run(_exercise())
    assert seen == [("sol-01", {"collective_id": "sol-01"})]
    assert latest == {"collective_id": "sol-01"}


# ---------------------------------------------------------------------------
# Slice 5 -- devices and push
# ---------------------------------------------------------------------------

PHONE = {"platform": "ios", "push_token": "apns-token-abc", "name": "my iPhone"}


@pytest.fixture()
def devices_file(monkeypatch, tmp_path):
    path = tmp_path / "devices" / "mobile-devices.json"
    monkeypatch.setenv("ACC_WEBGUI_MOBILE_DEVICES", str(path))
    monkeypatch.delenv("ACC_WEBGUI_PUSH_URL", raising=False)
    return path


class TestDevices:
    def test_register_list_remove(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            r = c.post("/api/m/devices", json=PHONE, headers=VIEW)
            assert r.status_code == 201
            device = r.json()
            assert device["platform"] == "ios" and device["name"] == "my iPhone"
            assert "push_token" not in device  # never echoed back
            listed = c.get("/api/m/devices", headers=VIEW).json()
            assert [d["device_id"] for d in listed["devices"]] == [device["device_id"]]
            assert listed["push_enabled"] is False
            assert c.delete(f"/api/m/devices/{device['device_id']}", headers=VIEW).status_code == 204
            assert c.get("/api/m/devices", headers=VIEW).json()["devices"] == []

    def test_survives_a_restart_in_an_owner_only_file(self, monkeypatch, tmp_path, devices_file):
        import os
        import stat

        from acc.webgui.mobile_push import DeviceStore

        with _app(monkeypatch, tmp_path) as c:
            c.post("/api/m/devices", json=PHONE, headers=VIEW)
        (saved,) = DeviceStore(devices_file).for_owner(VIEW_OWNER)
        assert saved["push_token"] == "apns-token-abc"
        if os.name == "posix":
            assert stat.S_IMODE(devices_file.stat().st_mode) == 0o600

    def test_someone_elses_device_is_not_found(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            theirs = c.post("/api/m/devices", json=PHONE, headers=VIEW).json()["device_id"]
            assert c.get("/api/m/devices", headers=OP).json()["devices"] == []
            assert c.delete(f"/api/m/devices/{theirs}", headers=OP).status_code == 404
            assert len(c.get("/api/m/devices", headers=VIEW).json()["devices"]) == 1

    def test_a_token_belongs_to_one_person(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            c.post("/api/m/devices", json=PHONE, headers=VIEW)
            c.post("/api/m/devices", json=PHONE, headers=VIEW)  # re-register: no duplicate
            assert len(c.get("/api/m/devices", headers=VIEW).json()["devices"]) == 1
            c.post("/api/m/devices", json=PHONE, headers=OP)  # signed in as someone else
            assert c.get("/api/m/devices", headers=VIEW).json()["devices"] == []
            assert len(c.get("/api/m/devices", headers=OP).json()["devices"]) == 1

    def test_validation_and_bound(self, monkeypatch, tmp_path, devices_file):
        from acc.webgui import mobile_push

        monkeypatch.setattr(mobile_push, "MAX_DEVICES_PER_OWNER", 2)
        with _app(monkeypatch, tmp_path) as c:
            bad = c.post("/api/m/devices", json={**PHONE, "platform": "blackberry"}, headers=VIEW)
            empty = c.post("/api/m/devices", json={**PHONE, "push_token": "  "}, headers=VIEW)
            assert bad.status_code == empty.status_code == 422
            for i in range(2):
                c.post("/api/m/devices", json={**PHONE, "push_token": f"t{i}"}, headers=VIEW)
            third = c.post("/api/m/devices", json={**PHONE, "push_token": "t3"}, headers=VIEW)
        assert third.status_code == 409

    def test_needs_authentication(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            assert c.post("/api/m/devices", json=PHONE).status_code == 401


class TestPushOnDecisions:
    def test_one_notice_per_person_per_snapshot(self, monkeypatch, tmp_path, devices_file):
        from acc.webgui import routes_mobile

        calls = []
        monkeypatch.setattr(routes_mobile._notifier, "notify",
                            lambda owner, kind, count=1: calls.append((owner, kind, count)))
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [])
            _seed(c, [_row("p1", OP_OWNER), _row("p2", OP_OWNER), _row("p3", VIEW_OWNER)])
            _seed(c, [_row("p1", OP_OWNER), _row("p2", OP_OWNER), _row("p3", VIEW_OWNER)])
        assert sorted(calls) == [(OP_OWNER, "decision", 2), (VIEW_OWNER, "decision", 1)]


class TestNotifier:
    def _setup(self, monkeypatch, tmp_path, statuses):
        from acc.webgui import mobile_push

        monkeypatch.setenv("ACC_WEBGUI_PUSH_URL", "https://relay.example/push")
        monkeypatch.setenv("ACC_WEBGUI_MOBILE_INSTANCE", "bb3")
        monkeypatch.delenv("ACC_WEBGUI_PUSH_TOKEN", raising=False)
        monkeypatch.setattr(mobile_push, "RETRY_DELAYS_S", (0.0, 0.0))
        sent = []
        replies = list(statuses)

        async def fake_post(url, body, headers):
            sent.append((url, body, headers))
            return replies.pop(0)

        monkeypatch.setattr(mobile_push, "_post", fake_post)
        store = mobile_push.DeviceStore(tmp_path / "d.json")
        store.register("webgui:alice", platform="android", push_token="fcm-1")
        return mobile_push.Notifier(store), store, sent

    def _run(self, notifier, owner="webgui:alice"):
        import asyncio

        async def go():
            notifier.notify(owner, "decision", 2)
            await asyncio.gather(*list(notifier._tasks))

        asyncio.run(go())

    def test_the_notice_carries_no_content(self, monkeypatch, tmp_path):
        notifier, _, sent = self._setup(monkeypatch, tmp_path, [202])
        monkeypatch.setenv("ACC_WEBGUI_PUSH_TOKEN", "gateway-test-value")
        self._run(notifier)
        ((url, body, headers),) = sent
        assert url == "https://relay.example/push"
        assert body == {"platform": "android", "token": "fcm-1", "kind": "decision",
                        "count": 2, "instance": "bb3"}
        assert headers == {"Authorization": "Bearer gateway-test-value"}

    def test_a_gone_token_is_removed(self, monkeypatch, tmp_path):
        notifier, store, sent = self._setup(monkeypatch, tmp_path, [410])
        self._run(notifier)
        assert len(sent) == 1 and store.for_owner("webgui:alice") == []

    def test_retries_then_gives_up_keeping_the_device(self, monkeypatch, tmp_path):
        notifier, store, sent = self._setup(monkeypatch, tmp_path, [503, 500, 502])
        self._run(notifier)
        assert len(sent) == 3 and len(store.for_owner("webgui:alice")) == 1

    def test_a_retry_that_succeeds_stops(self, monkeypatch, tmp_path):
        notifier, _, sent = self._setup(monkeypatch, tmp_path, [503, 200])
        self._run(notifier)
        assert len(sent) == 2

    def test_off_without_a_gateway(self, monkeypatch, tmp_path):
        notifier, _, sent = self._setup(monkeypatch, tmp_path, [200])
        monkeypatch.delenv("ACC_WEBGUI_PUSH_URL")
        self._run(notifier)
        assert sent == []

    def test_nobody_elses_devices_are_notified(self, monkeypatch, tmp_path):
        notifier, _, sent = self._setup(monkeypatch, tmp_path, [200])
        self._run(notifier, owner="webgui:bob")
        assert sent == []

    def test_no_event_loop_drops_rather_than_raises(self, monkeypatch, tmp_path):
        notifier, _, sent = self._setup(monkeypatch, tmp_path, [200])
        notifier.notify("webgui:alice", "decision")  # called outside any loop
        assert sent == [] and not notifier._tasks

    def test_an_unreadable_registry_refuses_rather_than_forgets(self, tmp_path):
        from acc.webgui.mobile_push import DeviceStore

        path = tmp_path / "d.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(RuntimeError):
            DeviceStore(path).register("webgui:a", platform="ios", push_token="t")
        assert path.read_text(encoding="utf-8") == "{not json"


# ---------------------------------------------------------------------------
# Slice 6 -- a paired phone: DPoP-bound tokens and biometric step-up
# ---------------------------------------------------------------------------


class _Phone:
    """A phone as the app will be: a DPoP key and a biometric-gated key, both
    generated here -- nothing in this file is a real credential."""

    def __init__(self, *, step_up: bool = True):
        from cryptography.hazmat.primitives.asymmetric import ec

        self.key = ec.generate_private_key(ec.SECP256R1())
        self.bio = ec.generate_private_key(ec.SECP256R1()) if step_up else None
        self.token = ""
        self.device_id = ""

    @staticmethod
    def jwk(key) -> dict:
        import jwt

        public = jwt.algorithms.ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
        return {k: public[k] for k in ("kty", "crv", "x", "y")}

    def proof(self, method, path, *, token=None, key=None, iat=None):
        import base64
        import hashlib
        import time
        import uuid

        import jwt

        claims = {"htm": method, "htu": f"https://bb3.example{path}",
                  "iat": int(time.time()) if iat is None else iat, "jti": uuid.uuid4().hex}
        if token:
            claims["ath"] = base64.urlsafe_b64encode(
                hashlib.sha256(token.encode()).digest()).rstrip(b"=").decode()
        signer = key or self.key
        return jwt.encode(claims, signer, algorithm="ES256",
                          headers={"typ": "dpop+jwt", "jwk": self.jwk(signer)})

    def pair(self, c, headers=OP, device_id=None):
        if not device_id:
            device_id = c.post("/api/m/devices", json=PHONE, headers=headers).json()["device_id"]
        body = {"device_id": device_id}
        if self.bio is not None:
            body["step_up_jwk"] = self.jwk(self.bio)
        r = c.post("/api/m/token", json=body,
                   headers={**headers, "DPoP": self.proof("POST", "/api/m/token")})
        assert r.status_code == 200, r.text
        self.token, self.device_id = r.json()["access_token"], device_id
        return r.json()

    def headers(self, method, path, **kw):
        return {"Authorization": f"DPoP {self.token}",
                "DPoP": self.proof(method, path, token=self.token, **kw)}

    def get(self, c, path, **kw):
        return c.get(path, headers=self.headers("GET", path, **kw))

    def sign(self, oid, decision="APPROVE", answer=""):
        import time
        import uuid

        import jwt

        return jwt.encode({"oversight_id": oid, "decision": decision, "answer": answer,
                           "iat": int(time.time()), "jti": uuid.uuid4().hex},
                          self.bio, algorithm="ES256", headers={"typ": "acc-step-up+jwt"})


class TestPairing:
    def test_a_paired_phone_is_who_signed_in(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            minted = phone.pair(c)
            assert minted["token_type"] == "DPoP" and minted["expires_in"] == 3600
            me = phone.get(c, "/api/m/instance").json()
            assert (me["user"], me["role"], me["owner"]) == ("token:operator", "operator", OP_OWNER)
            (listed,) = c.get("/api/m/devices", headers=OP).json()["devices"]
            assert listed["paired"] is True and listed["step_up"] is True
            assert "dpop_jkt" not in listed and "step_up_jwk" not in listed

    def test_the_token_is_useless_without_the_key(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            path = "/api/m/instance"
            no_proof = c.get(path, headers={"Authorization": f"DPoP {phone.token}"})
            thief = _Phone()
            other_key = c.get(path, headers=phone.headers("GET", path, key=thief.key))
            as_bearer = c.get(path, headers={"Authorization": f"Bearer {phone.token}"})
            on_the_webgui = c.get("/api/environment",
                                  headers={"Authorization": f"Bearer {phone.token}"})
            for r in (no_proof, other_key, as_bearer, on_the_webgui):
                assert r.status_code == 401
            assert other_key.headers["www-authenticate"].startswith("DPoP")

    def test_a_proof_works_once_for_one_request(self, monkeypatch, tmp_path, devices_file):
        import time

        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            path = "/api/m/instance"
            h = phone.headers("GET", path)
            assert c.get(path, headers=h).status_code == 200
            assert c.get(path, headers=h).status_code == 401  # replayed
            assert c.get(path, headers=phone.headers("GET", "/api/m/sessions")).status_code == 401
            assert c.get(path, headers=phone.headers("POST", path)).status_code == 401
            stale = phone.headers("GET", path, iat=int(time.time()) - 300)
            assert c.get(path, headers=stale).status_code == 401
            other_token = {**phone.headers("GET", path),
                           "DPoP": phone.proof("GET", path, token="not-it")}
            assert c.get(path, headers=other_token).status_code == 401

    def test_removing_or_pairing_again_ends_the_token(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            old_key, old_token = phone.key, phone.token
            phone.key = _Phone().key
            phone.pair(c, device_id=phone.device_id)  # a fresh install, say
            assert phone.get(c, "/api/m/instance").status_code == 200
            phone.key, phone.token = old_key, old_token
            assert phone.get(c, "/api/m/instance").status_code == 401
            lost = _Phone()
            lost.pair(c)
            assert lost.get(c, "/api/m/instance").status_code == 200
            assert c.delete(f"/api/m/devices/{lost.device_id}", headers=OP).status_code == 204
            assert lost.get(c, "/api/m/instance").status_code == 401

    def test_refresh_until_the_sign_in_is_too_old(self, monkeypatch, tmp_path, devices_file):
        import time

        from acc.webgui import mobile_auth

        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            r = c.post("/api/m/token", headers=phone.headers("POST", "/api/m/token"))
            assert r.status_code == 200 and r.json()["device_id"] == phone.device_id
            phone.token = r.json()["access_token"]
            assert phone.get(c, "/api/m/instance").status_code == 200
            jkt = mobile_auth.verify_token(phone.token)["cnf"]["jkt"]
            phone.token = mobile_auth.mint(
                user="token:operator", role="operator", device_id=phone.device_id, jkt=jkt,
                auth_time=int(time.time()) - mobile_auth.SESSION_MAX_S - 1)["access_token"]
            assert phone.get(c, "/api/m/instance").status_code == 200  # still valid ...
            again = c.post("/api/m/token", headers=phone.headers("POST", "/api/m/token"))
            assert again.status_code == 401  # ... but not refreshable

    def test_pairing_is_refused_when_it_should_be(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            theirs = c.post("/api/m/devices", json={**PHONE, "push_token": "t2"},
                            headers=VIEW).json()["device_id"]
            mine = c.post("/api/m/devices", json=PHONE, headers=OP).json()["device_id"]

            def pair(body, with_proof=True):
                h = {**OP, "DPoP": phone.proof("POST", "/api/m/token")} if with_proof else OP
                return c.post("/api/m/token", json=body, headers=h).status_code

            assert pair({"device_id": theirs}) == 404
            assert pair({"device_id": "dev-nope"}) == 404
            assert pair({"device_id": mine}, with_proof=False) == 400
            private = {**phone.jwk(phone.bio), "d": "AAAA"}
            assert pair({"device_id": mine, "step_up_jwk": private}) == 400
            assert pair({"device_id": mine, "step_up_jwk": phone.jwk(phone.key)}) == 400
            assert pair({"device_id": mine, "step_up_jwk": {"kty": "RSA"}}) == 400
            assert c.post("/api/m/token", json={"device_id": mine}).status_code == 401

    def test_a_new_push_token_keeps_the_pairing(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            r = c.post("/api/m/devices", json={**PHONE, "push_token": "rotated"},
                       headers=phone.headers("POST", "/api/m/devices"))
            assert r.status_code == 201 and r.json()["device_id"] == phone.device_id
            assert r.json()["paired"] is True
            assert phone.get(c, "/api/m/instance").status_code == 200
            assert len(c.get("/api/m/devices", headers=OP).json()["devices"]) == 1

    def test_a_viewers_phone_cannot_decide(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c, headers=VIEW)
            _seed(c, [_row("o9", VIEW_OWNER)])
            path = "/api/m/decisions/o9"
            assert c.post(path, json=DECIDE, headers=phone.headers("POST", path)).status_code == 403


class TestStepUp:
    def _decide(self, c, phone, oid, body=DECIDE, signature=None):
        path = f"/api/m/decisions/{oid}"
        h = phone.headers("POST", path)
        if signature:
            h["ACC-Step-Up"] = signature
        return c.post(path, json=body, headers=h)

    def test_a_high_risk_approval_needs_the_biometric_key(self, monkeypatch, tmp_path,
                                                          devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            _seed(c, [_row("o1", OP_OWNER)])
            bare = self._decide(c, phone, "o1")
            assert (bare.status_code, bare.json()["detail"]) == (403, "step_up_required")
            assert self._decide(c, phone, "o1", signature=phone.sign("o2")).status_code == 403
            assert self._decide(c, phone, "o1", signature=_Phone().sign("o1")).status_code == 403
            assert _FakeObserver.last.published == []
            signed = phone.sign("o1")
            assert self._decide(c, phone, "o1", signature=signed).status_code == 200
            (_, payload), = _FakeObserver.last.published
            # One person on two devices is one approver.
            assert payload["approver_id"] == "webgui:token:operator"
            assert payload["approver_device"] == phone.device_id
            assert self._decide(c, phone, "o1", signature=signed).status_code == 403  # replayed

    def test_the_signature_covers_the_answer(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            _seed(c, [_row("o1", OP_OWNER, question={"prompt": "which?"})])
            body = {**DECIDE, "answer": "2"}
            assert self._decide(c, phone, "o1", body, phone.sign("o1", answer="1")).status_code == 403
            assert self._decide(c, phone, "o1", body, phone.sign("o1", answer="2")).status_code == 200

    def test_rejecting_or_low_risk_needs_no_step_up(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            _seed(c, [_row("o1", OP_OWNER), _row("o2", OP_OWNER, risk_level="LOW")])
            assert self._decide(c, phone, "o1", {**DECIDE, "decision": "REJECT"}).status_code == 200
            assert self._decide(c, phone, "o2").status_code == 200

    def test_a_phone_without_a_biometric_key_approves_on_the_webgui(self, monkeypatch, tmp_path,
                                                                    devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone(step_up=False)
            phone.pair(c)
            _seed(c, [_row("o1", OP_OWNER, risk_level="critical")])
            r = self._decide(c, phone, "o1")
            assert r.status_code == 403 and r.json()["detail"].startswith("step_up_unavailable")


# ---------------------------------------------------------------------------
# Slice 7 -- delegated decisions
# ---------------------------------------------------------------------------


def _handed(oid, requester, to, by="webgui:boss"):
    return _row(oid, requester, delegations=[{"by": by, "to": to, "ts_ms": 5}])


class TestDelegatedDecisions:
    def test_rows_handed_to_me_or_my_tier_are_listed(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_handed("d1", VIEW_OWNER, OP_OWNER),
                      _handed("d2", VIEW_OWNER, "webgui:alice"),
                      _handed("d3", VIEW_OWNER, "operator"),
                      _row("d4", OP_OWNER)])
            op = {d["oversight_id"]: d for d in c.get("/api/m/decisions", headers=OP).json()["decisions"]}
            view = {d["oversight_id"]: d for d in
                    c.get("/api/m/decisions", headers=VIEW).json()["decisions"]}
        assert {k: d["relation"] for k, d in op.items()} == {
            "d1": "delegated", "d3": "delegated", "d4": "mine"}
        assert (op["d1"]["delegated_to"], op["d1"]["delegated_by"]) == (OP_OWNER, "webgui:boss")
        assert op["d4"]["delegated_to"] is None
        # The requester still sees what they asked for, and where it went.
        assert {k: d["relation"] for k, d in view.items()} == {
            "d1": "mine", "d2": "mine", "d3": "mine"}
        assert view["d2"]["delegated_to"] == "webgui:alice"

    def test_the_latest_delegation_counts(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            moved_on = _row("d1", VIEW_OWNER, delegations=[
                {"by": "webgui:boss", "to": OP_OWNER, "ts_ms": 1},
                {"by": OP_OWNER, "to": "webgui:alice", "ts_ms": 2}])
            _seed(c, [moved_on])
            assert c.get("/api/m/decisions", headers=OP).json()["decisions"] == []

    def test_i_can_decide_a_row_handed_to_me(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_handed("d1", VIEW_OWNER, OP_OWNER), _handed("d2", VIEW_OWNER, "webgui:alice")])
            assert c.post("/api/m/decisions/d1", json=DECIDE, headers=OP).status_code == 200
            assert c.post("/api/m/decisions/d2", json=DECIDE, headers=OP).status_code == 404
            ((_, payload),) = _FakeObserver.last.published
        assert payload["oversight_id"] == "d1" and payload["decision"] == "APPROVE"

    def test_handing_on_publishes_what_the_cli_publishes(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_row("d1", OP_OWNER)])
            r = c.post("/api/m/decisions/d1", headers=OP, json={
                "collective_id": "sol-01", "decision": "DELEGATE",
                "delegate_to": "webgui:alice", "reason": "you own the build"})
            ((_, payload),) = _FakeObserver.last.published
        assert r.status_code == 200 and r.json()["decision"] == "DELEGATE"
        assert payload["decision"] == "DELEGATE"
        assert payload["delegate_to"] == "webgui:alice"
        assert payload["reason"] == "you own the build"
        assert payload["approver_id"] == "webgui:token:operator"
        assert payload["approver_tier"] == "operator"

    def test_handing_on_is_validated_and_needs_an_operator(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_row("d1", OP_OWNER), _row("d9", VIEW_OWNER)])
            for to in ("", "two words", "x" * 129, "a;b"):
                r = c.post("/api/m/decisions/d1", headers=OP, json={
                    "collective_id": "sol-01", "decision": "DELEGATE", "delegate_to": to})
                assert r.status_code == 422, to
            viewer = c.post("/api/m/decisions/d9", headers=VIEW, json={
                "collective_id": "sol-01", "decision": "DELEGATE", "delegate_to": OP_OWNER})
            assert viewer.status_code == 403
            assert _FakeObserver.last.published == []

    def test_a_paired_phone_hands_on_without_step_up(self, monkeypatch, tmp_path, devices_file):
        with _app(monkeypatch, tmp_path) as c:
            phone = _Phone()
            phone.pair(c)
            _seed(c, [_row("d1", OP_OWNER)])  # HIGH risk
            path = "/api/m/decisions/d1"
            r = c.post(path, headers=phone.headers("POST", path), json={
                "collective_id": "sol-01", "decision": "DELEGATE", "delegate_to": "operator"})
            assert r.status_code == 200
            ((_, payload),) = _FakeObserver.last.published
        assert payload["approver_device"] == phone.device_id

    def test_a_handed_on_row_reaches_the_new_person(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [])
            op_start, view_start = _cursor(c, OP), _cursor(c, VIEW)
            _seed(c, [_row("e1", VIEW_OWNER)])
            _seed(c, [_handed("e1", VIEW_OWNER, OP_OWNER)])
            _seed(c, [_handed("e1", VIEW_OWNER, OP_OWNER)])  # unchanged: nothing new
            _seed(c, [], recent=[{"oversight_id": "e1", "status": "APPROVED"}])
            mine = c.get(f"/api/m/events?after={op_start}", headers=OP).json()["events"]
            theirs = c.get(f"/api/m/events?after={view_start}", headers=VIEW).json()["events"]
        assert [(e["type"], e.get("relation")) for e in mine] == [
            ("decision.raised", "delegated"), ("decision.settled", None)]
        assert mine[0]["delegated_to"] == OP_OWNER
        assert [e["type"] for e in theirs] == [
            "decision.raised", "decision.delegated", "decision.settled"]
        assert (theirs[1]["to"], theirs[1]["by"]) == (OP_OWNER, "webgui:boss")

    def test_handing_on_again_tells_the_last_delegate(self, monkeypatch, tmp_path):
        with _app(monkeypatch, tmp_path) as c:
            _seed(c, [_handed("e1", VIEW_OWNER, OP_OWNER)])
            op_start = _cursor(c, OP)
            _seed(c, [_handed("e1", VIEW_OWNER, "webgui:alice", by=OP_OWNER)])
            mine = c.get(f"/api/m/events?after={op_start}", headers=OP).json()["events"]
        assert [(e["type"], e["to"]) for e in mine] == [("decision.delegated", "webgui:alice")]

    def test_a_row_handed_to_a_tier_pushes_to_phones_at_it(self, monkeypatch, tmp_path,
                                                           devices_file):
        from acc.webgui import routes_mobile

        calls = []
        monkeypatch.setattr(routes_mobile._notifier, "notify",
                            lambda owner, kind, count=1: calls.append((owner, kind, count)))
        with _app(monkeypatch, tmp_path) as c:
            c.post("/api/m/devices", json=PHONE, headers=OP)
            c.post("/api/m/devices", json={**PHONE, "push_token": "t2"}, headers=VIEW)
            _seed(c, [])
            _seed(c, [_handed("t1", "webgui:carol", "operator")])
        assert sorted(calls) == [("webgui:carol", "decision", 1), (OP_OWNER, "decision", 1)]
