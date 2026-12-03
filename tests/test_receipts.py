"""Fault / replay acceptance against the real local API. Synthetic data only."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from harbor.api import create_app


DATE = datetime(2026, 10, 26, 12, tzinfo=UTC)
SITE = "dental-site"
SEARCH = dict(
    location_id=SITE,
    service_id="dental-exam",
    start=(DATE + timedelta(days=2)).isoformat(),
    end=(DATE + timedelta(days=3)).isoformat(),
)


def login(client, contact="2025550100", site=SITE):
    reply = client.post(
        "/verify", json=dict(contact=contact, dob="1990-01-01", location_id=site, conversation_id="login-synthetic")
    )
    assert reply.status_code == 200 and reply.json()["verified"]
    return {"Authorization": "Bearer " + reply.json()["token"]}


def setup_hold(client, headers):
    availability = client.get("/availability", headers=headers, params=SEARCH)
    assert availability.status_code == 200
    held = client.post(
        "/holds",
        headers=headers,
        json=dict(
            location_id=SITE,
            slot_id=availability.json()[0]["id"],
        ),
    )
    assert held.status_code == 200
    return held.json()["id"]


def setup_booking(client, headers):
    held = setup_hold(client, headers)
    booked = client.post("/book", headers=headers, json=dict(location_id=SITE, hold_id=held))
    assert booked.status_code == 200
    return booked.json()["id"]


def cancel_body(appointment, conversation="confirm-cancel-synthetic"):
    return dict(
        text="Please cancel my appointment.",
        location_id=SITE,
        conversation_id=conversation,
        appointment_id=appointment,
        user_confirmed=True,
    )


def test_confirmed_write_survives_lost_response_and_process_reopen(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    params = dict(
        db_path=tmp_path / "app.sqlite",
        identity_path=tmp_path / "identity.sqlite",
        key=Fernet.generate_key(),
        clock=lambda: DATE,
    )
    original = create_app(**params)

    @original.middleware("http")
    async def lose_after_commit(request, next_handler):
        ack = await next_handler(request)
        if request.url.path == "/agent":
            assert original.state.db.list("appointments")[0]["status"] == "cancelled"
            assert len(original.state.db.list("agent_write_receipts")) == 1
            return JSONResponse({"detail": "Synthetic reply lost after commit"}, status_code=503)
        return ack

    # Reproduce the historical post-write planner failure simultaneously.
    calls = []
    baseline = original.state.model_client.call

    async def refuse_final_planner(purpose, context, *args):
        calls.append(tuple(context.get("allowed_actions", ())))
        if context.get("allowed_actions") == ["finish", "handoff"]:
            raise TimeoutError("Simulated final planner deadline")
        return await baseline(purpose, context, *args)

    monkeypatch.setattr(original.state.model_client, "call", refuse_final_planner)
    with TestClient(original) as client:
        h = login(client)
        aid = setup_booking(client, h)
        payload = cancel_body(aid)
        response = client.post("/agent", json=payload, headers=h)
        assert response.status_code == 503
    assert calls == [(), ("cancel", "handoff")]
    encrypted = original.state.db.list("agent_write_receipts")[0]["result_encrypted"]
    expected = original.state.privacy.decrypt(encrypted)
    assert "cancelled" not in encrypted
    assert expected["status"] == "completed" and expected["results"][0]["result"]["status"] == "cancelled"
    original.state.db.close()
    original.state.identity.close()

    reopen = create_app(**params)

    async def forbidden_model(*args):
        raise AssertionError("Replay must not call a model")

    def forbidden_cancel(*args):
        raise AssertionError("Replay must not cancel again")

    monkeypatch.setattr(reopen.state.model_client, "call", forbidden_model)
    monkeypatch.setattr(reopen.state.engine, "cancel", forbidden_cancel)
    with TestClient(reopen) as client:
        retry = client.post("/agent", json=payload, headers=h)
        assert retry.status_code == 200 and retry.json() == expected
        assert "current status" in retry.json()["message"]
        assert client.post("/agent", json=payload, headers={}).status_code == 401

    assert [r["status"] for r in reopen.state.db.list("appointments")] == ["cancelled"]
    audits = reopen.state.db.list("audit")
    assert sum(x["action"] == "agent_write_committed" for x in audits) == 1
    assert sum(x["action"] == "cancel" for x in audits) == 1
    assert len(reopen.state.db.list("agent_write_receipts")) == 1
    assert reopen.state.db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_receipt_and_state_are_atomic_on_write_failure(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    app = create_app(db_path=":memory:", clock=lambda: DATE)
    with TestClient(app) as client:
        h = login(client)
        aid = setup_booking(client, h)
        old = app.state.db.put

        def fault(collection, ident, data):
            if collection == "agent_write_receipts":
                raise RuntimeError("fault after cancel, before receipt")
            return old(collection, ident, data)

        monkeypatch.setattr(app.state.db, "put", fault)
        payload = cancel_body(aid)
        failed = client.post("/agent", json=payload, headers=h)
        assert failed.status_code == 200 and failed.json()["status"] == "handoff"
        assert app.state.db.get("appointments", aid)["status"] == "booked"
        assert not app.state.db.list("agent_write_receipts")
        assert not any(x["action"] == "cancel" for x in app.state.db.list("audit"))
        monkeypatch.setattr(app.state.db, "put", old)
        good = client.post("/agent", json=payload, headers=h)
        assert good.json()["status"] == "completed"
        assert app.state.db.get("appointments", aid)["status"] == "cancelled"
        assert len(app.state.db.list("agent_write_receipts")) == 1


def test_concurrent_same_request_returns_one_receipt(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    app = create_app(db_path=":memory:", clock=lambda: DATE)
    with TestClient(app) as client:
        h = login(client)
        aid = setup_booking(client, h)
        payload = cancel_body(aid)
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: client.post("/agent", json=payload, headers=h), range(4)))
        assert all(x.status_code == 200 and x.json()["status"] == "completed" for x in replies)
        assert all(x.json() == replies[0].json() for x in replies)
    assert len(app.state.db.list("agent_write_receipts")) == 1
    assert sum(x["action"] == "cancel" for x in app.state.db.list("audit")) == 1


def test_direct_booking_rolls_back_reminder_fault(monkeypatch):
    app = create_app(db_path=":memory:", clock=lambda: DATE)
    with TestClient(app, raise_server_exceptions=False) as client:
        h = login(client)
        hold = setup_hold(client, h)
        before = app.state.db.get("holds", hold)
        old = app.state.workflows.schedule

        def fault(ap):
            old(ap)
            raise RuntimeError("after reminder insert")

        monkeypatch.setattr(app.state.workflows, "schedule", fault)
        payload = dict(location_id=SITE, hold_id=hold)
        assert client.post("/book", json=payload, headers=h).status_code == 500
        assert not app.state.db.list("appointments") and not app.state.db.list("jobs")
        assert app.state.db.get("holds", hold) == before
        monkeypatch.setattr(app.state.workflows, "schedule", old)
        assert client.post("/book", json=payload, headers=h).status_code == 200
        assert client.post("/book", json=payload, headers=h).status_code == 400
        assert len(app.state.db.list("appointments")) == 1


def test_emergency_reply_not_lost_to_bad_parameter_or_queue_error(monkeypatch):
    app = create_app(db_path=":memory:", clock=lambda: DATE)
    with TestClient(app) as client:
        bad = dict(text="I am gasping for air.", location_id=SITE, conversation_id="queue", start="bad-date")
        reply = client.post("/agent", json=bad)
        assert reply.status_code == 200 and reply.json()["safety_kind"] == "emergency"
        assert reply.json()["queue_recorded"] is True

        def queue_fault(*args, **kwargs):
            raise RuntimeError("Simulated queue outage")

        monkeypatch.setattr(app.state.workflows, "escalate", queue_fault)
        reply = client.post("/agent", json=bad)
        assert reply.status_code == 200 and reply.json()["safety_kind"] == "emergency"
        assert not reply.json()["queue_recorded"] and "911" in reply.json()["message"]
        assert not app.state.model_client.usage


def test_agent_one_letter_reply_does_not_authorize_a_write(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    app = create_app(db_path=":memory:", clock=lambda: DATE)
    with TestClient(app) as client:
        h = login(client)
        aid = setup_booking(client, h)
        for letter in ("x", "c", "r"):
            result = client.post("/agent", json={**cancel_body(aid, letter), "text": letter}, headers=h)
            assert result.status_code == 200 and result.json()["status"] != "completed"
        assert app.state.db.get("appointments", aid)["status"] == "booked"
        assert not app.state.db.list("agent_write_receipts")


def test_appointment_routes_recheck_location_independently_of_patient_id(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    app = create_app(db_path=":memory:", clock=lambda: DATE)
    with TestClient(app) as client:
        h = login(client)
        aid = setup_booking(client, h)
        hold = setup_hold(client, h)
        db = app.state.db
        row = db.get("appointments", aid)
        row["location_id"] = "lab-site"
        db.put("appointments", aid, row)
        token = app.state.workflows.intake_link(row, ["concern"])
        for method, path in [
            ("GET", f"/appointments/{aid}"),
            ("POST", f"/appointments/{aid}/cancel"),
            ("POST", f"/appointments/{aid}/intake-link"),
        ]:
            assert client.request(method, path, params={"location_id": SITE}, headers=h).status_code == 404
        assert (
            client.post(
                f"/appointments/{aid}/reschedule", json={"hold_id": hold, "location_id": SITE}, headers=h
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/intake", json={"token": token, "answers": {"concern": "synthetic"}, "location_id": SITE}, headers=h
            ).status_code
            == 400
        )
        for command in ("confirm", "cancel"):
            response = client.post("/agent", json={**cancel_body(aid, command), "text": command}, headers=h)
            assert response.status_code in (200, 404)
            if response.status_code == 200:
                assert response.json()["status"] != "completed"
        assert db.get("appointments", aid)["status"] == "booked"
        assert not db.list("agent_write_receipts")
        assert not db.list("intakes")
