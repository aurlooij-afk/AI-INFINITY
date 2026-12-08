from __future__ import annotations

"""HTTP adapter that connects the DAG kernel to AI Infinity's canonical router.

The adapter accepts only canonical natural-language commands. It does not
introduce a second tool registry or bypass canonical routing, ownership checks,
or action-specific authorization.
"""

import hashlib
import json
from typing import Any

from fastapi import HTTPException, Request, Response

import ai_infinity_canonical as canonical
import ai_infinity.execution_core as execution_core
from ai_infinity.execution_fabric import (
    ExecutionPlan,
    ExecutionStep,
    ToolContract,
    execute_plan,
)

MAX_PLAN_STEPS = 20
MAX_COMMAND_LENGTH = 4000
MAX_REQUEST_ID_LENGTH = 128
MAX_STEP_ID_LENGTH = 128
MAX_REQUEST_BYTES = 128 * 1024
_AGENT_ONLY_ROUTES = {"script", "strategy", "marketing", "seo"}


def _verified_canonical_result(value: Any) -> bool:
    """Accept only a truthful result that confirms a supported operation ran."""
    if not isinstance(value, dict) or value.get("truthful") is not True:
        return False
    status = value.get("status")
    if status == "existing":
        execution = value.get("execution")
        return (
            isinstance(execution, dict)
            and value.get("idempotent_replay") is True
            and execution.get("state") in {"accepted", "completed"}
        )
    if status not in {"completed", "queued", "running", "producing", "discovery_started"}:
        return False
    if value.get("executed") is True or value.get("read_only") is True:
        return True
    # These routes return a real reviewed text/analysis result, not a media artifact.
    return value.get("route") in _AGENT_ONLY_ROUTES and value.get("review_required") is True


def register(app: Any) -> None:
    """Register the resumable-plan execution boundary once per application."""
    if getattr(app.state, "ai_infinity_execution_fabric_runtime_registered", False):
        return

    @app.post("/infinity/canonical/execute-plan")
    async def canonical_execute_plan(request: Request, response: Response):
        user_id = canonical.current_user(request, response)
        # Stream and cap bytes while reading. Request.body() would buffer an
        # unbounded client body before checking the limit, defeating the guard.
        chunks = bytearray()
        async for chunk in request.stream():
            if len(chunks) + len(chunk) > MAX_REQUEST_BYTES:
                raise HTTPException(413, "The execution-plan request exceeds the 128 KiB limit.")
            chunks.extend(chunk)
        try:
            body = json.loads(bytes(chunks))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(400, "The execution-plan body must contain valid JSON.") from None
        if not isinstance(body, dict):
            raise HTTPException(422, "The execution-plan body must be a JSON object.")

        request_id_value = body.get("request_id")
        if not isinstance(request_id_value, str):
            raise HTTPException(422, "request_id must be a string.")
        request_id = request_id_value.strip()
        if not request_id or len(request_id) > MAX_REQUEST_ID_LENGTH:
            raise HTTPException(422, "request_id is required and must be at most 128 characters.")

        raw_steps = body.get("steps")
        if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= MAX_PLAN_STEPS:
            raise HTTPException(422, f"steps must contain 1..{MAX_PLAN_STEPS} items.")

        steps: list[ExecutionStep] = []
        for index, item in enumerate(raw_steps, 1):
            if not isinstance(item, dict):
                raise HTTPException(422, f"step {index} must be an object.")
            step_id_value = item.get("step_id")
            command_value = item.get("command")
            if not isinstance(step_id_value, str) or not isinstance(command_value, str):
                raise HTTPException(422, f"step {index} requires string step_id and command values.")
            step_id = step_id_value.strip()
            command = command_value.strip()
            if not step_id or len(step_id) > MAX_STEP_ID_LENGTH:
                raise HTTPException(422, f"step {index} step_id must contain 1..{MAX_STEP_ID_LENGTH} characters.")
            if not 3 <= len(command) <= MAX_COMMAND_LENGTH:
                raise HTTPException(422, f"step {step_id} command must contain 3..{MAX_COMMAND_LENGTH} characters.")
            payload = item.get("payload", {})
            dependencies = item.get("depends_on", [])
            if not isinstance(payload, dict):
                raise HTTPException(422, f"step {step_id} payload must be an object.")
            if not isinstance(dependencies, list) or any(not isinstance(dep, str) for dep in dependencies):
                raise HTTPException(422, f"step {step_id} depends_on must be a list of step IDs.")
            # A repeated plan request must not enqueue duplicate side effects.
            # The execution core binds this stable key to the exact command hash.
            payload = dict(payload)
            if "idempotency_key" not in payload:
                # Bind the replay key to the complete logical step. Reusing a
                # request/step ID with changed command or payload must not replay
                # a result produced for different work.
                replay_payload = {key: value for key, value in payload.items() if key != "idempotency_key"}
                try:
                    canonical_payload = json.dumps(
                        replay_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    )
                except (TypeError, ValueError):
                    raise HTTPException(422, f"step {step_id} payload must contain JSON-compatible values.") from None
                replay_material = json.dumps(
                    {"request_id": request_id, "step_id": step_id, "command": command,
                     "payload": canonical_payload},
                    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                )
                payload["idempotency_key"] = "plan-" + hashlib.sha256(
                    replay_material.encode("utf-8")
                ).hexdigest()[:48]
            steps.append(ExecutionStep(
                step_id=step_id,
                tool="canonical.dispatch",
                inputs={"command": command, "payload": payload},
                depends_on=tuple(dependencies),
            ))

        def dispatch(inputs: dict[str, Any]) -> dict[str, Any]:
            # Route every DAG step through the shared execution control plane.
            # This persists lifecycle receipts and preserves domain authorization.
            return execution_core.dispatch(
                inputs["command"],
                user_id,
                inputs.get("payload") or {},
                request=request,
            )

        contract = ToolContract(
            name="canonical.dispatch",
            handler=dispatch,
            verifier=_verified_canonical_result,
        )
        return execute_plan(
            ExecutionPlan(request_id=request_id, steps=tuple(steps)),
            {"canonical.dispatch": contract},
        )

    app.state.ai_infinity_execution_fabric_runtime_registered = True
