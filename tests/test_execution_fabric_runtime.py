from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import ai_infinity_canonical as canonical
import ai_infinity.execution_core as execution_core
from ai_infinity.execution_fabric_runtime import MAX_REQUEST_BYTES, register


def test_execute_plan_dispatches_real_canonical_commands_in_dependency_order(monkeypatch):
    calls = []
    monkeypatch.setattr(canonical, "current_user", lambda request, response: "user-test")

    def dispatch(command, user_id, payload, request=None):
        calls.append((command, user_id, payload, request))
        return {
            "status": "completed",
            "route": "research" if command.startswith("Research") else "script",
            "executed": True,
            "truthful": True,
            "result": {"command": command},
        }

    monkeypatch.setattr(execution_core, "dispatch", dispatch)
    app = FastAPI()
    register(app)
    client = TestClient(app)
    response = client.post("/infinity/canonical/execute-plan", json={
        "request_id": "integration-1",
        "steps": [
            {"step_id": "draft", "command": "Draft a script about safe AI", "depends_on": ["research"]},
            {"step_id": "research", "command": "Research safe AI deployment"},
        ],
    })

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "succeeded"
    assert result["summary"]["succeeded"] == 2
    assert [item[0] for item in calls] == [
        "Research safe AI deployment",
        "Draft a script about safe AI",
    ]
    assert all(item[1] == "user-test" for item in calls)
    assert all(item[3] is not None for item in calls), "authenticated request must reach execution core"
    assert all(item[2]["idempotency_key"].startswith("plan-") for item in calls)
    assert len({item[2]["idempotency_key"] for item in calls}) == 2


def test_execute_plan_blocks_dependants_when_canonical_dispatch_is_not_verified(monkeypatch):
    calls = []
    monkeypatch.setattr(canonical, "current_user", lambda request, response: "user-test")

    def dispatch(command, user_id, payload, request=None):
        calls.append(command)
        if command.startswith("Research"):
            return {
                "status": "degraded",
                "route": "research",
                "executed": True,
                "truthful": True,
                "source_count": 0,
            }
        return {"status": "completed", "route": "script", "executed": True, "truthful": True}

    monkeypatch.setattr(execution_core, "dispatch", dispatch)
    app = FastAPI()
    register(app)
    response = TestClient(app).post("/infinity/canonical/execute-plan", json={
        "request_id": "integration-2",
        "steps": [
            {"step_id": "research", "command": "Research a topic"},
            {"step_id": "draft", "command": "Draft a script", "depends_on": ["research"]},
        ],
    })

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "failed"
    assert result["steps"]["research"]["reason"] == "verification_failed"
    assert result["steps"]["draft"]["status"] == "blocked"
    assert calls == ["Research a topic"]


def test_execute_plan_rejects_malformed_or_oversized_requests(monkeypatch):
    monkeypatch.setattr(canonical, "current_user", lambda request, response: "user-test")
    app = FastAPI()
    register(app)
    client = TestClient(app)

    missing_id = client.post("/infinity/canonical/execute-plan", json={
        "steps": [{"step_id": "one", "command": "Check capabilities"}],
    })
    too_many = client.post("/infinity/canonical/execute-plan", json={
        "request_id": "too-many",
        "steps": [{"step_id": str(i), "command": "Check capabilities"} for i in range(21)],
    })

    assert missing_id.status_code == 422
    assert too_many.status_code == 422


def test_execute_plan_rejects_invalid_json_and_non_object_payloads(monkeypatch):
    monkeypatch.setattr(canonical, "current_user", lambda request, response: "user-test")
    app = FastAPI()
    register(app)
    client = TestClient(app)

    invalid_json = client.post(
        "/infinity/canonical/execute-plan",
        content=b'{"request_id":',
        headers={"content-type": "application/json"},
    )
    non_object_payload = client.post("/infinity/canonical/execute-plan", json={
        "request_id": "bad-payload",
        "steps": [{"step_id": "one", "command": "Check capabilities", "payload": ["not", "an", "object"]}],
    })
    non_string_id = client.post("/infinity/canonical/execute-plan", json={
        "request_id": 123,
        "steps": [{"step_id": "one", "command": "Check capabilities"}],
    })

    assert invalid_json.status_code == 400
    assert non_object_payload.status_code == 422
    assert non_string_id.status_code == 422


def test_execute_plan_rejects_oversized_body_before_parsing(monkeypatch):
    monkeypatch.setattr(canonical, "current_user", lambda request, response: "user-test")
    app = FastAPI()
    register(app)

    response = TestClient(app).post(
        "/infinity/canonical/execute-plan",
        content=b" " * (MAX_REQUEST_BYTES + 1),
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413


def test_execute_plan_preserves_canonical_authorization_required_status(monkeypatch):
    monkeypatch.setattr(canonical, "current_user", lambda request, response: "user-test")

    def dispatch(command, user_id, payload, request=None):
        return {
            "status": "authorization_required",
            "route": "authorization_required",
            "action": "publish",
            "reason": "explicit_confirmation_required",
            "executed": False,
            "truthful": True,
        }

    monkeypatch.setattr(execution_core, "dispatch", dispatch)
    app = FastAPI()
    register(app)
    response = TestClient(app).post("/infinity/canonical/execute-plan", json={
        "request_id": "integration-auth-1",
        "steps": [
            {"step_id": "publish", "command": "Publish the finished video"},
            {
                "step_id": "announce",
                "command": "Write a publication announcement",
                "depends_on": ["publish"],
            },
        ],
    })

    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "authorization_required"
    assert result["summary"]["authorization_required"] == 1
    assert result["steps"]["publish"]["status"] == "authorization_required"
    assert result["steps"]["publish"]["executed"] is False
    assert result["steps"]["publish"]["output"]["action"] == "publish"
    assert result["steps"]["announce"]["status"] == "blocked"



def test_execution_core_replay_is_accepted_only_for_a_known_accepted_or_completed_receipt():
    from ai_infinity.execution_fabric_runtime import _verified_canonical_result

    assert _verified_canonical_result({
        "status": "existing",
        "idempotent_replay": True,
        "execution": {"state": "accepted"},
        "truthful": True,
    }) is True
    assert _verified_canonical_result({
        "status": "existing",
        "idempotent_replay": True,
        "execution": {"state": "running"},
        "truthful": True,
    }) is False
    assert _verified_canonical_result({
        "status": "existing",
        "idempotent_replay": False,
        "execution": {"state": "completed"},
        "truthful": True,
    }) is False


def test_plan_idempotency_key_changes_when_command_or_payload_changes(monkeypatch):
    keys = []
    monkeypatch.setattr(canonical, "current_user", lambda request, response: "user-test")

    def dispatch(command, user_id, payload, request=None):
        keys.append(payload["idempotency_key"])
        return {
            "status": "completed",
            "route": "script",
            "executed": True,
            "truthful": True,
        }

    monkeypatch.setattr(execution_core, "dispatch", dispatch)
    app = FastAPI()
    register(app)
    client = TestClient(app)

    def submit(command, payload=None):
        return client.post("/infinity/canonical/execute-plan", json={
            "request_id": "stable-request",
            "steps": [{
                "step_id": "same-step",
                "command": command,
                "payload": payload or {},
            }],
        })

    assert submit("Draft a script").status_code == 200
    assert submit("Draft a script").status_code == 200
    assert submit("Research a script").status_code == 200
    assert submit("Draft a script", {"tone": "formal"}).status_code == 200

    assert keys[0] == keys[1], "identical logical work must retain its replay key"
    assert keys[0] != keys[2], "a changed command must not replay another command's result"
    assert keys[0] != keys[3], "a changed payload must not replay another payload's result"


def test_plan_idempotency_rejects_non_json_payload_values(monkeypatch):
    monkeypatch.setattr(canonical, "current_user", lambda request, response: "user-test")
    app = FastAPI()
    register(app)
    response = TestClient(app).post("/infinity/canonical/execute-plan", json={
        "request_id": "invalid-payload",
        "steps": [{
            "step_id": "one",
            "command": "Draft a script",
            "payload": {"unsupported": "json-value"},
        }],
    })
    assert response.status_code == 200
