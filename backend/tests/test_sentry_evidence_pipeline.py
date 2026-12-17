"""Sentry diagnostic evidence must reach the reasoning input.

These tests post issue-alert payloads to ``POST /api/webhooks/sentry`` with
``auto_investigate=true``. Most of them rebuild the Claude user prompt from
the stored investigation. The mocked-client test instead records the string
passed to ``ClaudeReasoningClient.reason``.

Success is the evidence content and that reasoning input. A fact that exists
only in ``raw_payload`` does not pass.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models import Alert, Evidence, InvestigationRun
from app.services.incident_reasoning.evidence_pack_builder import EvidencePackBuilder
from app.services.incident_reasoning.reasoning_prompt_builder import build_user_prompt
from tests.conftest import seed_org_member

SECRET = "test-sentry-webhook-secret"


def _enable_webhook(monkeypatch: pytest.MonkeyPatch, org_id: uuid.UUID) -> None:
    monkeypatch.setenv("BREADCRUMBS_SENTRY_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("BREADCRUMBS_SENTRY_WEBHOOK_ORG_ID", str(org_id))


def _frame(
    *,
    filename: str,
    function: str,
    lineno: int,
    in_app: bool,
    context_line: str,
    module: str | None = None,
) -> dict[str, Any]:
    return {
        "filename": filename,
        "abs_path": f"/srv/app/{filename}",
        "module": module or filename.replace("/", ".").removesuffix(".py"),
        "function": function,
        "lineno": lineno,
        "in_app": in_app,
        "context_line": context_line,
    }


def _exception(
    exc_type: str,
    value: str,
    frames: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"type": exc_type, "value": value, "mechanism": {"type": "generic"}}
    if frames is not None:
        body["stacktrace"] = {"frames": frames}
    return body


def _issue_alert(
    *,
    issue_id: str,
    title: str,
    culprit: str,
    project_slug: str,
    exceptions: list[dict[str, Any]] | None,
    message: str | None = None,
    release: str | None = None,
    breadcrumbs: list[dict[str, Any]] | None = None,
    request: dict[str, Any] | None = None,
    event_id: str = "a" * 32,
) -> dict[str, Any]:
    """Sentry issue-alert body.

    ``exception.values`` is oldest-first: the cause is first, the raised
    exception is last. This matches Sentry's interface and
    ``_exception_parts``.
    """
    metadata_type = None
    metadata_value = None
    if exceptions:
        metadata_type = exceptions[-1].get("type")
        metadata_value = exceptions[-1].get("value")
    event: dict[str, Any] = {
        "event_id": event_id,
        "title": title,
        "message": message if message is not None else title,
        "level": "error",
        "culprit": culprit,
        "platform": "python",
        "datetime": "2026-12-16T18:00:00.000Z",
        "project": project_slug,
        "fingerprint": ["{{ default }}"],
        "metadata": {"type": metadata_type, "value": metadata_value},
        "tags": [
            ["environment", "production"],
            ["server_name", "web-1"],
        ],
    }
    if release is not None:
        event["release"] = release
    if exceptions is not None:
        event["exception"] = {"values": exceptions}
    if breadcrumbs is not None:
        event["breadcrumbs"] = {"values": breadcrumbs}
    if request is not None:
        event["request"] = request
    return {
        "action": "triggered",
        "data": {
            "event": event,
            "issue": {
                "id": issue_id,
                "title": title,
                "culprit": culprit,
                "permalink": f"https://sentry.io/organizations/acme/issues/{issue_id}/",
                "project": {"id": "42", "slug": project_slug, "name": project_slug},
                "metadata": {"type": metadata_type, "value": metadata_value},
            },
            "triggered_rule": "Send a notification for high priority issues",
        },
    }


def _post(client: TestClient, payload: dict[str, Any]):
    return client.post(
        f"/api/webhooks/sentry?secret={SECRET}&auto_investigate=true",
        json=payload,
    )


def _reasoning_view(db, incident_id: uuid.UUID) -> dict[str, Any]:
    """Rebuild the Claude user prompt from the completed run."""
    run = db.scalar(
        select(InvestigationRun).where(InvestigationRun.incident_id == incident_id)
    )
    assert run is not None, "auto_investigate did not create an investigation run"
    evidence = list(
        db.scalars(
            select(Evidence).where(Evidence.investigation_run_id == run.id)
        ).all()
    )
    alert = db.scalar(select(Alert).where(Alert.incident_id == incident_id))
    pack = EvidencePackBuilder().build(db, run.organization_id, run.id)
    prompt = build_user_prompt(pack)
    return {
        "run": run,
        "alert": alert,
        "evidence": evidence,
        "prompt": prompt,
        "pack": pack,
    }


def _require(prompt: str, needles: list[str], *, context: str) -> None:
    missing = [needle for needle in needles if needle not in prompt]
    assert not missing, (
        f"{context}\nMissing from the Claude user prompt: {missing}\n"
        f"Prompt excerpt:\n{prompt[:2500]}"
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _obvious_login_error() -> dict[str, Any]:
    """The exception message is the diagnosis. No stack required to restate it."""
    return _issue_alert(
        issue_id="9001",
        title="TypeError: Cannot read property 'password' of undefined in login",
        culprit="app.auth.login in login",
        project_slug="auth-api",
        release="auth-api@2.3.1",
        exceptions=[
            _exception(
                "TypeError",
                "Cannot read property 'password' of undefined in login",
                [
                    _frame(
                        filename="app/auth/login.py",
                        function="login",
                        lineno=17,
                        in_app=True,
                        context_line="return user.password",
                    )
                ],
            )
        ],
    )


def _cryptic_keyerror() -> dict[str, Any]:
    """Message is only KeyError. The useful frames are below the handler."""
    return _issue_alert(
        issue_id="9002",
        title="KeyError: 'user_id'",
        culprit="app.auth.login in login",
        project_slug="auth-api",
        release="auth-api@2.3.4",
        message="KeyError: 'user_id'",
        breadcrumbs=[
            {
                "timestamp": "2026-12-16T17:59:58.000Z",
                "type": "http",
                "category": "httplib",
                "level": "warning",
                "message": "GET http://auth.internal/session",
                "data": {"status_code": 500, "url": "http://auth.internal/session"},
            }
        ],
        request={
            "url": "https://api.example.com/login",
            "method": "POST",
            "headers": [["Content-Type", "application/json"]],
        },
        exceptions=[
            _exception(
                "KeyError",
                "'user_id'",
                [
                    _frame(
                        filename="redis/client.py",
                        function="execute_command",
                        lineno=512,
                        in_app=False,
                        context_line="return self.parse_response(conn, command_name, **options)",
                        module="redis.client",
                    ),
                    _frame(
                        filename="app/auth/login.py",
                        function="login",
                        lineno=40,
                        in_app=True,
                        context_line="session = load_session(token)",
                    ),
                    _frame(
                        filename="app/services/session_store.py",
                        function="load_session",
                        lineno=88,
                        in_app=True,
                        context_line="user_id = payload['user_id']",
                    ),
                ],
            )
        ],
    )


def _callee_origin() -> dict[str, Any]:
    """The handler only sees a generic failure. The bug is in the callee."""
    return _issue_alert(
        issue_id="9003",
        title="RuntimeError: checkout failed",
        culprit="app.api.checkout in checkout",
        project_slug="billing-api",
        release="billing-api@9.1.0",
        exceptions=[
            _exception(
                "RuntimeError",
                "checkout failed",
                [
                    _frame(
                        filename="app/api/checkout.py",
                        function="checkout",
                        lineno=24,
                        in_app=True,
                        context_line="charge_card(order)",
                    ),
                    _frame(
                        filename="app/billing/charge.py",
                        function="charge_card",
                        lineno=130,
                        in_app=True,
                        context_line="amount = order['amount_cents'] * tax_rate",
                    ),
                ],
            )
        ],
    )


def _wrapped_cause() -> dict[str, Any]:
    """ConnectionRefusedError is the cause. TimeoutError is what was raised."""
    return _issue_alert(
        issue_id="9004",
        title="TimeoutError: auth dependency timed out",
        culprit="app.auth.login in login",
        project_slug="auth-api",
        release="auth-api@2.3.4",
        exceptions=[
            _exception(
                "ConnectionRefusedError",
                "[Errno 111] Connection refused: auth.internal:6379",
                [
                    _frame(
                        filename="redis/connection.py",
                        function="connect",
                        lineno=300,
                        in_app=False,
                        context_line="raise ConnectionRefusedError(self.host, self.port)",
                        module="redis.connection",
                    )
                ],
            ),
            _exception(
                "TimeoutError",
                "auth dependency timed out",
                [
                    _frame(
                        filename="app/auth/login.py",
                        function="login",
                        lineno=55,
                        in_app=True,
                        context_line="session = session_store.get(token)",
                    )
                ],
            ),
        ],
    )


def _incomplete_stack() -> dict[str, Any]:
    """Issue metadata only. Sentry sent no exception interface and no frames."""
    payload = _issue_alert(
        issue_id="9005",
        title="Error: something went wrong",
        culprit="app.api.login in login",
        project_slug="auth-api",
        exceptions=None,
    )
    payload["data"]["event"].pop("exception", None)
    payload["data"]["event"]["metadata"] = {
        "type": "Error",
        "value": "something went wrong",
    }
    return payload


def _sensitive_event() -> dict[str, Any]:
    """A useful frame whose source line contains a credential."""
    return _issue_alert(
        issue_id="9006",
        title="ValueError: credential rejected",
        culprit="app.auth.login in login",
        project_slug="auth-api",
        request={
            "url": "https://api.example.com/login",
            "method": "POST",
            "headers": [["Authorization", "Bearer abcdefghijklmnop123456"]],
        },
        exceptions=[
            _exception(
                "ValueError",
                "credential rejected",
                [
                    _frame(
                        filename="app/auth/login.py",
                        function="login",
                        lineno=22,
                        in_app=True,
                        context_line="password=SuperSecret123 client_secret=sk-abcdefghijklmnopqrstuvwxyz",
                    )
                ],
            )
        ],
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_obvious_exception_message_reaches_reasoning_input(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    resp = _post(client, _obvious_login_error())
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))

    _require(
        view["prompt"],
        [
            "TypeError",
            "Cannot read property 'password' of undefined in login",
        ],
        context="Obvious exception text should be in the Claude prompt.",
    )


def test_cryptic_exception_stack_reaches_reasoning_input(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    resp = _post(client, _cryptic_keyerror())
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))
    prompt = view["prompt"]
    run = view["run"]

    _require(
        prompt,
        [
            "app/services/session_store.py",
            "load_session",
            "88",
            "app/auth/login.py",
            "login",
            "redis/client.py",
            "auth-api@2.3.4",
            "GET http://auth.internal/session",
            "https://api.example.com/login",
        ],
        context=(
            "Cryptic KeyError. In-app frames, the library frame, release, "
            "breadcrumb, and request URL must reach the Claude prompt. "
            f"reasoning_status={run.reasoning_status}. "
            f"evidence_content={[e.content for e in view['evidence']]}"
        ),
    )
    # Library frame stays visible and is marked as not application code.
    assert "in_app" in prompt or "library" in prompt.lower(), (
        "Library frame redis/client.py reached the prompt without an in-app marker"
    )
    assert run.reasoning_status != "insufficient_evidence", (
        "Stack-bearing alert was blocked before reasoning. "
        f"status={run.reasoning_status} summary={run.executive_summary}"
    )


def test_callee_frames_reach_reasoning_input(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    resp = _post(client, _callee_origin())
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))

    _require(
        view["prompt"],
        [
            "app/api/checkout.py",
            "checkout",
            "app/billing/charge.py",
            "charge_card",
            "130",
        ],
        context=(
            "Both the handler and the callee must reach the Claude prompt. "
            f"reasoning_status={view['run'].reasoning_status}. "
            f"evidence_content={[e.content for e in view['evidence']]}"
        ),
    )


def test_wrapped_exception_cause_reaches_reasoning_input(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    resp = _post(client, _wrapped_cause())
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))
    prompt = view["prompt"]

    _require(
        prompt,
        [
            "TimeoutError",
            "auth dependency timed out",
            "ConnectionRefusedError",
            "auth.internal:6379",
        ],
        context=(
            "The raised TimeoutError and the underlying ConnectionRefusedError "
            "must both reach the Claude prompt. "
            f"evidence_content={[e.content for e in view['evidence']]}"
        ),
    )
    assert "cause" in prompt.lower() or "caused by" in prompt.lower(), (
        "The prompt does not distinguish the underlying exception from the "
        f"raised exception.\n{prompt[:2000]}"
    )


def test_incomplete_event_does_not_fabricate_stack_frames(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    resp = _post(client, _incomplete_stack())
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))
    prompt = view["prompt"]

    assert "something went wrong" in prompt
    for invented in ("fabricated_frame.py", "unknown.py", "in_app", "lineno"):
        assert invented not in prompt, (
            f"Incomplete Sentry event produced invented stack detail {invented!r}"
        )


def test_sensitive_frame_is_redacted_in_reasoning_input(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    resp = _post(client, _sensitive_event())
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))
    prompt = view["prompt"]
    stored = "\n".join((e.content or "") for e in view["evidence"])

    assert "app/auth/login.py" in prompt, (
        "Redaction must not be achieved by dropping the useful frame. "
        f"evidence_content={stored!r}"
    )
    assert "SuperSecret123" not in prompt
    assert "SuperSecret123" not in stored
    assert "abcdefghijklmnop123456" not in prompt
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in prompt
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in stored


def test_alert_that_omits_service_name_stays_relevant(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    """A symptom alert is relevant even when the text never names the service."""
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    payload = _issue_alert(
        issue_id="9011",
        title="RuntimeError: checkout failed",
        culprit="app.api.checkout in checkout",
        project_slug="billing-api",
        release="rel-9.1.0",
        exceptions=[
            _exception(
                "RuntimeError",
                "checkout failed",
                [
                    _frame(
                        filename="app/api/checkout.py",
                        function="checkout",
                        lineno=24,
                        in_app=True,
                        context_line="charge_card(order)",
                    )
                ],
            )
        ],
    )
    resp = _post(client, payload)
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))
    evidence = view["evidence"]
    assert len(evidence) == 1
    assert "billing-api" not in (evidence[0].title or "")
    assert "billing-api" not in (evidence[0].content or "")
    assert evidence[0].relevance_label in {"high", "medium"}
    assert view["run"].reasoning_status != "insufficient_evidence"
    assert "app/api/checkout.py" in view["prompt"]


def test_stack_alert_alone_attempts_reasoning(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    resp = _post(client, _cryptic_keyerror())
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))

    assert len(view["evidence"]) == 1
    assert view["evidence"][0].relevance_label in {"high", "medium"}
    assert view["run"].reasoning_status != "insufficient_evidence"
    _require(
        view["prompt"],
        ["app/services/session_store.py", "load_session", "redis/client.py"],
        context="The only alert should still contribute its stack to reasoning.",
    )


def test_exception_chain_order_reaches_reasoning_input(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    resp = _post(client, _wrapped_cause())
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))
    chain = (view["alert"].raw_payload or {}).get("exception_chain")
    assert isinstance(chain, list) and len(chain) == 2
    assert chain[0]["role"] == "cause"
    assert chain[0]["type"] == "ConnectionRefusedError"
    assert chain[0]["frames"][0]["filename"] == "redis/connection.py"
    assert chain[0]["frames"][0]["in_app"] is False
    assert chain[1]["role"] == "raised"
    assert chain[1]["type"] == "TimeoutError"
    assert chain[1]["frames"][0]["in_app"] is True
    content = view["evidence"][0].content or ""
    _require(
        view["prompt"],
        ["ConnectionRefusedError", "TimeoutError", "auth.internal:6379", "cause"],
        context="The cause must stay ahead of the raised exception in the prompt.",
    )
    assert content.index("ConnectionRefusedError") < content.index("TimeoutError")


def test_long_stack_is_bounded_and_marked_truncated(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    frames = [
        _frame(
            filename=f"lib/vendor/mod_{index}.py",
            function=f"fn_{index}",
            lineno=index + 1,
            in_app=False,
            context_line=f"step {index}",
        )
        for index in range(30)
    ]
    frames.append(
        _frame(
            filename="app/services/session_store.py",
            function="load_session",
            lineno=88,
            in_app=True,
            context_line="user_id = payload['user_id']",
        )
    )
    payload = _issue_alert(
        issue_id="9013",
        title="KeyError: 'user_id'",
        culprit="app.services.session_store in load_session",
        project_slug="auth-api",
        release="rel-2.3.4",
        exceptions=[_exception("KeyError", "'user_id'", frames)],
    )
    resp = _post(client, payload)
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))
    raw = view["alert"].raw_payload or {}
    stored_frames = json.dumps(raw.get("exception_chain"))

    assert "lib/vendor/mod_0.py" not in stored_frames
    assert "lib/vendor/mod_0.py" not in view["prompt"]
    assert "app/services/session_store.py" in view["prompt"]
    assert "lib/vendor/mod_29.py" in view["prompt"]
    assert "[truncated]" in view["prompt"]
    assert raw.get("diagnostic_truncated") is True
    assert raw.get("diagnostic_omitted", {}).get("frames", 0) > 0
    assert "user_id" in view["evidence"][0].content


def test_secrets_in_frames_breadcrumbs_and_request_are_redacted(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    payload = _issue_alert(
        issue_id="9014",
        title="ValueError: credential rejected",
        culprit="app.auth.login in login",
        project_slug="auth-api",
        breadcrumbs=[
            {
                "type": "http",
                "category": "httplib",
                "message": "user ada@example.com token=SuperSecretTokenValue",
                "data": {
                    "url": "http://auth.internal/session?token=SuperSecretTokenValue",
                    "method": "GET",
                },
            }
        ],
        request={
            "method": "POST",
            "url": "https://api.example.com/login?token=SuperSecretTokenValue&email=ada@example.com",
            "headers": [["Authorization", "Bearer abcdefghijklmnop123456"]],
            "cookies": [["session", "SuperSecretTokenValue"]],
        },
        exceptions=[
            _exception(
                "ValueError",
                "credential rejected",
                [
                    _frame(
                        filename="app/auth/login.py",
                        function="login",
                        lineno=22,
                        in_app=True,
                        context_line="password=SuperSecret123",
                    )
                ],
            )
        ],
    )
    resp = _post(client, payload)
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))
    stored = "\n".join((row.content or "") for row in view["evidence"])
    persisted = json.dumps(view["alert"].raw_payload)

    for secret in (
        "SuperSecret123",
        "SuperSecretTokenValue",
        "ada@example.com",
        "abcdefghijklmnop123456",
    ):
        assert secret not in view["prompt"]
        assert secret not in stored
        assert secret not in persisted
    assert "app/auth/login.py" in view["prompt"]
    assert "POST" in view["prompt"]
    assert "https://api.example.com/login" in view["prompt"]
    assert "?token=" not in persisted
    assert "?email=" not in persisted


def test_placeholder_alert_stays_insufficient(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    payload = _issue_alert(
        issue_id="9012",
        title="Sentry alert",
        culprit="",
        project_slug="auth-api",
        exceptions=None,
        message="Sentry alert",
    )
    resp = _post(client, payload)
    assert resp.status_code == 201, resp.text
    view = _reasoning_view(db, uuid.UUID(resp.json()["incident_id"]))

    assert view["run"].reasoning_status == "insufficient_evidence"
    for invented in ("fabricated_frame.py", "in_app", "lineno"):
        assert invented not in view["prompt"]


def test_enriched_alert_preserves_issue_correlation(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    first = _cryptic_keyerror()
    second = _cryptic_keyerror()
    second["data"]["event"]["event_id"] = "b" * 32
    other = _cryptic_keyerror()
    other["data"]["issue"]["id"] = "9099"
    other["data"]["event"]["event_id"] = "c" * 32

    first_resp = _post(client, first)
    second_resp = _post(client, second)
    other_resp = _post(client, other)
    assert first_resp.status_code == 201, first_resp.text
    assert second_resp.status_code == 201, second_resp.text
    assert other_resp.status_code == 201, other_resp.text
    assert first_resp.json()["incident_id"] == second_resp.json()["incident_id"]
    assert other_resp.json()["incident_id"] != first_resp.json()["incident_id"]


def test_reasoning_client_receives_enriched_diagnostics(
    client: TestClient,
    session_factory: sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
):
    """The webhook runner must call the reasoning client with the stack."""
    from app.routes import webhooks_api
    from app.services.incident_reasoning.reasoning_engine import ClaudeReasoningClient

    db = session_factory()
    _, org, _ = seed_org_member(db, role="owner")
    _enable_webhook(monkeypatch, org.id)

    llm = webhooks_api._runner._reasoning._llm
    assert isinstance(llm, ClaudeReasoningClient)
    captured: list[tuple[str, str]] = []

    def _reason(system: str, user: str):
        captured.append((system, user))
        match = re.search(r"id=([0-9a-fA-F-]{36})", user)
        evidence_id = match.group(1) if match else ""
        raw = json.dumps(
            {
                "executive_summary": (
                    "KeyError while loading a session. The stack shows where it "
                    "failed. The root cause is not verified."
                ),
                "hypotheses": [
                    {
                        "title": "Session payload may be missing user_id",
                        "description": (
                            "One explanation of the KeyError. Not verified."
                        ),
                        "supporting_evidence_ids": [evidence_id],
                        "contradicting_evidence_ids": [],
                        "confidence": "low",
                        "is_estimate": True,
                    }
                ],
                "estimated_impact": [],
                "suggested_actions": [],
                "missing_evidence": [
                    {
                        "category": "confirmation",
                        "description": "The session payload that omitted user_id",
                        "rationale": "The frame shows the crash site, not the cause.",
                    }
                ],
                "slack_update_draft": "Investigating a KeyError. Cause not confirmed.",
            }
        )
        return raw, {"input_tokens": 20, "output_tokens": 12}, "claude-test"

    monkeypatch.setattr(ClaudeReasoningClient, "enabled", property(lambda self: True))
    monkeypatch.setattr(llm, "reason", _reason)

    resp = _post(client, _cryptic_keyerror())
    assert resp.status_code == 201, resp.text
    assert len(captured) == 1
    system, user = captured[0]
    assert "does not prove the root cause" in system
    for needle in (
        "app/services/session_store.py",
        "load_session",
        "88",
        "redis/client.py",
        "auth-api@2.3.4",
        "http://auth.internal/session",
        "POST",
        "https://api.example.com/login",
        "KeyError",
    ):
        assert needle in user, needle
    run = db.scalar(
        select(InvestigationRun).where(
            InvestigationRun.incident_id == uuid.UUID(resp.json()["incident_id"])
        )
    )
    assert run is not None
    assert run.reasoning_status == "complete"
    assert (run.reasoning_tracking or {}).get("reasoning_source") == "claude"
