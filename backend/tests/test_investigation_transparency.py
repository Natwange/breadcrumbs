"""Investigation transparency: step tracking, missing evidence, diagnostic outcome."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models import CollectorRun, Evidence, InvestigationRun
from app.services.incident_reasoning.reasoning_engine import ReasoningEngine
from app.services.incident_reasoning.reasoning_schema import (
    DIAGNOSTIC_UNCONFIRMED_HYPOTHESES,
    DIAGNOSTIC_VERIFIED_ROOT_CAUSE,
    diagnostic_outcome_for,
)
from app.services.investigation_engine.collector_registry import CollectorRegistry
from app.services.investigation_engine.investigation_runner import InvestigationRunner
from tests.conftest import auth_headers, make_token, seed_org_member
from tests.test_investigation_engine import _seed_incident_with_alert, _seed_knowledge_graph


class _StaticCollector:
    def __init__(self, name: str, items: list[dict] | None = None, error: str | None = None):
        self.name = name
        self._items = items or []
        self._error = error

    def collect(self, service_name, start_time, end_time, alert_context):
        if self._error:
            raise RuntimeError(self._error)
        return list(self._items)


def _commit_item(title: str = "Deploy backend", content: str = "Commit abc123 deployed backend") -> dict:
    return {
        "source": "github",
        "evidence_type": "commit",
        "title": title,
        "content": content,
        "observed_at": datetime.now(tz=timezone.utc).isoformat(),
        "metadata": {"repo": "acme/backend"},
    }


def _run_with_collectors(db, org_id, incident_id, collectors: dict):
    registry = CollectorRegistry()
    for name, collector in collectors.items():
        registry.register(name, collector)
    return InvestigationRunner(collectors=registry).run(db, org_id, incident_id)


def test_unavailable_collector_is_recorded_as_skipped(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)

    result = InvestigationRunner(collectors=CollectorRegistry()).run(db, org.id, incident.id)

    github = db.scalar(
        select(CollectorRun).where(
            CollectorRun.investigation_run_id == result.run.id,
            CollectorRun.collector_type == "github_collector",
        )
    )
    assert github is not None
    assert github.status == "skipped"
    assert github.status_reason == "Missing integration credentials"
    assert github.evidence_retrieved == 0
    assert github.started_at is not None
    assert github.completed_at is not None
    assert "ghp_" not in (github.status_reason or "")


def test_successful_collector_records_retrieved_and_accepted_counts(
    session_factory: sessionmaker,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)

    result = _run_with_collectors(
        db,
        org.id,
        incident.id,
        {"github_collector": _StaticCollector("github_collector", [_commit_item()])},
    )

    github = db.scalar(
        select(CollectorRun).where(
            CollectorRun.investigation_run_id == result.run.id,
            CollectorRun.collector_type == "github_collector",
        )
    )
    assert github is not None
    assert github.status == "succeeded"
    assert github.evidence_retrieved == 1
    assert github.evidence_accepted == 1
    stored = db.scalar(
        select(Evidence).where(
            Evidence.investigation_run_id == result.run.id,
            Evidence.source == "github",
        )
    )
    assert stored is not None
    assert stored.collector_run_id == github.id


def test_rejected_evidence_is_retrieved_but_not_accepted(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)

    short = _commit_item(title="Too short", content="no")
    result = _run_with_collectors(
        db,
        org.id,
        incident.id,
        {
            "github_collector": _StaticCollector(
                "github_collector", [_commit_item(), short]
            )
        },
    )

    github = db.scalar(
        select(CollectorRun).where(
            CollectorRun.investigation_run_id == result.run.id,
            CollectorRun.collector_type == "github_collector",
        )
    )
    assert github is not None
    assert github.status == "succeeded"
    assert github.evidence_retrieved == 2
    assert github.evidence_accepted == 1


def test_empty_collection_is_no_evidence(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)

    result = _run_with_collectors(
        db,
        org.id,
        incident.id,
        {"github_collector": _StaticCollector("github_collector", [])},
    )
    github = db.scalar(
        select(CollectorRun).where(
            CollectorRun.investigation_run_id == result.run.id,
            CollectorRun.collector_type == "github_collector",
        )
    )
    assert github is not None
    assert github.status == "no_evidence"
    assert github.evidence_retrieved == 0
    assert github.evidence_accepted == 0


def test_failed_collector_does_not_stop_other_collectors(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    services = _seed_knowledge_graph(db, org.id)
    services["backend"].metadata_ = {
        "hosting_provider": "render",
        "provider_service_id": "srv-backend",
        "provider_service_name": "backend",
    }
    db.commit()
    incident = _seed_incident_with_alert(db, org.id)

    result = _run_with_collectors(
        db,
        org.id,
        incident.id,
        {
            "github_collector": _StaticCollector(
                "github_collector",
                error="GitHub failed Authorization: Bearer ghp_secret_token_value",
            ),
            "render_collector": _StaticCollector(
                "render_collector",
                [
                    {
                        "source": "render",
                        "evidence_type": "deploy",
                        "title": "Deploy live",
                        "content": "Render deploy completed for backend",
                        "observed_at": datetime.now(tz=timezone.utc).isoformat(),
                        "metadata": {},
                    }
                ],
            ),
        },
    )

    assert result.run.status == "completed"
    github = db.scalar(
        select(CollectorRun).where(
            CollectorRun.investigation_run_id == result.run.id,
            CollectorRun.collector_type == "github_collector",
        )
    )
    render = db.scalar(
        select(CollectorRun).where(
            CollectorRun.investigation_run_id == result.run.id,
            CollectorRun.collector_type == "render_collector",
        )
    )
    assert github is not None and github.status == "failed"
    assert "ghp_secret_token_value" not in (github.error or "")
    assert "ghp_secret_token_value" not in (github.status_reason or "")
    assert render is not None and render.status == "succeeded"
    assert render.evidence_accepted == 1


def test_missing_repository_mapping_is_skipped(session_factory: sessionmaker):
    from app.core.config import Settings
    from app.services.integrations.github_client import GithubClient
    from app.services.integrations.github_collector import GithubCollector

    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)

    registry = CollectorRegistry()
    client = GithubClient(Settings(github_token="ghp_fake_secret_token_value_1234567890"))
    registry.register("github_collector", GithubCollector(client, default_repo=""))
    result = InvestigationRunner(collectors=registry).run(db, org.id, incident.id)

    github = db.scalar(
        select(CollectorRun).where(
            CollectorRun.investigation_run_id == result.run.id,
            CollectorRun.collector_type == "github_collector",
        )
    )
    assert github is not None
    assert github.status == "skipped"
    assert github.status_reason == "Missing repository mapping"


def test_render_exclusion_is_recorded_when_not_planned(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    incident = _seed_incident_with_alert(db, org.id)
    incident.metadata_ = {}
    db.commit()

    result = InvestigationRunner(collectors=CollectorRegistry()).run(db, org.id, incident.id)
    exclusions = (result.plan.steps or {}).get("exclusions") or []
    assert any(item.get("collector") == "render_collector" for item in exclusions)
    render_runs = list(
        db.scalars(
            select(CollectorRun).where(
                CollectorRun.investigation_run_id == result.run.id,
                CollectorRun.collector_type == "render_collector",
            )
        ).all()
    )
    assert render_runs == []


def test_missing_evidence_and_unconfirmed_outcome_are_persisted(
    session_factory: sessionmaker,
):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)

    class _Claude:
        enabled = True

        def reason(self, system: str, user: str):
            import re

            match = re.search(r"id=([0-9a-fA-F-]{36})", user)
            evidence_id = match.group(1) if match else ""
            raw = json.dumps(
                {
                    "executive_summary": "Latency rose. The cause is not verified.",
                    "hypotheses": [
                        {
                            "title": "Database saturation",
                            "description": "A possible explanation.",
                            "supporting_evidence_ids": [evidence_id],
                            "contradicting_evidence_ids": [],
                            "confidence": "high",
                            "is_estimate": True,
                        }
                    ],
                    "estimated_impact": [],
                    "suggested_actions": [],
                    "missing_evidence": [
                        {
                            "category": "source",
                            "description": "Deploy diff for the affected release",
                            "rationale": "The alert does not show what changed. token=supersecrettoken",
                        }
                    ],
                    "slack_update_draft": "Investigating latency.",
                }
            )
            return raw, {"input_tokens": 4, "output_tokens": 4}, "claude-test"

    runner = InvestigationRunner(collectors=CollectorRegistry())
    runner._reasoning = ReasoningEngine(llm_client=_Claude())
    result = runner.run(db, org.id, incident.id)

    assert result.run.reasoning_status == "complete"
    assert result.run.diagnostic_outcome == DIAGNOSTIC_UNCONFIRMED_HYPOTHESES
    assert result.run.diagnostic_outcome != DIAGNOSTIC_VERIFIED_ROOT_CAUSE
    findings = result.run.missing_evidence or []
    assert findings
    assert findings[0]["description"] == "Deploy diff for the affected release"
    assert "supersecrettoken" not in findings[0]["rationale"]


def test_missing_evidence_survives_api_serialization(
    client: TestClient, session_factory: sessionmaker
):
    db = session_factory()
    user, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)

    class _Claude:
        enabled = True

        def reason(self, system: str, user: str):
            import re

            match = re.search(r"id=([0-9a-fA-F-]{36})", user)
            evidence_id = match.group(1) if match else ""
            raw = json.dumps(
                {
                    "executive_summary": "Latency rose. The cause is not verified.",
                    "hypotheses": [
                        {
                            "title": "Database saturation",
                            "description": "A possible explanation.",
                            "supporting_evidence_ids": [evidence_id],
                            "contradicting_evidence_ids": [],
                            "confidence": "high",
                            "is_estimate": True,
                        }
                    ],
                    "estimated_impact": [],
                    "suggested_actions": [],
                    "missing_evidence": [
                        {
                            "category": "source",
                            "description": "Deploy diff for the affected release",
                            "rationale": "The alert does not show what changed.",
                        }
                    ],
                    "slack_update_draft": "Investigating latency.",
                }
            )
            return raw, {"input_tokens": 4, "output_tokens": 4}, "claude-test"

    runner = InvestigationRunner(collectors=CollectorRegistry())
    runner._reasoning = ReasoningEngine(llm_client=_Claude())
    result = runner.run(db, org.id, incident.id)

    token = make_token(str(user.id), user.email)
    headers = auth_headers(token, org.id)
    response = client.get(f"/api/investigation-runs/{result.run.id}", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["diagnostic_outcome"] == "unconfirmed_hypotheses"
    assert body["reasoning_status"] == "complete"
    assert body["missing_evidence"] == [
        {
            "category": "source",
            "description": "Deploy diff for the affected release",
            "rationale": "The alert does not show what changed.",
        }
    ]


def test_fallback_reasoning_stays_distinguishable(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)

    class _Disabled:
        enabled = False

        def reason(self, system: str, user: str):
            raise AssertionError("fallback path must not call the model")

    runner = InvestigationRunner(collectors=CollectorRegistry())
    runner._reasoning = ReasoningEngine(llm_client=_Disabled())
    result = runner.run(db, org.id, incident.id)

    assert result.run.status == "completed"
    assert result.run.reasoning_status == "fallback"
    assert result.run.diagnostic_outcome == DIAGNOSTIC_UNCONFIRMED_HYPOTHESES
    assert (result.run.reasoning_tracking or {}).get("reasoning_source") == "rule_based_fallback"


def test_high_confidence_label_does_not_verify_a_root_cause():
    assert diagnostic_outcome_for("complete", 1) == DIAGNOSTIC_UNCONFIRMED_HYPOTHESES
    assert diagnostic_outcome_for("complete", 0) == "no_supported_hypothesis"
    assert diagnostic_outcome_for("insufficient_evidence", 0) == "insufficient_evidence"


def test_workspace_exposes_steps_and_keeps_old_runs_readable(
    client: TestClient, session_factory: sessionmaker
):
    db = session_factory()
    user, org, _ = seed_org_member(db, role="member")
    _seed_knowledge_graph(db, org.id)
    incident = _seed_incident_with_alert(db, org.id)
    token = make_token(str(user.id), user.email)
    headers = auth_headers(token, org.id)

    old = InvestigationRun(
        organization_id=org.id,
        incident_id=incident.id,
        status="completed",
        trigger="manual",
        summary="legacy run",
        started_at=datetime.now(tz=timezone.utc) - timedelta(hours=2),
        completed_at=datetime.now(tz=timezone.utc) - timedelta(hours=2),
    )
    db.add(old)
    db.commit()

    legacy = client.get(
        f"/api/incidents/{incident.id}/workspace",
        headers=headers,
        params={"run_id": str(old.id)},
    )
    assert legacy.status_code == 200
    legacy_run = legacy.json()["run"]
    assert legacy_run["id"] == str(old.id)
    assert legacy_run["collection_steps"] == []
    assert legacy_run["missing_evidence"] == []
    assert legacy_run["diagnostic_outcome"] is None

    started = client.post(
        f"/api/incidents/{incident.id}/investigation-runs",
        headers=headers,
    )
    assert started.status_code == 201
    workspace = client.get(f"/api/incidents/{incident.id}/workspace", headers=headers)
    assert workspace.status_code == 200
    run = workspace.json()["run"]
    assert run["id"] == started.json()["id"]
    assert run["collection_steps"]
    assert run["diagnostic_outcome"] in {
        "insufficient_evidence",
        "unconfirmed_hypotheses",
        "no_supported_hypothesis",
    }
    assert run["id"] != str(old.id)

    first_steps = {
        step["id"]
        for step in client.get(
            f"/api/investigation-runs/{run['id']}", headers=headers
        ).json()["collection_steps"]
    }
    second = client.post(
        f"/api/incidents/{incident.id}/investigation-runs",
        headers=headers,
    )
    assert second.status_code == 201
    second_steps = {
        step["id"]
        for step in client.get(
            f"/api/investigation-runs/{second.json()['id']}", headers=headers
        ).json()["collection_steps"]
    }
    assert first_steps
    assert second_steps
    assert first_steps.isdisjoint(second_steps)

    other_user, other_org, _ = seed_org_member(
        db, role="member", email="other@example.com"
    )
    other_headers = auth_headers(make_token(str(other_user.id), other_user.email), other_org.id)
    denied = client.get(f"/api/investigation-runs/{run['id']}", headers=other_headers)
    assert denied.status_code == 404
