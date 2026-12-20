"""Service and investigation context resolution."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.models import (
    Alert,
    CollectorRun,
    Incident,
    IntegrationConnection,
    InvestigationRun,
    ServiceNode,
)
from app.services.investigation_engine.collector_registry import CollectorRegistry
from app.services.investigation_engine.context_resolver import (
    InvestigationContextResolver,
    safe_repository_path,
)
from app.services.investigation_engine.investigation_planner import InvestigationPlanner
from app.services.investigation_engine.investigation_runner import InvestigationRunner
from app.services.investigation_engine.knowledge_context_builder import KnowledgeContextBuilder
from tests.conftest import seed_org_member

FULL_SHA = "2d0559c308ae06e064ae59fa6c6334115014336c"


def _service(
    db, org_id, name: str, metadata: dict | None = None, service_type: str = "api"
) -> ServiceNode:
    node = ServiceNode(
        organization_id=org_id,
        name=name,
        service_type=service_type,
        metadata_=metadata or {},
    )
    db.add(node)
    db.flush()
    return node


def _incident_with_alert(
    db, org_id, payload: dict, *, fired_at=None, source="sentry"
) -> tuple[Incident, Alert]:
    incident = Incident(organization_id=org_id, title="Checkout failure", status="open")
    db.add(incident)
    db.flush()
    alert = Alert(
        organization_id=org_id,
        incident_id=incident.id,
        source=source,
        title="TypeError",
        raw_payload=payload,
        fired_at=fired_at or datetime.now(tz=timezone.utc),
    )
    db.add(alert)
    db.commit()
    return incident, alert


def _resolve(db, org_id, incident, alerts, started=None):
    return InvestigationContextResolver().resolve(
        db,
        org_id,
        incident,
        alerts,
        investigation_started_at=started or datetime.now(tz=timezone.utc),
    )


def test_explicit_alert_service_resolves_through_approved_node(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(db, org.id, "checkout-api", {"aliases": ["checkout"]})
    incident, alert = _incident_with_alert(db, org.id, {"service": "checkout"})
    resolution = _resolve(db, org.id, incident, [alert])
    assert resolution["affected_service"]["value"] == "checkout-api"
    assert resolution["affected_service"]["status"] == "resolved"
    assert resolution["affected_service"]["source"] == "approved_service_mapping"


def test_monitoring_project_mapping_resolves_service(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(db, org.id, "checkout-api", {"sentry_project_id": "4511753035251712"})
    incident, alert = _incident_with_alert(
        db, org.id, {"project_id": "4511753035251712", "service": None}
    )
    resolution = _resolve(db, org.id, incident, [alert])
    assert resolution["affected_service"]["status"] == "resolved"
    assert resolution["affected_service"]["source"] == "approved_monitoring_project"
    assert resolution["affected_service"]["value"] == "checkout-api"


def test_hostname_is_a_candidate_not_an_authoritative_mapping(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(
        db,
        org.id,
        "checkout-api",
        {"hostnames": ["checkout-api.example.test"], "github_repo": "acme/checkout"},
    )
    incident, alert = _incident_with_alert(
        db,
        org.id,
        {"request": {"method": "POST", "url": "https://checkout-api.example.test/orders"}},
    )
    resolution = _resolve(db, org.id, incident, [alert])
    assert resolution["affected_service"]["status"] == "candidate"
    assert resolution["affected_service"]["value"] == "checkout-api"
    assert resolution["repository"]["status"] == "unresolved"


def test_service_repository_and_hosting_mappings(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(
        db,
        org.id,
        "checkout-api",
        {
            "github_repo": "acme/checkout",
            "hosting_provider": "render",
            "provider_service_id": "srv-checkout",
            "provider_service_name": "checkout-api",
        },
    )
    incident, alert = _incident_with_alert(db, org.id, {"service": "checkout-api"})
    resolution = _resolve(db, org.id, incident, [alert])
    assert resolution["repository"]["value"] == "acme/checkout"
    assert resolution["repository"]["status"] == "resolved"
    assert resolution["hosting_provider"]["value"] == "render"
    assert resolution["provider_service"]["value"]["id"] == "srv-checkout"
    plan = InvestigationPlanner().create_plan(
        KnowledgeContextBuilder().build(db, org.id, incident, [alert])
    )
    render = [step for step in plan["steps"] if step["collector"] == "render_collector"]
    assert render[0]["target_service"] == "srv-checkout"


def test_missing_and_conflicting_service_mappings(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(db, org.id, "checkout-api", {"sentry_project_id": "111"})
    _service(db, org.id, "billing-api", {"aliases": ["checkout-api"]})
    incident, alert = _incident_with_alert(
        db, org.id, {"service": "checkout-api", "project_id": "111"}
    )
    conflict = _resolve(db, org.id, incident, [alert])
    assert conflict["affected_service"]["status"] == "ambiguous"
    assert set(conflict["affected_service"]["candidates"]) == {"checkout-api", "billing-api"}

    missing_incident, missing_alert = _incident_with_alert(db, org.id, {"service": "unknown-api"})
    missing = _resolve(db, org.id, missing_incident, [missing_alert])
    assert missing["affected_service"]["status"] == "candidate"
    assert missing["repository"]["status"] == "unresolved"


def test_ambiguous_repository_and_unauthorized_hint(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(db, org.id, "checkout-api", {"github_repo": "acme/checkout"})
    db.add(
        IntegrationConnection(
            organization_id=org.id,
            provider="github",
            status="connected",
            config={"allowed_repositories": ["acme/other"]},
        )
    )
    db.commit()
    incident, alert = _incident_with_alert(
        db,
        org.id,
        {"service": "checkout-api", "github_repo": "evil/repo"},
    )
    resolution = _resolve(db, org.id, incident, [alert])
    assert resolution["repository"]["status"] == "unresolved"
    assert resolution["repository"]["value"] is None

    incident2, alert2 = _incident_with_alert(
        db, org.id, {"service": "checkout-api", "github_repo": "acme/other"}
    )
    conflict = _resolve(db, org.id, incident2, [alert2])
    assert conflict["repository"]["status"] in {"ambiguous", "unresolved"}
    assert conflict["repository"]["value"] != "acme/other"


def test_release_and_commit_sha_are_distinct(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(db, org.id, "checkout-api")
    incident, alert = _incident_with_alert(
        db, org.id, {"service": "checkout-api", "release": "checkout@1.4.2"}
    )
    named = _resolve(db, org.id, incident, [alert])
    assert named["release"]["value"] == "checkout@1.4.2"
    assert named["release_commit_sha"]["status"] == "unresolved"
    assert named["deployed_commit_at_outage"]["status"] == "unresolved"
    assert named["current_deployed_commit"]["status"] == "unresolved"

    incident2, alert2 = _incident_with_alert(
        db, org.id, {"service": "checkout-api", "release": FULL_SHA}
    )
    sha = _resolve(db, org.id, incident2, [alert2])
    assert sha["release"]["value"] == FULL_SHA
    assert sha["release_commit_sha"]["value"] == FULL_SHA
    assert sha["release_commit_sha"]["status"] == "candidate"


def test_runtime_paths_monorepo_and_unsafe_paths(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(
        db,
        org.id,
        "checkout-api",
        {
            "deployment_roots": ["/srv/app/src", "/srv/app"],
            "repository_roots": ["server"],
        },
    )
    incident, alert = _incident_with_alert(
        db,
        org.id,
        {
            "service": "checkout-api",
            "exception_chain": [
                {
                    "frames": [
                        {
                            "filename": "/srv/app/src/server/src/lib/orders.js",
                            "function": "normalize",
                            "lineno": 12,
                        },
                        {"filename": "../etc/passwd", "function": "bad", "lineno": 1},
                    ]
                }
            ],
        },
    )
    resolution = _resolve(db, org.id, incident, [alert])
    paths = resolution["source_paths"]
    assert paths[0]["runtime_path"] == "/srv/app/src/server/src/lib/orders.js"
    assert paths[0]["repository_path"]["status"] == "ambiguous"
    assert "server/src/lib/orders.js" in paths[0]["repository_path"]["candidates"]
    assert paths[1]["repository_path"]["status"] == "unresolved"
    assert safe_repository_path("../secret") is None
    assert safe_repository_path("/etc/passwd") is None


def test_nested_application_path_resolves_from_one_root(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(db, org.id, "checkout-api", {"deployment_roots": ["/srv/app/src"]})
    incident, alert = _incident_with_alert(
        db,
        org.id,
        {
            "service": "checkout-api",
            "exception_chain": [
                {"frames": [{"filename": "/srv/app/src/server/src/lib/orders.js", "lineno": 4}]}
            ],
        },
    )
    resolution = _resolve(db, org.id, incident, [alert])
    path = resolution["source_paths"][0]["repository_path"]
    assert path["status"] == "resolved"
    assert path["value"] == "server/src/lib/orders.js"


def test_correlated_alerts_keep_distinct_services(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _service(db, org.id, "checkout-api")
    _service(db, org.id, "billing-api")
    incident, first = _incident_with_alert(db, org.id, {"service": "checkout-api"})
    second = Alert(
        organization_id=org.id,
        incident_id=incident.id,
        source="datadog",
        title="Billing errors",
        raw_payload={"service": "billing-api"},
        fired_at=datetime.now(tz=timezone.utc),
    )
    db.add(second)
    db.commit()
    resolution = _resolve(db, org.id, incident, [first, second])
    assert resolution["affected_service"]["status"] == "ambiguous"
    reporting = {item["value"] for item in resolution["reporting_services"]}
    assert reporting == {"checkout-api", "billing-api"}
    assert len(resolution["alerts"]) == 2


def test_organization_isolation_and_collection_window(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    _, other, _ = seed_org_member(db, role="member", email="other-org@example.com")
    _service(db, other.id, "checkout-api", {"github_repo": "other/secret", "sentry_project_id": "999"})
    _service(db, org.id, "checkout-api")
    fired = datetime(2026, 12, 18, 13, 3, tzinfo=timezone.utc)
    incident, alert = _incident_with_alert(
        db,
        org.id,
        {"service": "checkout-api", "project_id": "999"},
        fired_at=fired,
    )
    started = datetime(2026, 12, 20, 16, 0, tzinfo=timezone.utc)
    resolution = _resolve(db, org.id, incident, [alert], started=started)
    assert resolution["repository"]["value"] is None
    assert resolution["affected_service"]["value"] == "checkout-api"
    window = resolution["collection_window"]
    assert window["provenance"] == "alert_occurrence"
    assert window["start"].startswith("2026-12-18T12:03:00")
    assert window["end"].startswith("2026-12-18T14:03:00")
    assert window["investigation_started_at"].startswith("2026-12-20T16:00:00")


def test_historical_context_and_step_tracking_remain(session_factory: sessionmaker):
    db = session_factory()
    _, org, _ = seed_org_member(db, role="member")
    node = _service(db, org.id, "checkout-api", {"github_repo": "acme/checkout"})
    incident, alert = _incident_with_alert(
        db,
        org.id,
        {
            "service": "checkout-api",
            "project_id": "4511",
            "release": FULL_SHA,
            "request": {"method": "POST", "url": "https://checkout-api.example.test/orders"},
            "exception_chain": [
                {
                    "frames": [
                        {
                            "filename": "/srv/app/src/server/src/lib/orders.js",
                            "function": "normalize",
                            "lineno": 12,
                        }
                    ]
                }
            ],
        },
    )
    result = InvestigationRunner(collectors=CollectorRegistry()).run(db, org.id, incident.id)
    stored = result.run.resolution_context
    assert stored["repository"]["value"] == "acme/checkout"
    assert stored["release"]["value"] == FULL_SHA
    node.metadata_ = {"github_repo": "acme/changed"}
    db.commit()
    db.refresh(result.run)
    assert result.run.resolution_context["repository"]["value"] == "acme/checkout"

    github = db.scalar(
        select(CollectorRun).where(
            CollectorRun.investigation_run_id == result.run.id,
            CollectorRun.collector_type == "github_collector",
        )
    )
    assert github is not None
    assert github.status == "skipped"
    assert github.status_reason == "Missing integration credentials"

    legacy = InvestigationRun(
        organization_id=org.id,
        incident_id=incident.id,
        status="completed",
        summary="legacy",
    )
    db.add(legacy)
    db.commit()
    assert legacy.resolution_context is None
